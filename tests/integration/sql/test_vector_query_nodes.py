"""
Neo4j's `CALL db.index.vector.queryNodes(name, k, vector)` on each SQL store, through a PersistenceManager: compiled by
the shared module given the graph's vector indexes as its catalog records them
(liberation-data/drivine-cypher-spec#160), so a search finds an index made through the schema API by its name, and one
Neo4j's DDL made by the DDL's name, and scores its nodes as Neo4j does: (1 + cos) / 2 by cosine, 1 / (1 + d²) by
euclidean. An index the graph has not made is refused as Neo4j refuses one that doesn't exist, and so is a `k` or a
vector Neo4j fails. Each test has a graph of its own, so the indexes are its alone.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

from drivine import (
    CursorSpecification,
    DrivineError,
    PersistenceManager,
    PersistenceManagerFactory,
    QuerySpecification,
    StatelessGraphObjectManager,
    transaction,
    vector_index,
)
from drivine.backend.oracle.oracle_graph import OracleGraph
from drivine.connection.database_type import DatabaseType
from drivine.query.statement import cypher_statement
from tests.integration.sql.new_graph import drop_graph, registry_on

TOLERANCE = 1e-6

CHUNKS = (
    "CREATE (:Chunk {id: 'a', embedding: [1.0, 0.0, 0.0]}), (:Chunk {id: 'b', embedding: [0.0, 1.0, 0.0]}), "
    "(:Chunk {id: 'c', embedding: [0.6, 0.8, 0.0]}), (:Chunk {id: 'g', embedding: [-1.0, 0.0, 0.0]}), "
    "(:Chunk {id: 'f'}), (:Other {id: 'o', embedding: [1.0, 0.0, 0.0]}), "
    "(:Place {id: 'p', embedding: [3.0, 4.0, 0.0]}), (:Place {id: 'q', embedding: [0.0, 0.0, 0.0]}), "
    "(:Place {id: 'r', embedding: [1.0, 1.0, 1.0]})"
)
"""
The nodes searched. From [1, 0, 0] by cosine, `a` scores 1.0, `c` 0.8, `b` 0.5 and `g` 0.0; `f` has no embedding, and
`o` isn't a Chunk. From [0, 0, 0] by euclidean, `q` scores 1.0, `r` 1 / (1 + 3) and `p` 1 / (1 + 25).
"""

SEARCH = "CALL db.index.vector.queryNodes({name}, {k}, {vector}) YIELD node, score RETURN node.id AS id, score"


class Graph:
    """A graph of the test's own on one SQL store, and the managers over it."""

    def __init__(self, store: str, name: str) -> None:
        self.store = store
        self.name = name
        self.registry = registry_on(store, name)
        factory = PersistenceManagerFactory(self.registry)
        self.pm: PersistenceManager = factory.get(store, "NON_TRANSACTIONAL")
        self.transactional: PersistenceManager = factory.get(store, "TRANSACTIONAL")
        self.gom = StatelessGraphObjectManager(self.pm)

    async def cypher(self, statement: str, parameters: dict[str, Any] | None = None) -> list[Any]:
        return await self.pm.query(QuerySpecification[Any](cypher_statement(statement)).bind(parameters))

    async def search(
        self,
        name: str,
        k: Any = 2,
        vector: Any = "[1.0, 0.0, 0.0]",
        parameters: dict[str, Any] | None = None,
        pm: PersistenceManager | None = None,
    ) -> list[tuple[str, float]]:
        statement = cypher_statement(SEARCH.format(name=name, k=k, vector=vector))
        return scored(await (pm or self.pm).query(QuerySpecification[Any](statement).bind(parameters)))

    async def ddl(self, statement: str) -> None:
        await self.pm.execute(QuerySpecification[Any](cypher_statement(statement)))

    async def sql(self, statement: str) -> list[Any]:
        return await self.pm.query(QuerySpecification[Any](statement))

    async def drop(self) -> None:
        if self.pm.type is DatabaseType.ORACLE:
            for label in ("Chunk", "Place"):
                table = OracleGraph(self.name).vectors(label, "embedding")
                await self.pm.execute(QuerySpecification[Any](f"DROP TABLE IF EXISTS {table} PURGE"))
        await drop_graph(self.pm, self.name)
        await self.registry.close()


@pytest.fixture
async def graph(store: str) -> AsyncIterator[Graph]:
    made = Graph(store, f"vqn_{uuid.uuid4().hex[:8]}")
    try:
        yield made
    finally:
        await made.drop()


def scored(rows: list[Any]) -> list[tuple[str, float]]:
    return [tuple(it.values()) if isinstance(it, dict) else tuple(it) for it in rows]  # pyright: ignore[reportUnknownArgumentType, reportUnknownVariableType]


def assert_scored(expected: list[tuple[str, float]], actual: list[tuple[str, float]]) -> None:
    assert [id for id, _ in actual] == [id for id, _ in expected], f"scored {actual}"
    for (id, score), (_, got) in zip(expected, actual, strict=True):
        assert got == pytest.approx(score, abs=TOLERANCE), f"{id} in {actual}"


async def test_finds_an_index_the_schema_api_made_by_its_name_and_scores_by_cosine_as_neo4j(graph: Graph):
    await graph.gom.indexes.ensure(vector_index("Chunk", "embedding", 3))
    await graph.cypher(CHUNKS)
    assert_scored([("a", 1.0), ("c", 0.8)], await graph.search("'Chunk_embedding_vector'"))
    assert_scored(
        [("a", 1.0), ("c", 0.8), ("b", 0.5), ("g", 0.0)], await graph.search("'Chunk_embedding_vector'", k=10)
    )


async def test_finds_an_index_neo4js_ddl_made_by_the_ddls_name(graph: Graph):
    await graph.ddl(
        "CREATE VECTOR INDEX chunk_cos FOR (c:Chunk) ON c.embedding OPTIONS {indexConfig: "
        "{`vector.dimensions`: 3, `vector.similarity_function`: 'cosine'}}"
    )
    await graph.cypher(CHUNKS)
    assert_scored([("a", 1.0), ("c", 0.8)], await graph.search("'chunk_cos'"))
    # The name the schema API gives it, which it goes by too.
    assert_scored([("a", 1.0), ("c", 0.8)], await graph.search("'Chunk_embedding_vector'"))


async def test_scores_by_euclidean_as_neo4j_and_binds_k_and_the_vector_as_parameters(graph: Graph):
    await graph.gom.indexes.ensure(vector_index("Place", "embedding", 3, "EUCLIDEAN"))
    await graph.cypher(CHUNKS)
    assert_scored(
        [("q", 1.0), ("r", 0.25)],
        await graph.search("'Place_embedding_vector'", "$k", "$vector", {"k": 2, "vector": [0.0] * 3}),
    )
    # The index's table is read as the statement is compiled, so its name is written, not bound.
    with pytest.raises(DrivineError, match="with its index named by a string"):
        await graph.search("$name", parameters={"name": "Place_embedding_vector"})


@pytest.mark.rolls_back
async def test_searches_inside_a_transaction_on_its_connection_and_leaves_the_transaction_open(graph: Graph):
    await graph.gom.indexes.ensure(vector_index("Chunk", "embedding", 3))
    async with transaction(rollback=True):
        await graph.transactional.execute(QuerySpecification[Any](cypher_statement(CHUNKS)))
        # The catalog is read on the transaction's connection, so the search finds the nodes written in it; and the
        # transaction goes on after, where on Postgres a read of the catalog that failed would have ended it.
        assert_scored([("a", 1.0), ("c", 0.8)], await graph.search("'Chunk_embedding_vector'", pm=graph.transactional))
        assert_scored([("a", 1.0), ("c", 0.8)], await graph.search("'Chunk_embedding_vector'", pm=graph.transactional))
    assert await graph.search("'Chunk_embedding_vector'") == []


async def test_a_cursor_compiles_a_search_knowing_the_graphs_vector_indexes(graph: Graph):
    await graph.gom.indexes.ensure(vector_index("Chunk", "embedding", 3))
    await graph.cypher(CHUNKS)
    statement = SEARCH.format(name="'Chunk_embedding_vector'", k=2, vector="[1.0, 0.0, 0.0]")
    async with await graph.pm.open_cursor(CursorSpecification[Any](cypher_statement(statement))) as cursor:
        assert_scored([("a", 1.0), ("c", 0.8)], scored([it async for it in cursor]))


async def test_refuses_an_index_the_graph_has_not_made(graph: Graph):
    await graph.gom.indexes.ensure(vector_index("Chunk", "embedding", 3))
    await graph.cypher(CHUNKS)
    with pytest.raises(DrivineError, match="The index 'missing' does not exist"):
        await graph.search("'missing'")


async def test_refuses_a_k_or_a_vector_neo4j_fails(graph: Graph):
    await graph.gom.indexes.ensure(vector_index("Chunk", "embedding", 3))
    with pytest.raises(DrivineError, match="takes a whole number of neighbours, not 2.0"):
        await graph.search("'Chunk_embedding_vector'", k="2.0")
    with pytest.raises(DrivineError, match="takes a number of neighbours from 1 to 2147483647, not 0"):
        await graph.search("'Chunk_embedding_vector'", k=0)
    with pytest.raises(DrivineError, match="is of vectors of 3 dimensions, and the query vector has 2"):
        await graph.search("'Chunk_embedding_vector'", vector="[1.0, 0.0]")


async def test_refuses_a_search_on_a_graph_whose_catalog_is_not_there_as_one_of_an_index_not_made(graph: Graph):
    await graph.cypher(CHUNKS)
    await graph.sql(
        f"DROP TABLE {graph.name}_schema PURGE"
        if graph.pm.type is DatabaseType.ORACLE
        else f"DROP TABLE {graph.name}_schema"
    )
    with pytest.raises(DrivineError, match="The index 'Chunk_embedding_vector' does not exist"):
        await graph.search("'Chunk_embedding_vector'")


async def test_postgres_finds_an_index_whose_hnsw_index_was_dropped_through_its_record(graph: Graph):
    if graph.pm.type is not DatabaseType.POSTGRES:
        pytest.skip("Only Postgres makes an index object a record outlives: SQLite makes none, Oracle a side table.")
    await graph.gom.indexes.ensure(vector_index("Chunk", "embedding", 3))
    await graph.cypher(CHUNKS)
    (made,) = await graph.sql(f"SELECT object_name FROM {graph.name}_schema WHERE kind = 'VECTOR_INDEX'")
    await graph.sql(f"DROP INDEX {made['object_name']}")
    # The schema listing leaves out a record whose object is gone; a search reads the record as it is.
    assert await graph.gom.indexes.list("VECTOR") == []
    assert_scored([("a", 1.0), ("c", 0.8)], await graph.search("'Chunk_embedding_vector'"))


async def test_an_index_whose_record_gives_a_size_no_whole_number_is_refused_though_a_float_would_round_it(
    graph: Graph,
):
    """
    The size is read from the record's JSON text exactly, as drivine4j reads it: `3.0000000000000000001` is no whole
    number, though a driver reading it as a float would take it as 3.
    """
    await graph.gom.indexes.ensure(vector_index("Chunk", "embedding", 3))
    await graph.cypher(CHUNKS)
    assert_scored([("a", 1.0), ("c", 0.8)], await graph.search("'Chunk_embedding_vector'"))
    catalog = f"{graph.name}_schema"
    if graph.pm.type is DatabaseType.POSTGRES:
        change = f"UPDATE {catalog} SET details = jsonb_set(details, '{{dimensions}}', '3.0000000000000000001'::jsonb)"
    elif graph.pm.type is DatabaseType.ORACLE:
        change = f"UPDATE {catalog} SET details = JSON_TRANSFORM(details, SET '$.dimensions' = 3.0000000000000000001)"
    else:
        change = f"UPDATE {catalog} SET details = json_set(details, '$.dimensions', json('3.0000000000000000001'))"
    await graph.pm.execute(QuerySpecification[Any](f"{change} WHERE kind = 'VECTOR_INDEX'"))
    with pytest.raises(DrivineError, match="The index 'Chunk_embedding_vector' does not exist"):
        await graph.search("'Chunk_embedding_vector'")


async def test_searches_an_index_whose_record_names_no_similarity_by_cosine(graph: Graph):
    """A record written by hand, or by a tool that leaves the default out, measures by cosine, as Neo4j does."""
    await graph.gom.indexes.ensure(vector_index("Chunk", "embedding", 3))
    await graph.cypher(CHUNKS)
    catalog = f"{graph.name}_schema"
    if graph.pm.type is DatabaseType.POSTGRES:
        change = f"UPDATE {catalog} SET details = details - 'similarity'"
    elif graph.pm.type is DatabaseType.ORACLE:
        change = f"UPDATE {catalog} SET details = JSON_TRANSFORM(details, REMOVE '$.similarity')"
    else:
        change = f"UPDATE {catalog} SET details = json_remove(details, '$.similarity')"
    await graph.pm.execute(QuerySpecification[Any](f"{change} WHERE kind = 'VECTOR_INDEX'"))
    assert_scored([("a", 1.0), ("c", 0.8)], await graph.search("'Chunk_embedding_vector'"))


@pytest.mark.parametrize("column", ["properties", "details"])
async def test_searches_past_a_record_whose_json_is_no_json(graph: Graph, column: str):
    """A record SQLite holds as other than JSON is left out, rather than failing every vector search of the graph."""
    if graph.pm.type is not DatabaseType.SQLITE:
        pytest.skip("Postgres and Oracle hold details only as JSON")
    await graph.gom.indexes.ensure(vector_index("Chunk", "embedding", 3))
    await graph.cypher(CHUNKS)
    await graph.pm.execute(
        QuerySpecification[Any](
            f"INSERT INTO {graph.name}_schema (kind, label, properties, name, details) VALUES "
            "('VECTOR_INDEX', 'Other', '[\"embedding\"]', 'other', '{\"dimensions\": 3}')"
        )
    )
    await graph.pm.execute(
        QuerySpecification[Any](f"UPDATE {graph.name}_schema SET {column} = 'no json' WHERE label = 'Other'")
    )
    assert_scored([("a", 1.0), ("c", 0.8)], await graph.search("'Chunk_embedding_vector'"))
