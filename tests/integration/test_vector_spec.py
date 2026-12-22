"""
The spec's vector.yaml on each store it names, end to end: before each case the graph is emptied, each of the file's
vector indexes is made under its name, the graph is written, and the indexes are waited for; then each step runs as a
queries.yaml step does (tests/integration/test_cypher_spec.run), its rows compared as a scored file's are, each float
within 1e-6 and hits that score alike in any order. Postgres runs each case twice: with its indexes made, and with each
index's catalog record kept and its HNSW index dropped, as SQLite always is, so that every node of the label is
measured. The steps vector.yaml's `today` says a store fails are held in tests/cypher/cypher_spec.HELD["vector.yaml"],
and must still fail.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from drivine import (
    DatabaseType,
    PersistenceManager,
    PersistenceManagerFactory,
    QuerySpecification,
    StatelessGraphObjectManager,
    vector_index,
)
from drivine.query.statement import cypher_statement
from drivine.schema.schema_item import SchemaItem
from tests.cypher.cypher_spec import Case
from tests.cypher.vector_spec import FILE, check_holds, load
from tests.integration.conftest import ORACLE, POSTGRES, SQLITE
from tests.integration.test_cypher_spec import clear, query, run

SPEC = load()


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
    """vector.yaml's cases on one store."""

    def __init__(self, store: Store, manager: PersistenceManager) -> None:
        self.store = store
        self.pm = manager
        self.gom = StatelessGraphObjectManager(manager)

    def _ours(self, item: SchemaItem) -> bool:
        """Whether a vector index the store lists is on a label the file searches, or goes by a name it searches by."""
        names = {it.name for it in SPEC.indexes}
        return item.label in {it.label for it in SPEC.indexes} or bool({item.name, *item.aliases} & names)

    async def held(self) -> list[SchemaItem]:
        """The vector indexes the store lists on the file's labels or under its names."""
        return [it for it in await self.gom.indexes.list("VECTOR") if self._ours(it)]

    async def ready(self) -> None:
        """
        Empties the graph, makes the file's indexes under their names, writes the graph, and waits for the indexes to
        hold it. A vector index on one of the file's labels, or under one of its names, that isn't the file's (another
        test's, of another size or under another name) is dropped first: on Neo4j, `IF NOT EXISTS` would leave the
        file's unmade beside one of the same label and property, and on a SQL store, the store keeps one to a property.
        On unindexed Postgres, each index's HNSW index is dropped once it is made, and its record kept.
        """
        await clear(self.pm)
        for item in await self.held():
            if not any(it.held_as(item) for it in SPEC.indexes):
                dimensions = item.dimensions or 1
                await self.gom.indexes.drop(vector_index(item.label, item.properties[0], dimensions))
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
        labels = ", ".join(f"'{it.label}'" for it in SPEC.indexes)
        made = await self.pm.query(
            QuerySpecification[Any](
                f"SELECT object_name FROM drivine_schema WHERE kind = 'VECTOR_INDEX' AND label IN ({labels})"
            )
        )
        for it in made:
            await self.pm.execute(QuerySpecification[Any](f"DROP INDEX IF EXISTS {it['object_name']}"))


@pytest.fixture(params=STORES, ids=[_id(it) for it in STORES])
def runner(request: pytest.FixtureRequest, factory: PersistenceManagerFactory) -> Runner:
    store: Store = request.param
    return Runner(store, factory.get(store.database))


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
    left = vector_index(SPEC.indexes[0].label, SPEC.indexes[0].property, SPEC.indexes[0].dimensions + 1)
    await clear(runner.pm)
    for index in SPEC.indexes:
        await runner.pm.execute(QuerySpecification[Any](cypher_statement(f"DROP INDEX {index.name} IF EXISTS")))
    # Another test's index on a label the file searches, of another size, which a case is to drop.
    await runner.gom.indexes.ensure(left)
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
