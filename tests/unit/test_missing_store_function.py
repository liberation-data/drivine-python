"""
A store made before `<graph>_list_text` (store layout drivine:17) or `<graph>_to_float` (drivine:18), read by a user
who may not make it: the store's failure for the missing function is told apart, and says to ensure the graph
(drivine-cypher-spec#346, #633).
"""

from typing import Any

import oracledb
import psycopg.errors
import pytest

from drivine import ModelRegistry, div, refs
from drivine.backend.page import Page
from drivine.backend.postgres.postgres_backend import PostgresBackend
from drivine.backend.postgres.postgres_graph import PostgresGraph
from drivine.backend.sql.missing_store_function import STORE_LAYOUT, STORE_LAYOUT_DOCS, missing_store_function
from drivine.backend.sql.sql_graph import DEFAULT_GRAPH
from drivine.backend.store_statements import store_statements
from drivine.connection.postgres import postgres_connection
from drivine.cursor.cursor_specification import CursorSpecification
from drivine.drivine_error import DrivineError
from drivine.dsl.query import Query
from drivine.query.query_specification import QuerySpecification
from drivine.query.statement import Statement
from drivine.sync.connection.postgres import postgres_connection as sync_postgres_connection
from tests.models import Movie
from tests.unit.test_oracle_stored_functions import ora
from tests.unit.test_postgres_non_finite import AsyncCursor, Client, SyncClient, SyncCursor, compiled_as


def test_links_the_page_of_the_store_layout_the_modules_statements_mark_a_graph_with():
    # The module marks a Postgres graph's node table with the layout: the link follows it when the module moves on.
    assert STORE_LAYOUT_DOCS == "https://drivine.org/store-layout/22/"
    assert f"COMMENT ON TABLE drivine_node IS '{STORE_LAYOUT}'" in (store_statements("postgres", "drivine").ddl or [])


def test_postgres_undefined_function_naming_the_graphs_list_text_says_to_ensure_the_graph():
    failure = psycopg.errors.UndefinedFunction("function g_list_text(jsonb) does not exist")
    missing = missing_store_function(failure, "g")
    assert missing is not None
    assert str(missing) == (
        "The graph 'g' needs ensuring by a user with DDL rights: its function g_list_text, which toString() of a list "
        "calls, is missing (it came with the store layout drivine:17) - see https://drivine.org/store-layout/22/"
    )


def test_postgres_undefined_function_naming_the_graphs_text_float_says_to_ensure_the_graph():
    # Worded alike in the three libraries (liberation-data/drivine#946).
    failure = psycopg.errors.UndefinedFunction("function g_to_float(text) does not exist")
    missing = missing_store_function(failure, "g")
    assert missing is not None
    assert str(missing) == (
        "The graph 'g' needs ensuring by a user with DDL rights: its function g_to_float, which toFloat() of a text "
        "calls, is missing (it came with the store layout drivine:18) - see https://drivine.org/store-layout/22/"
    )


def test_oracle_invalid_identifier_naming_the_graphs_list_text_says_to_ensure_the_graph():
    failure = oracledb.DatabaseError(
        type("Detail", (), {"code": 904, "message": 'ORA-00904: "G_LIST_TEXT": invalid identifier'})()
    )
    failure.args = ('ORA-00904: "G_LIST_TEXT": invalid identifier',)
    assert missing_store_function(failure, "g") is not None


def test_a_failure_under_another_is_found():
    try:
        try:
            raise psycopg.errors.UndefinedFunction("function g_list_text(jsonb) does not exist")
        except Exception as cause:
            raise RuntimeError("wrapped") from cause
    except RuntimeError as failure:
        assert missing_store_function(failure, "g") is not None


def test_any_other_failure_is_left_as_it_is():
    assert missing_store_function(psycopg.errors.UndefinedFunction("function other(jsonb) does not exist"), "g") is None
    assert (
        missing_store_function(psycopg.errors.UndefinedFunction("function h_list_text(jsonb) does not exist"), "g")
        is None
    )
    assert missing_store_function(ora(942), "g") is None
    assert missing_store_function(ValueError("g_list_text"), "g") is None
    assert (
        missing_store_function(psycopg.errors.UndefinedFunction("function h_to_float(text) does not exist"), "g")
        is None
    )


def test_postgres_refusing_the_function_is_not_its_being_missing():
    # As drivine4j's JdbcConnectionTest: the name alone, under another error, is not the function missing.
    refused = psycopg.errors.InsufficientPrivilege("permission denied for function g_list_text")
    assert missing_store_function(refused, "g") is None


def test_oracle_naming_the_function_among_a_compiled_writes_block_errors_says_to_ensure_the_graph():
    message = 'ORA-06550: line 1, column 9:\nPL/SQL: ORA-00904: "G_LIST_TEXT": invalid identifier'
    failure = oracledb.DatabaseError(type("Detail", (), {"code": 6550, "message": message})())
    failure.args = (message,)
    assert missing_store_function(failure, "g") is not None


def _undefined(statement: str) -> psycopg.errors.UndefinedFunction:
    """
    Postgres's error for the default graph's function `statement` calls, where its store hasn't it: its text's float,
    `_to_float`, where the statement calls that, and its list's text, `_list_text`, otherwise.
    """
    if f"{DEFAULT_GRAPH}_to_float(" in statement:
        return psycopg.errors.UndefinedFunction(f"function {DEFAULT_GRAPH}_to_float(text) does not exist")
    return psycopg.errors.UndefinedFunction(f"function {DEFAULT_GRAPH}_list_text(jsonb) does not exist")


class Failing(AsyncCursor):
    """A cursor whose every statement fails as Postgres does where the default graph's store has not the function."""

    async def execute(self, statement: str, parameters: Any = None) -> None:
        self.record.append(statement)
        raise _undefined(statement)


class SyncFailing(SyncCursor):
    def execute(self, statement: str, parameters: Any = None) -> None:  # type: ignore[override]
        self.record.append(statement)
        raise _undefined(statement)


def ordered_by_div() -> str:
    """The object manager's own statement of a query DSL order by div(), which calls the graph's text's float."""
    registry = ModelRegistry()
    target = registry.fragment(Movie)
    backend = PostgresBackend(PostgresGraph())
    rendered = backend.render_query(
        Query(order_by=div(refs(Movie).released, 2).desc()), target, lambda it: registry.fragment(it).labels
    )
    text = backend.load_all_fragments(
        target, rendered.where, Page(rendered.order_by, rendered.skip, rendered.limit)
    ).text
    assert f"{DEFAULT_GRAPH}_to_float(" in text
    return text


@pytest.mark.parametrize("sync", [False, True])
@pytest.mark.parametrize("how", ["query", "cursor"])
async def test_a_postgres_connection_says_to_ensure_the_graph_where_a_compiled_statement_finds_the_function_missing(
    monkeypatch: pytest.MonkeyPatch, sync: bool, how: str
):
    # Async and sync, by a query and a cursor: the store's error kept as the cause. Plain SQL, which Drivine didn't
    # compile, fails with the store's own error.
    module = sync_postgres_connection if sync else postgres_connection
    compiled_as(monkeypatch, module, False, None)

    async def run(statement: Statement, store_layout: bool = False) -> None:
        client = (SyncClient if sync else Client)(SyncFailing if sync else Failing)
        connection: Any = module.PostgresConnection(client, lambda _: None, "pg.1")
        spec = QuerySpecification[Any](statement) if how == "query" else CursorSpecification[Any](statement)
        spec.store_layout = store_layout
        ran = connection.query(spec) if how == "query" else connection.open_cursor(spec)
        if not sync:
            await ran

    with pytest.raises(DrivineError, match="store-layout/22") as failed:
        await run(Statement("RETURN toString([1])", "CYPHER"))
    assert isinstance(failed.value.__cause__, psycopg.errors.UndefinedFunction)
    # The object manager's own statement, a query DSL order by div() calling the text's float, says so too.
    with pytest.raises(DrivineError) as failed:
        await run(Statement(ordered_by_div(), "SQL"), store_layout=True)
    assert str(failed.value) == (
        f"The graph '{DEFAULT_GRAPH}' needs ensuring by a user with DDL rights: its function {DEFAULT_GRAPH}_to_float, "
        "which toFloat() of a text calls, is missing (it came with the store layout drivine:18) - see "
        "https://drivine.org/store-layout/22/"
    )
    with pytest.raises(psycopg.errors.UndefinedFunction):
        await run(Statement(f"SELECT {DEFAULT_GRAPH}_list_text('[]')", "SQL"))
