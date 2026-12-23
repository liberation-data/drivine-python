"""
The spec's vector.yaml on each store it names, end to end: before each case the graph is emptied, each of the file's
vector indexes is made under its name, the graph is written, and the indexes are waited for; then each step runs as a
queries.yaml step does (tests/integration/test_cypher_spec.run), its rows compared as a scored file's are, each float
within 1e-6 and hits that score alike in any order. Postgres runs each case twice: with its indexes made, and with each
index's catalog record kept and its HNSW index dropped, as SQLite always is, so that every node of the label is
measured. The steps vector.yaml's `today` says a store fails are held in tests/cypher/cypher_spec.HELD["vector.yaml"],
and must still fail.

Each SQL store's run has a graph of its own, dropped once the module's tests are done, so that the records an unindexed
Postgres run leaves without their HNSW indexes meet no other run, and no other module meets what these wrote. Neo4j has
one graph: there, the file's indexes are dropped and the graph emptied once the module's tests are done, as Neo4j's
`db.labels()` lists a label an index names, which queries.yaml's cases read.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest

from drivine import (
    DatabaseRegistry,
    DatabaseType,
    PersistenceManager,
    PersistenceManagerFactory,
    QuerySpecification,
    StatelessGraphObjectManager,
    vector_index,
)
from drivine.backend.oracle.oracle_graph import OracleGraph
from drivine.query.statement import cypher_statement
from drivine.schema.schema_item import SchemaItem
from tests.cypher.cypher_spec import Case
from tests.cypher.vector_spec import FILE, check_holds, load
from tests.integration.conftest import ORACLE, POSTGRES, SQLITE
from tests.integration.sql.new_graph import drop_graph, registry_on
from tests.integration.test_cypher_spec import query, run

SPEC = load()

LABELS = {it.label for it in SPEC.indexes}
"""The labels the file's indexes are on."""


@dataclass(frozen=True)
class Store:
    """A store's registered database, and whether the HNSW indexes of its vector indexes are kept (Postgres alone)."""

    database: str
    indexed: bool = True


STORES = [
    Store("default"),
    *([Store("postgres"), Store("postgres", indexed=False)] if POSTGRES else []),
    *([Store("oracle")] if ORACLE else []),
    *([Store("sqlite")] if SQLITE else []),
]
"""The stores the environment has, Neo4j first: Postgres with its HNSW indexes and without."""


def _id(store: Store) -> str:
    name = "neo4j" if store.database == "default" else store.database
    return name if store.indexed else f"{name}-unindexed"


class Runner:
    """vector.yaml's cases on one store: on a SQL store, over a graph of the run's own, `graph`."""

    def __init__(self, store: Store, manager: PersistenceManager, graph: str | None = None) -> None:
        self.store = store
        self.pm = manager
        self.graph = graph
        self.gom = StatelessGraphObjectManager(manager)

    async def clear(self) -> None:
        """
        Removes every node and relationship of the graph: on Neo4j alone, and not the indexes and constraints
        test_cypher_spec's `clear` drops there the first time, so that no other module's index on another label goes.
        """
        if self.graph is None:
            await self.pm.execute(QuerySpecification[Any]("MATCH (n) DETACH DELETE n"))
        else:
            await self.pm.execute(QuerySpecification[Any](f"DELETE FROM {self.graph}_edge"))
            await self.pm.execute(QuerySpecification[Any](f"DELETE FROM {self.graph}_node"))

    async def held(self) -> list[SchemaItem]:
        """The vector indexes the store lists on the file's labels."""
        return [it for it in await self.gom.indexes.list("VECTOR") if it.label in LABELS]

    async def ready(self) -> None:
        """
        Empties the graph, makes the file's indexes under their names, writes the graph, and waits for the indexes to
        hold it. A vector index on one of the file's labels that isn't the file's (another test's, of another size or
        under another name) is dropped first: on Neo4j, `IF NOT EXISTS` would leave the file's unmade beside one of the
        same label and property. An index on any other label is left as it is. On unindexed Postgres, each index's HNSW
        index is dropped once it is made, and its record kept.
        """
        await self.clear()
        for item in await self.held():
            if not any(it.held_as(item) for it in SPEC.indexes):
                await self.gom.indexes.drop(vector_index(item.label, item.properties[0], item.dimensions or 1))
        for index in SPEC.indexes:
            await self.pm.execute(QuerySpecification[Any](cypher_statement(index.ddl())))
        if not self.store.indexed:
            await self.drop_hnsw_indexes()
        await query(self.pm, SPEC.graph)
        if self.pm.type is DatabaseType.NEO4J:
            await self.pm.execute(QuerySpecification[Any]("CALL db.awaitIndexes(60)"))

    async def drop_hnsw_indexes(self) -> None:
        """
        Drops the HNSW index of each of the file's indexes on Postgres, and keeps its record, which a search reads as it
        is, as tests/integration/sql/test_vector_query_nodes.py's last test does.
        """
        labels = ", ".join(f"'{it}'" for it in sorted(LABELS))
        made = await self.pm.query(
            QuerySpecification[Any](
                f"SELECT object_name FROM {self.graph}_schema WHERE kind = 'VECTOR_INDEX' AND label IN ({labels})"
            )
        )
        for it in made:
            await self.pm.execute(QuerySpecification[Any](f"DROP INDEX IF EXISTS {it['object_name']}"))

    async def clean_up(self) -> None:
        """
        Leaves nothing of the run behind: on Neo4j, the file's indexes and any other vector index on its labels are
        dropped and the graph emptied; on a SQL store, the run's own graph is dropped, and on Oracle its vector tables.
        """
        if self.graph is None:
            for index in SPEC.indexes:
                await self.pm.execute(QuerySpecification[Any](f"DROP INDEX {index.name} IF EXISTS"))
            for item in await self.held():
                await self.gom.indexes.drop(vector_index(item.label, item.properties[0], item.dimensions or 1))
            await self.clear()
            return
        if self.pm.type is DatabaseType.ORACLE:
            for index in SPEC.indexes:
                table = OracleGraph(self.graph).vectors(index.label, index.property)
                await self.pm.execute(QuerySpecification[Any](f"DROP TABLE IF EXISTS {table} PURGE"))
        await drop_graph(self.pm, self.graph)


class Runners:
    """
    The module's runners, each made when a test first asks for one, so that a store no test ran on is not reached, and
    each cleaned up once the module's tests are done.
    """

    def __init__(self, factory: PersistenceManagerFactory) -> None:
        self.factory = factory
        self.made: dict[Store, Runner] = {}
        self.registries: list[DatabaseRegistry] = []

    def get(self, store: Store) -> Runner:
        runner = self.made.get(store)
        if runner is None:
            if store.database == "default":
                runner = Runner(store, self.factory.get(store.database))
            else:
                graph = f"vspec_{uuid.uuid4().hex[:8]}"
                registry = registry_on(store.database, graph)
                self.registries.append(registry)
                runner = Runner(store, PersistenceManagerFactory(registry).get(store.database), graph)
            self.made[store] = runner
        return runner

    async def close(self) -> None:
        try:
            for runner in self.made.values():
                await runner.clean_up()
        finally:
            for registry in self.registries:
                await registry.close()


@pytest.fixture(scope="module")
async def runners(factory: PersistenceManagerFactory) -> AsyncIterator[Runners]:
    made = Runners(factory)
    try:
        yield made
    finally:
        await made.close()


@pytest.fixture(params=STORES, ids=[_id(it) for it in STORES])
def runner(request: pytest.FixtureRequest, runners: Runners) -> Runner:
    return runners.get(request.param)


def test_each_hold_names_a_case_steps_and_stores_the_file_has() -> None:
    check_holds(SPEC)


async def test_a_case_holds_the_files_indexes_under_their_names_and_unindexed_postgres_lists_none(
    runner: Runner,
) -> None:
    """
    Once a case is ready, the store lists each of the file's indexes under its name and no other vector index on its
    labels, so a search by the name finds the file's; and on unindexed Postgres it lists none, as the listing leaves
    out a record whose HNSW index is gone, so the second run measures every node.
    """
    first = SPEC.indexes[0]
    await runner.clear()
    for index in SPEC.indexes:
        await runner.pm.execute(QuerySpecification[Any](cypher_statement(f"DROP INDEX {index.name} IF EXISTS")))
    # Another test's index on a label the file searches, of another size, which a case is to drop.
    await runner.gom.indexes.ensure(vector_index(first.label, first.property, first.dimensions + 1))
    await runner.ready()
    held = await runner.held()
    if not runner.store.indexed:
        assert held == [], f"{_id(runner.store)} lists {held}"
        return
    assert len(held) == len(SPEC.indexes), f"{_id(runner.store)} lists {held}"
    for index in SPEC.indexes:
        assert any(index.held_as(it) for it in held), f"{_id(runner.store)} holds no {index.name}: {held}"


@pytest.mark.parametrize("case", SPEC.cases, ids=[it.name for it in SPEC.cases])
async def test_vector_spec(runner: Runner, case: Case) -> None:
    await runner.ready()
    await run(runner.pm, FILE, case)
