"""
The spec's search.yaml on each store, through `load_matching`: each case's searches find the nodes it says, and each
store ranks the corpus as closely to Neo4j's recorded ranking as its bar says. The steps search.yaml's `today` says a
store fails are held in tests/cypher/search_spec.HELD, and must still fail. drivine4j's SearchSpecCrossEngineTest,
ported: Postgres runs with the full-text indexes made and without them, as the index only narrows the nodes read, and
Oracle without them (`oracle`, scored by BM25) and with them (`oracle-text`, Oracle Text).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

import pytest

from drivine import (
    DatabaseType,
    FullTextIndex,
    NodeFragment,
    NodeId,
    PersistenceManager,
    PersistenceManagerFactory,
    QuerySpecification,
    StatelessGraphObjectManager,
    full_text_index,
)
from drivine.backend.sqlite.sqlite_graph import SqliteGraph
from drivine.connection.sqlite.sqlite_connection_provider import SqliteConnectionProvider
from drivine.manager.non_transactional_persistence_manager import NonTransactionalPersistenceManager
from drivine.manager.scored import Scored
from tests.cypher.search_spec import (
    Case,
    Index,
    Search,
    StoreFailed,
    Writes,
    check_case,
    check_holds,
    load,
)
from tests.integration.conftest import ORACLE, POSTGRES, SQLITE
from tests.integration.sql_cypher_fixtures import SQL_TYPES, for_store

SPEC = load()


class SpecNode(NodeFragment):
    """A node search.yaml names its hits by: its `id`."""

    id: Annotated[str, NodeId()]


class SpecDoc(SpecNode, labels=["Doc"]):
    body: Annotated[str, FullTextIndex()]


class SpecPaper(SpecNode, labels=["Paper"], schema=[FullTextIndex(["title", "body"])]):
    """Searched over two properties, either of which a node may lack."""

    title: str | None = None
    body: str | None = None


class SpecArticle(SpecNode, labels=["Article"]):
    title: str | None = None
    body: Annotated[str, FullTextIndex()]


class SpecEscapedLabel(SpecNode, labels=["It's \\label"]):
    """A label with a quote and a backslash in it, which each engine is given escaped (drivine4j#767)."""

    body: Annotated[str, FullTextIndex()]


class SpecNote(SpecNode, labels=["Note"]):
    """A node of search.yaml's writes, which may have no body until a write gives it one."""

    body: Annotated[str | None, FullTextIndex()] = None


MODELS: dict[tuple[str, tuple[str, ...]], type[SpecNode]] = {
    ("Doc", ("body",)): SpecDoc,
    ("Paper", ("title", "body")): SpecPaper,
    ("Article", ("body",)): SpecArticle,
    ("It's \\label", ("body",)): SpecEscapedLabel,
    ("Note", ("body",)): SpecNote,
}
"""The model class each search of search.yaml loads: its label and the properties of its full-text index."""


@dataclass(frozen=True)
class Store:
    """A store as search.yaml names it, the database registered for it, and whether its full-text indexes are made."""

    name: str
    database: str
    indexed: bool = True


STORES = [
    Store("neo4j", "default"),
    Store("memgraph", "memgraph"),
    Store("falkordb", "falkordb"),
    *([Store("postgres", "postgres"), Store("postgres", "postgres", indexed=False)] if POSTGRES else []),
    *([Store("oracle", "oracle", indexed=False), Store("oracle-text", "oracle")] if ORACLE else []),
    *([Store("sqlite", "sqlite")] if SQLITE else []),
]
"""The stores the environment has: Postgres with its full-text indexes made and without, Oracle without and with."""


def _id(store: Store) -> str:
    return store.name if store.indexed or store.name == "oracle" else f"{store.name}-unindexed"


def model(search: Search | tuple[str, tuple[str, ...]]) -> type[SpecNode]:
    key = (search.label, search.properties) if isinstance(search, Search) else search
    found = MODELS.get(key)
    if found is None:
        raise AssertionError(f"No model class for a search of {key[0]} on {list(key[1])}")
    return found


class Runner:
    """search.yaml's searches on one store, through its object manager."""

    def __init__(self, store: Store, manager: PersistenceManager) -> None:
        self.store = store
        self.manager = manager
        self.gom = StatelessGraphObjectManager(manager)
        self.sql = manager.type in SQL_TYPES

    async def clear(self) -> None:
        statement = "DELETE FROM drivine_node" if self.sql else "MATCH (n) DETACH DELETE n"
        await self.manager.execute(QuerySpecification(statement))

    async def write(self, cypher: str, parameters: dict[str, Any] | None = None) -> None:
        """Writes `cypher`, bound with `parameters`: through compiled Cypher on a SQL store."""
        await for_store(self.manager).execute(QuerySpecification[Any](cypher.strip()).bind(parameters or {}))

    async def settle(self) -> None:
        """Waits for the indexes to hold what was written, where they fill after the write."""
        if self.manager.type == DatabaseType.NEO4J:
            await self.manager.execute(QuerySpecification("CALL db.awaitIndexes(60)"))

    async def held_full_texts(self, labels: set[str]) -> set[tuple[str, tuple[str, ...]]]:
        return {(it.label, it.properties) for it in await self.gom.indexes.list("FULLTEXT") if it.label in labels}

    async def ready(self, indexes: tuple[Index, ...], parameters: dict[str, Any] | None = None, *, graph: str) -> None:
        """
        Empties the graph, makes `indexes` where the store makes them, writes, and waits for the indexes to hold it. A
        full-text index on one of their labels that another test left is dropped first: on a shared Memgraph, another
        index on `Paper(body)` changed what a search of `Paper(title, body)` found. Where the store makes none, every
        full-text index on their labels is dropped: `oracle` and unindexed `postgres` share a database with
        `oracle-text` and indexed `postgres`, whose indexes would otherwise answer their searches (drivine4j gives each
        a graph of its own).
        """
        await self.clear()
        wanted = {(it.label, it.properties) for it in indexes} if self.store.indexed else set()
        for label, properties in await self.held_full_texts({it.label for it in indexes}) - wanted:
            await self.gom.indexes.drop(full_text_index(label, properties))
        if self.store.indexed:
            for it in indexes:
                await self.gom.indexes.ensure(full_text_index(it.label, it.properties))
        await self.write(graph, parameters)
        if self.store.indexed:
            await self.settle()

    async def search(self, search: Search) -> list[str]:
        """
        A search's hits, by id, best first, with no threshold. Its model class is found outside the `try`, so that one
        the file names and MODELS lacks fails the run, and isn't taken, in a held step, for the store's failure.
        """
        found = model(search)
        try:
            hits = await self.gom.load_matching(found, search.query, top_k=search.top_k, threshold=0.0)
        except Exception as failure:  # The store's or Drivine's refusal, as the step's `error` names it.
            raise StoreFailed(failure) from failure
        return [it.value.id for it in hits]


@pytest.fixture(params=STORES, ids=[_id(it) for it in STORES])
def runner(request: pytest.FixtureRequest, factory: PersistenceManagerFactory) -> Runner:
    store: Store = request.param
    return Runner(store, factory.get(store.database))


def test_each_hold_names_a_case_steps_and_stores_the_file_has() -> None:
    check_holds(SPEC)
    for case in SPEC.cases:
        for step in case.steps:
            model(step.search)


async def _run(runner: Runner, case: Case) -> None:
    """
    Runs each step of `case` that runs on the store, then checks them (check_case). A search that crashes the runner,
    not the store, raises here, before any hold is looked at, so a hold doesn't hide it.
    """
    found: dict[int, list[str] | StoreFailed] = {}
    for index, step in enumerate(case.steps):
        if step.runs_on(runner.store.name):
            try:
                found[index] = await runner.search(step.search)
            except StoreFailed as failed:
                found[index] = failed

    def hits(index: int) -> list[str]:
        result = found[index]
        if isinstance(result, StoreFailed):
            raise result
        return result

    check_case(case, runner.store.name, hits)


@pytest.mark.parametrize("case", SPEC.cases, ids=[it.name for it in SPEC.cases])
async def test_search_spec(runner: Runner, case: Case) -> None:
    await runner.ready(SPEC.indexes, graph=SPEC.graph)
    await _run(runner, case)


async def test_a_case_searches_only_the_indexes_it_makes_not_one_another_test_left_on_its_label(runner: Runner) -> None:
    """
    A full-text index of another shape on a label search.yaml searches, left by another test, is gone once a case is
    ready. The file's own indexes are dropped first: on FalkorDB, whose full-text index covers a whole label, one a case
    made earlier would take in the one left, and nothing would be left to drop.
    """
    if not runner.store.indexed:
        pytest.skip(f"{runner.store.name} makes no full-text index")
    # Made here, so that the drop below always meets an index whose name needs quoting, though no case made it first: a
    # drop of none is nothing. Memgraph once dropped it by its name unquoted, which it refuses (drivine-python#654).
    await runner.gom.indexes.ensure(full_text_index("It's \\label", ("body",)))
    several = [it for it in SPEC.indexes if len(it.properties) > 1]
    assert several, "search.yaml has no index over several properties"
    labels = {it.label for it in SPEC.indexes}
    for it in SPEC.indexes:
        await runner.gom.indexes.drop(full_text_index(it.label, it.properties))
    left = {(it.label, it.properties[1:]) for it in several}
    for label, properties in left:
        await runner.gom.indexes.ensure(full_text_index(label, properties))
    assert left <= await runner.held_full_texts(labels), f"{runner.store.name} doesn't hold the indexes left"
    await runner.ready(SPEC.indexes, graph="RETURN 1")
    held = await runner.held_full_texts(labels)
    # Memgraph makes an index over several properties over the whole label (its text index over several indexes only
    # the first), which lists no properties.
    whole_label = runner.store.name == "memgraph"
    made = {(it.label, () if whole_label and len(it.properties) > 1 else it.properties) for it in SPEC.indexes}
    assert held == made, f"{runner.store.name} holds {held}"


async def test_a_full_text_index_is_kept_as_its_nodes_are_written(runner: Runner, tmp_path: Path) -> None:
    """
    search.yaml's `writes` (liberation-data/drivine-cypher-spec#834): the index made over the nodes its `graph` writes,
    then each write and search in order, each search giving the nodes Neo4j's index gives once it has caught up. On
    SQLite each search's scores are also those of the same search on a store made afresh, of the nodes as they then
    stand, each under its own id, with the index made over them, to the last bit: the FTS5 table its triggers queue
    writes for, and each search's plan catches up, is the table a rebuild makes.
    """
    writes = SPEC.writes
    if writes is None:
        pytest.skip("search.yaml at this tag has no writes (liberation-data/drivine-cypher-spec#834)")
    await runner.ready((writes.index,), graph=writes.graph)
    for index, step in enumerate(writes.steps):
        if step.search is None:
            statement, sql = step.written(runner.store.name, SqliteGraph().nodes)
            if sql:
                await runner.manager.execute(QuerySpecification(statement))
            else:
                await runner.write(statement)
            await runner.settle()
            continue
        search = step.search
        hits = await runner.gom.load_matching(model(search), search.query, top_k=search.top_k, threshold=0.0)
        where = f"search.yaml's writes, step {index + 1}, on {_id(runner.store)}: {search}"
        assert sorted(it.value.id for it in hits) == sorted(step.ids), where
        if runner.store.name == "sqlite":
            assert scored(hits) == await rebuilt(runner, writes, search, tmp_path / f"rebuilt-{index}.db"), where


def scored(hits: list[Scored[SpecNode]]) -> list[tuple[str, float]]:
    return [(it.value.id, it.score) for it in hits]


async def rebuilt(runner: Runner, writes: Writes, search: Search, path: Path) -> list[tuple[str, float]]:
    """`search`'s hits on a SQLite file made afresh of the runner's nodes, each under its own id, its index after."""
    nodes = SqliteGraph().nodes
    rows = await runner.manager.query(QuerySpecification(f"SELECT nid, labels, props, stamp FROM {nodes} ORDER BY nid"))
    provider = SqliteConnectionProvider("rebuilt", str(path))
    try:
        fresh = NonTransactionalPersistenceManager(provider, "rebuilt")
        for row in rows:
            await fresh.execute(
                QuerySpecification(
                    f"INSERT INTO {nodes} (nid, labels, props, stamp) VALUES ($nid, $labels, $props, $stamp)"
                ).bind(row)
            )
        gom = StatelessGraphObjectManager(fresh)
        await gom.indexes.ensure(full_text_index(writes.index.label, writes.index.properties))
        return scored(await gom.load_matching(model(search), search.query, top_k=search.top_k, threshold=0.0))
    finally:
        await provider.end()


async def test_the_store_ranks_the_corpus_as_closely_to_neo4j_as_its_bar_says(runner: Runner) -> None:
    ranking = SPEC.ranking
    await runner.ready((ranking.index,), {"rows": ranking.rows()}, graph=ranking.write)
    search = model((ranking.label, ranking.properties))
    ranked: dict[str, list[str]] = {}
    for query, _ in ranking.queries:
        hits = await runner.gom.load_matching(search, query, top_k=ranking.top, threshold=0.0)
        ranked[query] = [it.value.id for it in hits]
    agreement = ranking.agreement(ranked)
    print(f"search.yaml's ranking, on {_id(runner.store)}: {agreement}")
    bar = ranking.bar(runner.store.name)
    if bar is None:
        pytest.skip(f"search.yaml holds {runner.store.name}'s ranking to no bar")
    assert agreement.same_top >= bar.same_top and agreement.overlap >= bar.overlap, (
        f"On {runner.store.name}, {agreement}; its bar is {bar.same_top} and {bar.overlap}"
    )
