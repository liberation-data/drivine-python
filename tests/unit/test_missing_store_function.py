"""
A store made before `<graph>_list_text` (store layout drivine:17), read by a user who may not make it: the store's
failure for the missing function is told apart, and says to ensure the graph (drivine-cypher-spec#346).
"""

import oracledb
import psycopg.errors

from drivine.backend.sql.missing_store_function import missing_list_text
from tests.unit.test_oracle_stored_functions import ora


def test_postgres_undefined_function_naming_the_graphs_list_text_says_to_ensure_the_graph():
    failure = psycopg.errors.UndefinedFunction("function g_list_text(jsonb) does not exist")
    missing = missing_list_text(failure, "g")
    assert missing is not None
    assert str(missing) == (
        "g_list_text, which toString() of a list calls, is missing: it came with the store layout drivine:17, and the "
        "graph 'g' needs ensuring by a user with DDL rights - see https://drivine.org/store-layout/17/"
    )


def test_oracle_invalid_identifier_naming_the_graphs_list_text_says_to_ensure_the_graph():
    failure = oracledb.DatabaseError(
        type("Detail", (), {"code": 904, "message": 'ORA-00904: "G_LIST_TEXT": invalid identifier'})()
    )
    failure.args = ('ORA-00904: "G_LIST_TEXT": invalid identifier',)
    assert missing_list_text(failure, "g") is not None


def test_a_failure_under_another_is_found():
    try:
        try:
            raise psycopg.errors.UndefinedFunction("function g_list_text(jsonb) does not exist")
        except Exception as cause:
            raise RuntimeError("wrapped") from cause
    except RuntimeError as failure:
        assert missing_list_text(failure, "g") is not None


def test_any_other_failure_is_left_as_it_is():
    assert missing_list_text(psycopg.errors.UndefinedFunction("function other(jsonb) does not exist"), "g") is None
    assert (
        missing_list_text(psycopg.errors.UndefinedFunction("function h_list_text(jsonb) does not exist"), "g") is None
    )
    assert missing_list_text(ora(942), "g") is None
    assert missing_list_text(ValueError("g_list_text"), "g") is None
