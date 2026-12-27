"""
A vector index on SQLite is a side table of its label's nodes' packed embeddings
(liberation-data/drivine-cypher-spec#834): the node table's triggers queue each node written, and a search that reads
the table catches it up first, where it is behind, in its own transaction. Where the catch-up can't write, on a
connection that may only read or a file another connection keeps locked, the search runs as it is, and finds the nodes
its queue holds from each one's JSON beside the table. An index whose side table was dropped by hand is searched through
each node's JSON.
"""

from __future__ import annotations

from typing import Annotated, Any

import apsw

from drivine import (
    CursorSpecification,
    DatabaseRegistry,
    ModelRegistry,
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
from drivine.backend.nearest_search import NearestSearch
from drivine.backend.sqlite.sqlite_backend import SqliteBackend
from drivine.backend.sqlite.sqlite_graph import SqliteGraph
from drivine.connection.sqlite.sqlite_connection import SqliteConnection
from drivine.connection.sqlite.sqlite_connection_provider import SqliteConnectionProvider
from drivine.cypher.shared_compiler import VectorIndexFound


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


async def test_a_search_for_more_than_a_32_bit_count_gives_every_node(
    gom: StatelessGraphObjectManager, pm: PersistenceManager
):
    await written(gom, pm)
    found = await gom.load_nearest(Chunk, [1.0, 0.0, 0.0], top_k=2**40, search_k=2**41)
    assert [it.value.id for it in found] == ["a", "c", "b"]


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


class TenantChunk(Chunk, labels=["Tenant"]):
    pass


async def test_a_partitioned_search_reads_the_partitions_side_table_and_only_its_nodes(
    gom: StatelessGraphObjectManager, pm: PersistenceManager
):
    await written(gom, pm)
    await gom.indexes.ensure(vector_index("Tenant", "embedding", 3))
    await gom.save(TenantChunk(id="t1", embedding=[0.8, 0.6, 0.0]))
    await gom.save(TenantChunk(id="t2", embedding=[0.0, 0.0, 1.0]))
    [table] = await pm.query(
        QuerySpecification[Any]("SELECT object_name FROM drivine_schema WHERE label = 'Tenant'").map(
            lambda row: row["object_name"]
        )
    )
    for _ in range(2):
        found = await gom.load_nearest(Chunk, [1.0, 0.0, 0.0], top_k=10, partition_label="Tenant")
        assert [it.value.id for it in found] == ["t1", "t2"]
        assert await count(pm, f"{table}_q") == 0
        assert await count(pm, table) == 2


async def test_a_cursor_over_a_search_reads_the_nodes_queued_since_without_catching_the_side_table_up(
    gom: StatelessGraphObjectManager, pm: PersistenceManager
):
    table = await written(gom, pm)
    backend = SqliteBackend(SqliteGraph())
    lookup = backend.vector_index("Chunk", "embedding")
    index = lookup.found(await pm.query(lookup.statement.spec()))
    assert index == VectorIndexFound(3, table)
    model = ModelRegistry().fragment(Chunk)
    statement = backend.nearest(model, NearestSearch("Chunk", "embedding", "COSINE", 10, dimensions=3, index=index))
    assert statement.catch_up is not None
    spec = CursorSpecification[Any](statement.text).bind(
        {**statement.bindings, statement.vector_parameter: [1.0, 0.0, 0.0], "_threshold": None}
    )
    spec.full_text_catch_up = statement.catch_up
    rows = [row async for row in await pm.open_cursor(spec)]
    assert [it["result"]["value"]["props"]["id"] for it in rows] == ["a", "c", "b"]
    # Read as it is: the nodes still queued are measured by their JSON, and the table is left behind.
    assert await count(pm, f"{table}_q") == 3
