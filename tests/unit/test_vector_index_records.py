"""
The graph's vector indexes a Cypher statement on a SQL store is compiled knowing, so `db.index.vector.queryNodes` finds
an index by name (liberation-data/drivine-cypher-spec#160): read from the catalog's records as they are, only for a
statement that may call the procedure, and given to the shared module as its request's `graph.vectorIndexes`, which
every other request leaves out. No database is needed: the catalog's rows are given as a connection gives them.
"""

import json
import logging
import uuid
from decimal import Decimal
from typing import Any

import pytest

from drivine import DrivineError, QuerySpecification, cypher_statement
from drivine.backend.sql import vector_index_records as records
from drivine.connection import vector_index_catalog
from drivine.connection.oracle.oracle_connection import OracleConnection
from drivine.connection.oracle.oracle_result_mapper import OracleResultMapper
from drivine.connection.postgres.postgres_connection import PostgresConnection
from drivine.connection.sqlite import sqlite_connection
from drivine.cypher import shared_compiler
from drivine.cypher.shared_compiler import VectorIndexEntry, compile_cypher
from drivine.sync.connection import vector_index_catalog as sync_vector_index_catalog
from drivine.sync.connection.oracle.oracle_connection import OracleConnection as SyncOracleConnection
from drivine.sync.connection.postgres.postgres_connection import PostgresConnection as SyncPostgresConnection

SEARCH = "CALL db.index.vector.queryNodes('chunk_cos', 2, [1.0, 0.0, 0.0]) YIELD node, score RETURN node.id, score"

CHUNK_COS = VectorIndexEntry("Chunk", "embedding", 3, "COSINE", "chunk_cos")


def item(
    name: str | None = "Chunk_embedding_vector",
    properties: list[str] | None = None,
    dimensions: Any = 3,
    similarity: Any = "COSINE",
    aliases: list[str] | None = None,
) -> dict[str, Any]:
    """A vector index's record, as `records` gives it."""
    details: dict[str, Any] = {"dimensions": dimensions, "similarity": similarity}
    if aliases is not None:
        details["aliases"] = aliases
    return {
        "label": "Chunk",
        "properties": properties if properties is not None else ["embedding"],
        "name": name,
        "details": details,
    }


class Requests:
    """The shared module's entry, recording each request it is given."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.compile = shared_compiler._compiler(lambda: "drivine-cypher-compiler is not installed.")

    def __call__(self, request: str) -> str:
        self.sent.append(json.loads(request))
        return self.compile(request)


@pytest.fixture
def requests(monkeypatch: pytest.MonkeyPatch) -> Requests:
    recording = Requests()
    monkeypatch.setattr(shared_compiler, "_compile", recording)
    return recording


@pytest.mark.parametrize("store", ["POSTGRES", "ORACLE", "SQLITE"])
def test_a_request_carries_the_vector_indexes_as_the_module_reads_them_only_where_given(
    store: Any, requests: Requests
) -> None:
    compile_cypher(SEARCH, {}, store, "g", vector_indexes=[CHUNK_COS, VectorIndexEntry("Doc", "e", 2, "EUCLIDEAN")])
    compile_cypher("RETURN 1", {}, store, "g")
    given, plain = (it["graph"] for it in requests.sent)
    assert given["vectorIndexes"] == [
        {"name": "chunk_cos", "label": "Chunk", "property": "embedding", "dimensions": 3, "similarity": "COSINE"},
        {"label": "Doc", "property": "e", "dimensions": 2, "similarity": "EUCLIDEAN"},
    ]
    assert "vectorIndexes" not in plain
    # Every other key as a request without them has it, in the same order, so the goldens and the bench hold.
    assert list(given)[:-1] == list(plain)
    assert {key: it for key, it in given.items() if key != "vectorIndexes"} == plain


@pytest.mark.parametrize("store", ["POSTGRES", "ORACLE", "SQLITE"])
def test_a_search_compiles_on_an_index_given_and_is_refused_on_one_not_given(store: Any) -> None:
    compiled = compile_cypher(SEARCH, {}, store, "g", vector_indexes=[CHUNK_COS])
    assert "g_node" in compiled.sql.lower()
    with pytest.raises(DrivineError, match="The index 'chunk_cos' does not exist"):
        compile_cypher(SEARCH, {}, store, "g")
    with pytest.raises(DrivineError, match="does not exist"):
        compile_cypher(SEARCH, {}, store, "g", vector_indexes=[VectorIndexEntry("Chunk", "embedding", 3, "COSINE")])


def test_a_record_is_its_index_by_its_name_and_by_each_alias() -> None:
    found = records.entries(
        [
            {"item": item(aliases=["chunk_cos", "Chunk_embedding_vector", "chunks"])},
            {"item": item(name=None, properties=["other"], dimensions="2", similarity="EUCLIDEAN")},
        ]
    )
    assert found == (
        VectorIndexEntry("Chunk", "embedding", 3, "COSINE", "Chunk_embedding_vector"),
        VectorIndexEntry("Chunk", "embedding", 3, "COSINE", "chunk_cos"),
        VectorIndexEntry("Chunk", "embedding", 3, "COSINE", "chunks"),
        VectorIndexEntry("Chunk", "other", 2, "EUCLIDEAN"),
    )


def test_a_sqlite_records_side_table_is_read_for_its_name_and_each_alias_and_given_as_vector_tables(
    requests: Requests,
) -> None:
    named = {**item(aliases=["chunk_cos"]), "table": "g_v2_Chunkembedding_1a2b3c"}
    unnamed = {**item(name=None, properties=["other"]), "table": "g_v2_Chunkother_4d5e6f"}
    found = records.entries([{"item": named}, {"item": unnamed}, {"item": {**item(name="bare"), "table": None}}])
    assert [(it.name, it.table) for it in found] == [
        ("Chunk_embedding_vector", "g_v2_Chunkembedding_1a2b3c"),
        ("chunk_cos", "g_v2_Chunkembedding_1a2b3c"),
        (None, "g_v2_Chunkother_4d5e6f"),
        ("bare", None),
    ]
    compiled = compile_cypher(SEARCH, {}, "SQLITE", "g", vector_indexes=found)
    # Keyed by the name the module finds each index by, an unnamed one's `<label>_<property>_vector`; none for an index
    # whose record names no table, which is searched through each node's JSON.
    assert requests.sent[-1]["graph"]["vectorTables"] == {
        "Chunk_embedding_vector": "g_v2_Chunkembedding_1a2b3c",
        "chunk_cos": "g_v2_Chunkembedding_1a2b3c",
        "Chunk_other_vector": "g_v2_Chunkother_4d5e6f",
    }
    assert "g_v2_Chunkembedding_1a2b3c" in compiled.sql
    compile_cypher(SEARCH, {}, "SQLITE", "g", vector_indexes=[CHUNK_COS])
    assert "vectorTables" not in requests.sent[-1]["graph"]


def test_gives_a_name_once_a_records_own_before_anothers_alias_with_that_records_side_table(
    requests: Requests,
) -> None:
    """
    A DDL name given to one index (`Place_e_vector`, on Chunk) that another index later takes as its own (on Place) is
    the other's: the module searches the first index of a name, and `vectorTables` is keyed by name, so given twice it
    could read Place's side table filtered by Chunk's label (liberation-data/drivine-python#677). Two aliases alike are
    the first record's.
    """

    def record(label: str, name: str, aliases: list[str], table: str) -> dict[str, Any]:
        return {"item": {**item(name=name, properties=["e"], aliases=aliases), "label": label, "table": table}}

    found = records.entries(
        [
            record("Chunk", "Chunk_e_vector", ["Place_e_vector", "shared"], "g_v2_Chunke_1a2b3c"),
            record("Place", "Place_e_vector", ["shared"], "g_v2_Placee_4d5e6f"),
        ]
    )
    assert [(it.name, it.label, it.table) for it in found] == [
        ("Chunk_e_vector", "Chunk", "g_v2_Chunke_1a2b3c"),
        ("shared", "Chunk", "g_v2_Chunke_1a2b3c"),
        ("Place_e_vector", "Place", "g_v2_Placee_4d5e6f"),
    ]
    compiled = compile_cypher(
        "CALL db.index.vector.queryNodes('Place_e_vector', 2, [1.0, 0.0, 0.0]) YIELD node RETURN node",
        {},
        "SQLITE",
        "g",
        vector_indexes=found,
    )
    assert requests.sent[-1]["graph"]["vectorTables"]["Place_e_vector"] == "g_v2_Placee_4d5e6f"
    assert "g_v2_Placee_4d5e6f" in compiled.sql
    assert "g_v2_Chunke_1a2b3c" not in compiled.sql


def test_an_unnamed_records_name_is_its_own_before_anothers_alias() -> None:
    found = records.entries(
        [
            {"item": item(name="chunk_cos", aliases=["Chunk_other_vector"])},
            {"item": item(name=None, properties=["other"])},
        ]
    )
    assert [(it.name, it.property) for it in found] == [("chunk_cos", "embedding"), (None, "other")]


def test_a_name_owned_by_a_record_the_module_cant_take_is_no_others_alias() -> None:
    """
    The index named `doc_dot` is left out, so a search of it is refused as one not made, not run on the index another
    record's DDL alias gave that name; an unnamed record left out keeps its `<label>_<property>_vector` alike.
    """
    found = records.entries(
        [
            {"item": item(aliases=["doc_dot", "Chunk_other_vector", "chunks"])},
            {"item": item(name="doc_dot", similarity="DOT")},
            {"item": item(name=None, properties=["other"], dimensions=0)},
        ]
    )
    assert [it.name for it in found] == ["Chunk_embedding_vector", "chunks"]


def test_a_blank_name_is_read_as_none_and_a_blank_alias_left_out_so_every_search_isnt_refused(
    requests: Requests,
) -> None:
    """
    The module refuses a name of only whitespace, failing every vector search of the graph: a blank own name is read
    as none, so the index is found by `<label>_<property>_vector`, and a blank alias is left out
    (liberation-data/drivine-cypher-spec#991).
    """
    found = records.entries(
        [
            {"item": {**item(name="  ", aliases=["", " ", "kept"]), "table": "g_v2_Chunkembedding_1a2b3c"}},
            {"item": item(name="", properties=["other"])},
        ]
    )
    assert [(it.name, it.property) for it in found] == [(None, "embedding"), ("kept", "embedding"), (None, "other")]
    compiled = compile_cypher(
        "CALL db.index.vector.queryNodes('Chunk_embedding_vector', 2, [1.0, 0.0, 0.0]) YIELD node RETURN node",
        {},
        "SQLITE",
        "g",
        vector_indexes=found,
    )
    assert requests.sent[-1]["graph"]["vectorTables"] == {
        "Chunk_embedding_vector": "g_v2_Chunkembedding_1a2b3c",
        "kept": "g_v2_Chunkembedding_1a2b3c",
    }
    assert "g_v2_Chunkembedding_1a2b3c" in compiled.sql


def test_an_alias_that_isnt_text_is_left_out_rather_than_searched_by_its_printed_form() -> None:
    """A null or a number among a record's aliases names no index, as drivine4j reads them, not 'None' or '5'."""
    found = records.entries([item(name="chunks", aliases=[None, 5, "kept"])])  # type: ignore[list-item]
    assert [it.name for it in found] == ["chunks", "kept"]


def test_a_blank_named_records_default_name_is_its_own_before_anothers_alias_of_it() -> None:
    """A record named only blanks still owns `<label>_<property>_vector`, though another's alias of it is first."""
    found = records.entries(
        [
            {**item(name="other", aliases=["Chunk_embedding_vector"]), "table": "first"},
            {**item(name=" "), "table": "own"},
        ]
    )
    assert [(it.name, it.table) for it in found] == [("other", "first"), (None, "own")]


@pytest.mark.parametrize("dimensions", [3, 3.0, "3", " 3 ", "3.0", "30E-1", Decimal(3)])
def test_reads_a_records_dimensions_as_a_whole_number_however_the_store_gives_it(dimensions: Any) -> None:
    (found,) = records.entries([item(dimensions=dimensions)])
    assert found.dimensions == 3
    assert type(found.dimensions) is int


@pytest.mark.parametrize("dimensions", ["3", "3.0", "3E0", "30E-1", '"3"', '" 3 "', "1e2", '"1e2"'])
def test_reads_a_records_dimensions_from_its_json_text_exactly_as_drivine4j_does(dimensions: str) -> None:
    """A size written as a JSON number or its text, as the record's `details` holds it (drivine-cypher-spec#991)."""
    record = item()
    record["details"] = f'{{"dimensions": {dimensions}, "similarity": "COSINE"}}'
    (found,) = records.entries([record])
    assert found.dimensions == (100 if "e2" in dimensions else 3)
    assert type(found.dimensions) is int


@pytest.mark.parametrize(
    "dimensions",
    ["3.0000000000000000001", '"3.0000000000000000001"', "2.5", "0", "-3", "1E400", '"1E400"', "2147483648", '"x"'],
)
def test_leaves_out_a_record_whose_json_size_isnt_a_whole_number_drivine4j_takes(dimensions: str) -> None:
    """A size a float would round to a whole number, as `json.loads` would read 3.0000000000000000001, is none."""
    record = item(name="other")
    record["details"] = f'{{"dimensions": {dimensions}, "similarity": "COSINE"}}'
    assert records.entries([record, item()]) == (
        VectorIndexEntry("Chunk", "embedding", 3, "COSINE", "Chunk_embedding_vector"),
    )


@pytest.mark.parametrize("dimensions", ['"+3"', '"3."', '".3e1"'])
def test_reads_a_signed_or_bare_pointed_size_as_drivine4j_does(dimensions: str) -> None:
    record = item()
    record["details"] = f'{{"dimensions": {dimensions}, "similarity": "COSINE"}}'
    (found,) = records.entries([record])
    assert found.dimensions == 3


@pytest.mark.parametrize(
    "dimensions",
    [
        '"3_000"',
        '"1_0"',
        # Digits of another script, which Decimal reads and drivine4j and Drivine for TypeScript don't.
        '"\u0663"',
        '"\uff13"',
        "1E999999999",
        '"1E999999999"',
        "1E+999999999999999999999",
        '"1E+999999999999999999999"',
        '"NaN"',
        '"Infinity"',
        '"sNaN"',
        '"0x10"',
        '"-0"',
        "9" * 5000,
    ],
)
def test_leaves_out_a_record_whose_size_drivine4j_refuses_and_it_still_holds_its_name(dimensions: str) -> None:
    """
    Python's Decimal reads `3_000` as 3000, where drivine4j's BigDecimal refuses it; a size of a billion digits is
    refused at once, not built; and one past what a Decimal holds, or of more digits than Python reads as an int, leaves
    out its record alone, which still holds its name, rather than failing the read. Read from the record's text, as
    SQLite gives it whole.
    """
    record = json.dumps(item(name="chunk_cos")).replace('"dimensions": 3', f'"dimensions": {dimensions}')
    assert records.entries([{"item": record}, item(aliases=["chunk_cos"])]) == (
        VectorIndexEntry("Chunk", "embedding", 3, "COSINE", "Chunk_embedding_vector"),
    )


@pytest.mark.parametrize(
    "dimensions",
    [
        float("nan"),
        float("inf"),
        1e300,
        2**31,
        -(2**31),
        Decimal("sNaN"),
        Decimal("NaN"),
        Decimal("3.0000000000000000001"),
        Decimal("1E999999999"),
    ],
)
def test_leaves_out_a_record_whose_size_a_driver_gives_as_no_whole_java_int(dimensions: Any) -> None:
    """A number as psycopg (a float) or Oracle's driver (a Decimal) may give it, read without failing the read."""
    assert records.entries([item(name="other", dimensions=dimensions), item()]) == (
        VectorIndexEntry("Chunk", "embedding", 3, "COSINE", "Chunk_embedding_vector"),
    )


def test_a_number_as_a_records_similarity_past_what_a_decimal_holds_is_none_drivine_knows() -> None:
    record = item(name="other")
    record["details"] = '{"dimensions": 3, "similarity": 1E+999999999999999999999}'
    assert records.entries([record, item()]) == (
        VectorIndexEntry("Chunk", "embedding", 3, "COSINE", "Chunk_embedding_vector"),
    )


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_details_that_arent_json_though_python_reads_them_are_no_details(constant: str) -> None:
    """
    `json.loads` takes `NaN` and `Infinity`, which drivine4j and Drivine for TypeScript don't, so such details, as
    SQLite may hold them, give no size, and the record is left out, still holding its name.
    """
    record = item(name="chunk_cos")
    record["details"] = f'{{"dimensions": 3, "similarity": "COSINE", "other": {constant}}}'
    assert records.entries([record, item(aliases=["chunk_cos"])]) == (
        VectorIndexEntry("Chunk", "embedding", 3, "COSINE", "Chunk_embedding_vector"),
    )


@pytest.mark.parametrize("similarity", [None, "absent"])
def test_a_record_that_names_no_similarity_measures_by_cosine(similarity: Any) -> None:
    record = item(similarity=similarity)
    if similarity == "absent":
        del record["details"]["similarity"]
    (found,) = records.entries([record])
    assert found.similarity == "COSINE"


@pytest.mark.parametrize("similarity", ["cosine", "Euclidean", "", " ", "DOT", 1])
def test_leaves_out_a_record_whose_similarity_isnt_one_drivine_writes(similarity: Any) -> None:
    """Read as drivine4j reads it: COSINE or EUCLIDEAN exactly, in capitals."""
    assert records.entries([item(name="other", similarity=similarity), item()]) == (
        VectorIndexEntry("Chunk", "embedding", 3, "COSINE", "Chunk_embedding_vector"),
    )


def test_reads_a_record_given_as_json_text_as_sqlite_and_oracle_may_give_one() -> None:
    record = item()
    record["details"] = json.dumps(record["details"])
    assert records.entries([{"item": json.dumps(record)}]) == (
        VectorIndexEntry("Chunk", "embedding", 3, "COSINE", "Chunk_embedding_vector"),
    )


@pytest.mark.parametrize(
    "record",
    [
        item(properties=["a", "b"]),
        item(properties=[]),
        item(dimensions=None),
        item(dimensions=0),
        item(dimensions=2.5),
        item(dimensions=True),
        item(name="other", similarity="DOT"),
        "not json",
        None,
    ],
)
def test_leaves_out_a_record_the_module_cant_take(record: Any) -> None:
    assert records.entries([record, item()]) == (
        VectorIndexEntry("Chunk", "embedding", 3, "COSINE", "Chunk_embedding_vector"),
    )


@pytest.mark.parametrize(
    "cypher",
    [
        SEARCH,
        "call DB.INDEX.VECTOR.QUERYNODES('i', 1, [1.0]) YIELD node RETURN node",
        "CALL db.index.vector.`queryNodes`('i', 1, [1.0]) YIELD node RETURN node",
        "CALL db.index.vector .queryNodes('i', 1, [1.0]) YIELD node RETURN node",
    ],
)
def test_a_statement_that_may_call_the_procedure_searches_vectors(cypher: str) -> None:
    assert records.searches_vectors(cypher)


def test_a_statement_that_names_no_procedure_searches_none() -> None:
    assert not records.searches_vectors("MATCH (n:Chunk) RETURN n.embedding")


@pytest.mark.parametrize("store", ["POSTGRES", "ORACLE", "SQLITE"])
def test_reads_every_record_of_a_vector_index_whether_or_not_its_object_is_there(store: Any) -> None:
    statement = records.records(store, "g")
    assert "g_schema" in statement
    assert "VECTOR_INDEX" in statement
    if store == "ORACLE":
        # A record of the kind this library wrote before drivine4j's is read too (see recorded_as).
        assert "'VECTOR_INDEX', 'VECTOR'" in statement
    # The listing's test that the record's object is there: an HNSW index dropped by hand leaves its record searchable.
    assert "to_regclass" not in statement
    assert "user_indexes" not in statement
    # On SQLite the side table is looked for, but only to name it: a record whose table is gone is still read.
    assert "sqlite_master" not in statement.split(" FROM g_schema c ")[1]


class Catalog:
    """A connection whose catalog has the table, or not, and gives `rows`: each statement it runs is recorded."""

    def __init__(self, made: bool, rows: list[Any]) -> None:
        self.made = made
        self.rows = rows
        self.ran: list[str] = []

    def answer(self, spec: QuerySpecification[Any]) -> list[Any]:
        assert spec.statement is not None
        self.ran.append(spec.statement.text)
        if '"made"' in spec.statement.text:
            return [{"made": 1 if self.made else 0}]
        return self.rows


class AsyncCatalog(Catalog):
    async def query(self, spec: QuerySpecification[Any]) -> list[Any]:
        return self.answer(spec)


class SyncCatalog(Catalog):
    def query(self, spec: QuerySpecification[Any]) -> list[Any]:
        return self.answer(spec)


async def read(sync: bool, catalog: Catalog, cypher: str) -> tuple[VectorIndexEntry, ...]:
    spec = QuerySpecification[Any](cypher_statement(cypher)).finalized_copy("SQL")
    if sync:
        return sync_vector_index_catalog.vector_indexes(catalog, "SQLITE", "g", spec)  # pyright: ignore[reportArgumentType]
    return await vector_index_catalog.vector_indexes(catalog, "SQLITE", "g", spec)  # pyright: ignore[reportArgumentType]


@pytest.mark.parametrize("sync", [False, True])
async def test_a_statement_without_the_procedure_reads_no_catalog(sync: bool) -> None:
    catalog = (SyncCatalog if sync else AsyncCatalog)(True, [item()])
    assert await read(sync, catalog, "MATCH (n:Chunk) RETURN n") == ()
    plain = QuerySpecification[Any]("SELECT 'querynodes'").finalized_copy("SQL")
    if sync:
        assert sync_vector_index_catalog.vector_indexes(catalog, "SQLITE", "g", plain) == ()  # pyright: ignore[reportArgumentType]
    else:
        assert await vector_index_catalog.vector_indexes(catalog, "SQLITE", "g", plain) == ()  # pyright: ignore[reportArgumentType]
    assert catalog.ran == []


@pytest.mark.parametrize("sync", [False, True])
async def test_a_search_reads_the_catalogs_records_where_its_table_is_there(sync: bool) -> None:
    catalog = (SyncCatalog if sync else AsyncCatalog)(True, [{"item": item(aliases=["chunk_cos"])}])
    assert await read(sync, catalog, SEARCH) == (
        VectorIndexEntry("Chunk", "embedding", 3, "COSINE", "Chunk_embedding_vector"),
        CHUNK_COS,
    )
    assert catalog.ran == [records.catalog_made("SQLITE", "g"), records.records("SQLITE", "g")]


@pytest.mark.parametrize("sync", [False, True])
async def test_a_search_on_a_graph_without_a_catalog_reads_no_records_and_finds_no_index(sync: bool) -> None:
    catalog = (SyncCatalog if sync else AsyncCatalog)(False, [item()])
    assert await read(sync, catalog, SEARCH) == ()
    assert catalog.ran == [records.catalog_made("SQLITE", "g")]


def catalog_rows(spec: QuerySpecification[Any]) -> list[Any]:
    """The catalog of a graph with the index `chunk_cos`, as Postgres and SQLite give its rows."""
    assert spec.statement is not None
    if '"made"' in spec.statement.text:
        return [{"made": 1}]
    return [{"item": item(aliases=["chunk_cos"])}]


@pytest.mark.parametrize("sync", [False, True])
async def test_postgres_compiles_a_search_knowing_the_graphs_vector_indexes(
    sync: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = QuerySpecification[Any](cypher_statement(SEARCH)).finalized_copy("SQL")
    if sync:
        connection: Any = SyncPostgresConnection(None, None, "s", "g")
        monkeypatch.setattr(connection, "query", catalog_rows)
        monkeypatch.setattr(connection, "_keeps_fail", lambda: True)
        sql, compiled = connection._compiled(spec)
    else:
        connection = PostgresConnection(None, None, "s", "g")

        async def query(it: QuerySpecification[Any]) -> list[Any]:
            return catalog_rows(it)

        async def keeps_fail() -> bool:
            return True

        monkeypatch.setattr(connection, "query", query)
        monkeypatch.setattr(connection, "_keeps_fail", keeps_fail)
        sql, compiled = await connection._compiled(spec)
    assert compiled is not None
    assert "g_node" in sql.statement.text


@pytest.mark.parametrize("sync", [False, True])
async def test_oracle_compiles_a_search_knowing_the_graphs_vector_indexes(
    sync: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = QuerySpecification[Any](cypher_statement(SEARCH)).finalized_copy("SQL")
    if sync:
        connection: Any = SyncOracleConnection(None, None, "s", "g", "db|me")
        monkeypatch.setattr(connection, "query", catalog_rows)
        monkeypatch.setattr(connection, "_indexed", lambda: frozenset())
        monkeypatch.setattr(connection, "_calls", lambda function: True)
        monkeypatch.setattr(connection, "_calls_nulls_equal", lambda: True)
        monkeypatch.setattr(connection, "_calls_era", lambda: True)
        sql = connection._compiled(spec)
    else:
        connection = OracleConnection(None, None, "s", "g", "db|me")

        async def query(it: QuerySpecification[Any]) -> list[Any]:
            return catalog_rows(it)

        async def yes(*_: Any) -> bool:
            return True

        async def indexed() -> frozenset[tuple[str, str]]:
            return frozenset()

        monkeypatch.setattr(connection, "query", query)
        monkeypatch.setattr(connection, "_indexed", indexed)
        monkeypatch.setattr(connection, "_calls", yes)
        monkeypatch.setattr(connection, "_calls_nulls_equal", yes)
        monkeypatch.setattr(connection, "_calls_era", yes)
        sql = await connection._compiled(spec)
    assert "G_NODE" in sql.statement.text.upper()


def test_sqlite_compiles_a_search_knowing_the_vector_indexes_it_is_given() -> None:
    spec = QuerySpecification[Any](cypher_statement(SEARCH)).finalized_copy("SQL")
    statement, _, compiled = sqlite_connection._compiled(spec, "g", (CHUNK_COS,))
    assert compiled
    assert "drivine_similarity" in statement
    with pytest.raises(DrivineError, match="does not exist"):
        sqlite_connection._compiled(spec, "g")


# drivine4j's decision table (liberation-data/drivine4j#1032, VectorIndexesTest "a record's properties and details are
# read by one rule for every store"), row for row: a record's details, its properties, and what it is given as (size,
# similarity, aliases), or None where it is left out, still holding its name (liberation-data/drivine-python#681).
DRIVINE4J_RECORDS: list[tuple[str | None, str | None, tuple[int, str, list[str]] | None]] = [
    ('{"dimensions": 3, "similarity": "COSINE"}', '["embedding"]', (3, "COSINE", [])),
    ('{"dimensions": 3, "similarity": "EUCLIDEAN"}', '["embedding"]', (3, "EUCLIDEAN", [])),
    ('{"dimensions": 3}', '["embedding"]', (3, "COSINE", [])),
    ('{"dimensions": 3, "similarity": null}', '["embedding"]', (3, "COSINE", [])),
    ('{"dimensions": 3, "similarity": ""}', '["embedding"]', None),
    ('{"dimensions": 3, "similarity": " "}', '["embedding"]', None),
    ('{"dimensions": 3, "similarity": "cosine"}', '["embedding"]', None),
    ('{"dimensions": 3, "similarity": " COSINE"}', '["embedding"]', None),
    ('{"dimensions": 3, "similarity": "DOT"}', '["embedding"]', None),
    ('{"dimensions": 3, "similarity": 1}', '["embedding"]', None),
    ('{"dimensions": 3, "similarity": true}', '["embedding"]', None),
    ('{"dimensions": 3, "similarity": ["COSINE"]}', '["embedding"]', None),
    ('{"dimensions": 3, "similarity": {"name": "COSINE"}}', '["embedding"]', None),
    ('{"dimensions": 3.0}', '["embedding"]', (3, "COSINE", [])),
    ('{"dimensions": 3e0}', '["embedding"]', (3, "COSINE", [])),
    ('{"dimensions": 2147483647}', '["embedding"]', (2147483647, "COSINE", [])),
    ('{"dimensions": "3"}', '["embedding"]', (3, "COSINE", [])),
    ('{"dimensions": " 3 "}', '["embedding"]', (3, "COSINE", [])),
    ('{"dimensions": "3.0"}', '["embedding"]', (3, "COSINE", [])),
    ('{"dimensions": 1e2}', '["embedding"]', (100, "COSINE", [])),
    ('{"dimensions": "1e2"}', '["embedding"]', (100, "COSINE", [])),
    ('{"dimensions": "+3"}', '["embedding"]', (3, "COSINE", [])),
    ('{"dimensions": ".5e1"}', '["embedding"]', (5, "COSINE", [])),
    ('{"dimensions": "3."}', '["embedding"]', (3, "COSINE", [])),
    ('{"dimensions": 3.5}', '["embedding"]', None),
    ('{"dimensions": 3.0000000000000000001}', '["embedding"]', None),
    ('{"dimensions": "3.0000000000000000001"}', '["embedding"]', None),
    ('{"dimensions": 2147483648}', '["embedding"]', None),
    ('{"dimensions": 1e1000000}', '["embedding"]', None),
    ('{"dimensions": 0}', '["embedding"]', None),
    ('{"dimensions": -3}', '["embedding"]', None),
    ('{"dimensions": "3.5"}', '["embedding"]', None),
    ('{"dimensions": "three"}', '["embedding"]', None),
    ('{"dimensions": "0x10"}', '["embedding"]', None),
    ('{"dimensions": "3 3"}', '["embedding"]', None),
    ('{"dimensions": "٣"}', '["embedding"]', None),
    ('{"dimensions": "-3"}', '["embedding"]', None),
    ('{"dimensions": "0"}', '["embedding"]', None),
    ('{"dimensions": ""}', '["embedding"]', None),
    ('{"dimensions": true}', '["embedding"]', None),
    ('{"dimensions": false}', '["embedding"]', None),
    ('{"dimensions": null}', '["embedding"]', None),
    ('{"dimensions": [3]}', '["embedding"]', None),
    ('{"dimensions": {"n": 3}}', '["embedding"]', None),
    ('{"similarity": "COSINE"}', '["embedding"]', None),
    (
        '{"dimensions": 3, "aliases": ["a", " ", "", 1, null, true, ["b"], {"c": "d"}, "e"]}',
        '["embedding"]',
        (3, "COSINE", ["a", "e"]),
    ),
    ('{"dimensions": 3, "aliases": {"x": "a"}}', '["embedding"]', (3, "COSINE", [])),
    ('{"dimensions": 3, "aliases": "a"}', '["embedding"]', (3, "COSINE", [])),
    ('{"dimensions": 3, "aliases": null}', '["embedding"]', (3, "COSINE", [])),
    ('{"dimensions": 3, "aliases": "[\\"a\\"]"}', '["embedding"]', (3, "COSINE", [])),
    ("not json", '["embedding"]', None),
    ("", '["embedding"]', None),
    (None, '["embedding"]', None),
    ("null", '["embedding"]', None),
    ("3", '["embedding"]', None),
    ('[{"dimensions": 3}]', '["embedding"]', None),
    ('{"dimensions": 3} and more', '["embedding"]', None),
    ('{"dimensions": 3, "dimensions": 4}', '["embedding"]', (4, "COSINE", [])),
    ('{"dimensions": 3}', '["a", "b"]', None),
    ('{"dimensions": 3}', "[]", None),
    ('{"dimensions": 3}', "[1]", None),
    ('{"dimensions": 3}', "[null]", None),
    ('{"dimensions": 3}', '"embedding"', None),
    ('{"dimensions": 3}', "embedding", None),
    ('{"dimensions": 3}', '{"p": "embedding"}', None),
    ('{"dimensions": 3}', None, None),
]


@pytest.mark.parametrize(("details", "properties", "expected"), DRIVINE4J_RECORDS)
def test_a_records_properties_and_details_are_read_as_drivine4j_reads_them(
    details: str | None, properties: str | None, expected: tuple[int, str, list[str]] | None
) -> None:
    taken = {"label": "X", "properties": properties, "name": "x_vec", "details": details}
    found = records.entries([taken, item(name="good_vec", aliases=["x_vec"])])
    given = [it for it in found if it.label == "X"]
    if expected is None:
        assert given == []
        assert [it.name for it in found] == ["good_vec"]
    else:
        dimensions, similarity, aliases = expected
        assert given == [
            VectorIndexEntry("X", "embedding", dimensions, similarity, name)  # pyright: ignore[reportArgumentType]
            for name in ["x_vec", *aliases]
        ]


def test_reads_oracles_records_as_its_result_mapper_gives_their_columns() -> None:
    """
    Oracle's records are rows of four columns, named as `records` quotes them, each as python-oracledb gives it: the
    properties' text (a VARCHAR2), and the details' JSON text (a CLOB fetched as text), read exactly.
    """
    statement = records.records("ORACLE", "g")
    columns = ["label", "properties", "name", "details"]
    assert all(f'AS "{it}"' in statement for it in columns)
    rows = OracleResultMapper().map_query_results(
        [
            ("Chunk", '["embedding"]', "Chunk_embedding_vector", '{"dimensions": 3, "aliases": ["chunk_cos"]}'),
            ("Chunk", '["other"]', "other", '{"dimensions": 3.0000000000000000001, "similarity": "COSINE"}'),
        ],
        columns,
        QuerySpecification[Any]("SELECT 1"),
    )
    assert records.entries(rows) == (
        VectorIndexEntry("Chunk", "embedding", 3, "COSINE", "Chunk_embedding_vector"),
        VectorIndexEntry("Chunk", "embedding", 3, "COSINE", "chunk_cos"),
    )


def test_a_similarity_drivine_doesnt_know_is_warned_of_once_for_each_graph_index_and_similarity(
    caplog: pytest.LogCaptureFixture,
) -> None:
    graph = f"warned_{uuid.uuid4().hex[:8]}"
    for _ in range(3):
        records.entries([item(name="dot_vec", similarity="cosine"), item()], graph)
    (warning,) = [it.getMessage() for it in caplog.records if it.levelno == logging.WARNING]
    assert "dot_vec" in warning and "'cosine'" in warning and f"'{graph}'" in warning
    records.entries([item(name="dot_vec", similarity="DOT")], graph)
    assert len([it for it in caplog.records if it.levelno == logging.WARNING]) == 2


@pytest.mark.parametrize("property", [1, None])
def test_an_unnamed_record_over_no_text_property_holds_no_name(property: Any) -> None:
    """As drivine4j reads it: there is no `<label>_<property>_vector` to hold, so another's alias of that is given."""
    alias = f"Chunk_{property}_vector"
    found = records.entries([item(name=None, properties=[property]), item(aliases=[alias])])
    assert [it.name for it in found] == ["Chunk_embedding_vector", alias]


def test_an_unnamed_record_is_warned_of_by_its_default_name_and_one_left_out_for_its_size_isnt(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """As drivine4j's `of` warns: only of a record left out for its similarity alone, named as a search names it."""
    graph = f"warned_{uuid.uuid4().hex[:8]}"
    records.entries([item(name=None, similarity="DOT"), item(name="sized", dimensions=0, similarity="DOT")], graph)
    (warning,) = [it.getMessage() for it in caplog.records if it.levelno == logging.WARNING]
    assert "Chunk_embedding_vector" in warning and "sized" not in warning


def test_an_alias_of_the_modules_whitespace_is_blank_and_one_of_another_code_point_is_a_name() -> None:
    """
    U+001C, U+001D, U+001F, U+00A0 and U+3000 are whitespace, as Kotlin's `Char.isWhitespace` has them; U+FEFF and
    U+0085 aren't, though Python's `isspace` counts U+0085 (liberation-data/drivine-cypher-spec#996).
    """
    record = item(name="cell_vec")
    record["details"] = (
        '{"dimensions": 3, "similarity": "COSINE", '
        '"aliases": ["\\u001F", "\\u001C\\u001D", "\\u00A0", "\\u3000", "\\uFEFF", "\\u0085", "x"]}'
    )
    assert [it.name for it in records.entries([record])] == ["cell_vec", "\ufeff", "\x85", "x"]


def test_a_name_of_the_modules_whitespace_is_none_and_one_of_another_code_point_is_its_name() -> None:
    blank = item(name="\x1f")
    other = {**item(name="\ufeff"), "label": "Other"}
    nel = {**item(name="\x85"), "label": "Nel"}
    assert [(it.label, it.name) for it in records.entries([blank, other, nel])] == [
        ("Chunk", None),
        ("Other", "\ufeff"),
        ("Nel", "\x85"),
    ]


@pytest.mark.parametrize(
    ("dimensions", "expected"),
    [("\\u001F3\\u001E", 3), ("\\u00A04\\u3000", 4), ("\\uFEFF3", None), ("\\u00853", None)],
)
def test_a_sizes_text_is_trimmed_of_the_modules_whitespace_only(dimensions: str, expected: int | None) -> None:
    record = item()
    record["details"] = f'{{"dimensions": "{dimensions}", "similarity": "COSINE"}}'
    assert [it.dimensions for it in records.entries([record])] == ([] if expected is None else [expected])
