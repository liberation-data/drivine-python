"""
A vector index on SQLite is a side table of its label's nodes' packed embeddings
(liberation-data/drivine-cypher-spec#834): the node table's triggers queue each node written, and a search that reads
the table catches it up first, where it is behind, in its own transaction. Where the catch-up can't write, on a
connection that may only read or a file another connection keeps locked, the search is planned again without the side
table, and finds the same nodes from each node's JSON. An index whose side table was dropped by hand is searched so too.
"""

from __future__ import annotations

from typing import Annotated, Any

import apsw

from drivine import (
    DatabaseRegistry,
    NodeFragment,
    NodeId,
    PersistenceManager,
    PersistenceManagerFactory,
    QuerySpecification,
    StatelessGraphObjectManager,
    VectorIndex,
    transaction,
    vector_index,
)
from drivine.connection.sqlite.sqlite_connection import SqliteConnection
from drivine.connection.sqlite.sqlite_connection_provider import SqliteConnectionProvider


class Chunk(NodeFragment, labels=["Chunk"]):
    id: Annotated[str, NodeId()]
    embedding: Annotated[list[float] | None, VectorIndex(dimensions=3)] = None


async def side_table(pm: PersistenceManager) -> str:
    [table] = await pm.query(
        QuerySpecification[Any]("SELECT object_name FROM drivine_schema WHERE kind = 'VECTOR_INDEX'").map(
            lambda row: row["object_name"]
        )
    )
    return table


async def count(pm: PersistenceManager, table: str) -> int:
    [n] = await pm.query(QuerySpecification[Any](f"SELECT COUNT(*) AS n FROM {table}").map(lambda it: it["n"]))
    return n


async def nearest(gom: StatelessGraphObjectManager, vector: list[float]) -> list[str]:
    return [it.value.id for it in await gom.load_nearest(Chunk, vector, top_k=10)]


async def written(gom: StatelessGraphObjectManager, pm: PersistenceManager) -> str:
    await gom.indexes.ensure(vector_index("Chunk", "embedding", 3))
    for id_, embedding in (("a", [1.0, 0.0, 0.0]), ("b", [0.0, 1.0, 0.0]), ("c", [0.9, 0.1, 0.0])):
        await gom.save(Chunk(id=id_, embedding=embedding))
    table = await side_table(pm)
    assert await count(pm, f"{table}_q") == 3
    return table


async def test_a_search_catches_the_side_table_up_with_the_nodes_written_since_and_finds_them(
    gom: StatelessGraphObjectManager, pm: PersistenceManager
):
    table = await written(gom, pm)
    assert await nearest(gom, [1.0, 0.0, 0.0]) == ["a", "c", "b"]
    assert await count(pm, f"{table}_q") == 0
    assert await count(pm, table) == 3
    await gom.save(Chunk(id="b", embedding=[1.0, 0.05, 0.0]))
    assert await count(pm, f"{table}_q") == 1
    assert await nearest(gom, [1.0, 0.0, 0.0]) == ["a", "b", "c"]
    assert await count(pm, f"{table}_q") == 0


async def test_a_node_of_another_size_or_none_is_left_out_of_the_side_table_and_the_search(
    gom: StatelessGraphObjectManager, pm: PersistenceManager
):
    table = await written(gom, pm)
    await gom.save(Chunk(id="d", embedding=[1.0, 0.0]))
    await gom.save(Chunk(id="e"))
    assert await nearest(gom, [1.0, 0.0, 0.0]) == ["a", "c", "b"]
    assert await count(pm, table) == 3


async def test_a_search_in_a_transaction_catches_up_within_it(gom: StatelessGraphObjectManager, pm: PersistenceManager):
    table = await written(gom, pm)
    async with transaction(rollback=True):
        await gom.save(Chunk(id="d", embedding=[1.0, 0.0, 0.0]))
        assert sorted((await nearest(gom, [1.0, 0.0, 0.0]))[:2]) == ["a", "d"]
        assert await count(pm, f"{table}_q") == 0
    # Rolled back with the transaction: the node, and the catch-up the search ran in it.
    assert await count(pm, f"{table}_q") == 3
    assert await nearest(gom, [1.0, 0.0, 0.0]) == ["a", "c", "b"]


async def test_a_search_on_a_connection_that_may_only_read_finds_the_nodes_without_the_side_table(
    gom: StatelessGraphObjectManager, pm: PersistenceManager, sqlite_registry: DatabaseRegistry
):
    table = await written(gom, pm)
    provider = sqlite_registry.connection_provider("sqlite")
    assert isinstance(provider, SqliteConnectionProvider)
    connection = await provider.connect()
    assert isinstance(connection, SqliteConnection)
    # The pool's one connection, given back to it so: the search next takes it.
    connection.session.execute("PRAGMA query_only = 1", {}).close()
    await connection.release()
    try:
        assert await nearest(gom, [1.0, 0.0, 0.0]) == ["a", "c", "b"]
        assert await count(pm, f"{table}_q") == 3
    finally:
        connection = await provider.connect()
        assert isinstance(connection, SqliteConnection)
        connection.session.execute("PRAGMA query_only = 0", {}).close()
        await connection.release()


async def test_a_search_on_a_file_another_connection_keeps_locked_finds_the_nodes_without_the_side_table(path: str):
    registry = DatabaseRegistry()
    registry.register(SqliteConnectionProvider("sqlite", path, busy_timeout=50))
    try:
        pm = PersistenceManagerFactory(registry).get("sqlite")
        gom = StatelessGraphObjectManager(pm)
        table = await written(gom, pm)
        writer = apsw.Connection(path)
        writer.execute("BEGIN IMMEDIATE").close()
        try:
            assert await nearest(gom, [1.0, 0.0, 0.0]) == ["a", "c", "b"]
            assert await count(pm, f"{table}_q") == 3
        finally:
            writer.execute("ROLLBACK").close()
            writer.close()
        assert await nearest(gom, [1.0, 0.0, 0.0]) == ["a", "c", "b"]
        assert await count(pm, f"{table}_q") == 0
    finally:
        await registry.close()


async def test_an_index_whose_side_table_was_dropped_is_searched_through_each_nodes_json(
    gom: StatelessGraphObjectManager, pm: PersistenceManager
):
    table = await written(gom, pm)
    await pm.execute(QuerySpecification[Any](f"DROP TABLE {table}"))
    assert await nearest(gom, [1.0, 0.0, 0.0]) == ["a", "c", "b"]
    assert await count(pm, f"{table}_q") == 3
