"""
A DrivineError says which of Neo4j's failures it is, alike on every store (liberation-data/drivine-cypher-spec#1019):
`gql_status`, `gql_causes` and `neo4j_code`, read from the Neo4j driver's error on Neo4j, and on a SQL store from the
code a compiled statement's failure carries in its text, or that the store's own error maps to. host.yaml's
`failures` pins the codes and how a host reads them, and tests/unit/test_host_spec.py runs its steps; these drive each
driver's error through `DrivineError.with_root_cause`, as a failed statement raises it.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

import apsw
import oracledb
import psycopg
import psycopg.errors
import pytest
from neo4j.exceptions import Neo4jError

from drivine import DrivineError
from drivine.fail_code import CODES, carried, failure_of


def raised(cause: BaseException) -> DrivineError:
    """The error a failed statement raises for `cause`, raised from it, as each persistence manager raises it."""
    try:
        try:
            raise cause
        except BaseException as error:
            raise DrivineError.with_root_cause(error) from error
    except DrivineError as error:
        return error


def test_a_failure_drivine_fail_raises_on_sqlite_carries_its_code_and_says_its_message_alone() -> None:
    error = DrivineError.failing("22N38>22N03|substring() takes a length from 0 to 2147483647, as in Neo4j. -1")
    assert str(error) == "substring() takes a length from 0 to 2147483647, as in Neo4j. -1"
    assert (error.gql_status, error.gql_causes) == ("22N38", ("22N03",))
    assert error.neo4j_code == "Neo.ClientError.Statement.ArgumentError"


def test_a_failure_whose_neo4j_error_code_is_not_its_codes_carries_neo4js_after_the_chain() -> None:
    error = DrivineError.failing(
        "22003>22N03;Neo.ClientError.Statement.TypeError|integer, 99999999999999999999, is too large"
    )
    assert str(error) == "integer, 99999999999999999999, is too large"
    assert (error.gql_status, error.neo4j_code) == ("22003", "Neo.ClientError.Statement.TypeError")


def test_drivine_not_held_is_no_neo4j_error() -> None:
    error = DrivineError.failing("DRIVINE_NOT_HELD;Neo.ClientError.Statement.TypeError|A year the store doesn't hold")
    assert (error.gql_status, error.gql_causes, error.neo4j_code) == ("DRIVINE_NOT_HELD", (), None)
    assert str(error) == "A year the store doesn't hold"


def test_a_text_that_carries_no_code_is_raised_as_it_is() -> None:
    for text in ("A node is deleted that still has relationships", "ABCDE|five capitals and a bar, but no code"):
        error = DrivineError.failing(text)
        assert str(error) == text
        assert (error.gql_status, error.gql_causes, error.neo4j_code) == (None, (), None)


def test_a_failure_drivine_fail_raised_reaches_the_caller_with_its_code_through_sqlite() -> None:
    connection = apsw.Connection(":memory:")

    def fail(text: str) -> None:
        raise DrivineError.failing(text)

    connection.create_scalar_function("drivine_fail", fail, 1)
    with pytest.raises(DrivineError) as caught:
        connection.execute("SELECT drivine_fail('22012>22N28|/ by zero')").fetchall()
    error = raised(caught.value)
    assert (str(error), error.gql_status, error.gql_causes) == ("/ by zero", "22012", ("22N28",))


def test_a_failure_the_modules_sqlite_extension_raises_carries_its_code_behind_the_function_s_name() -> None:
    error = raised(
        apsw.SQLError(
            "drivine_percentile: 22003>22N03|percentileCont() takes a percentile from 0.0 to 1.0, as in Neo4j: 1.5"
        )
    )
    assert str(error) == "percentileCont() takes a percentile from 0.0 to 1.0, as in Neo4j: 1.5"
    assert (error.gql_status, error.neo4j_code) == ("22003", "Neo.ClientError.Statement.ArgumentError")


def test_sqlites_own_unique_constraint_error_is_neo4js() -> None:
    connection = apsw.Connection(":memory:")
    connection.execute("CREATE TABLE t (k UNIQUE); INSERT INTO t VALUES (1)")
    with pytest.raises(apsw.ConstraintError) as caught:
        connection.execute("INSERT INTO t VALUES (1)")
    error = raised(caught.value)
    assert (error.gql_status, error.gql_causes) == ("22N79", ("22N80",))
    assert error.neo4j_code == "Neo.ClientError.Schema.ConstraintValidationFailed"
    assert str(error) == str(caught.value)


def test_a_sqlite_error_that_quotes_a_result_codes_name_is_not_that_result() -> None:
    # SQLite's result is read from apsw's number for it, never from the text, which may quote a user's value: an
    # error of a function that names SQLITE_CONSTRAINT_UNIQUE in its words, as a value it was given, is no broken
    # constraint (drivine4j's text scan read one as it: liberation-data/drivine4j#1043).
    connection = apsw.Connection(":memory:")

    def failing(value: str) -> None:
        raise apsw.SQLError(f"drivine_x: no JSON value: {value}")

    connection.create_scalar_function("failing", failing, 1)
    quoted = "[SQLITE_CONSTRAINT_UNIQUE] (org.sqlite.SQLiteException: [SQLITE_CONSTRAINT_UNIQUE] UNIQUE constraint"
    with pytest.raises(apsw.SQLError) as caught:
        connection.execute("SELECT failing(?)", (quoted,)).fetchall()
    assert raised(caught.value).gql_status is None


def test_sqlites_other_constraint_errors_are_its_own() -> None:
    connection = apsw.Connection(":memory:")
    connection.execute("CREATE TABLE t (k NOT NULL)")
    with pytest.raises(apsw.ConstraintError) as caught:
        connection.execute("INSERT INTO t VALUES (NULL)")
    assert raised(caught.value).gql_status is None


def postgres_error(kind: type[psycopg.Error], primary: str, whole: str) -> psycopg.Error:
    """A Postgres error whose primary message is `primary`, its text with its context `whole`, as psycopg gives them."""
    given = type(
        kind.__name__, (kind,), {"__module__": kind.__module__, "diag": SimpleNamespace(message_primary=primary)}
    )
    return given(whole)


def test_postgres_reads_the_code_in_the_primary_message_alone() -> None:
    other = "22G03>22N39|A property is a list of one kind, as in Neo4j"
    error = raised(
        postgres_error(
            psycopg.errors.RaiseException,
            "22G03>22N31|Cannot merge the following node because of null property value for 'id'.",
            "22G03>22N31|Cannot merge the following node because of null property value for 'id'.\n"
            f"CONTEXT:  PL/pgSQL function inline_code_block line 9 at RAISE: '{other}'",
        )
    )
    assert (error.gql_status, error.gql_causes) == ("22G03", ("22N31",))
    assert str(error) == "Cannot merge the following node because of null property value for 'id'."


def test_postgres_reads_the_code_inside_the_cast_s_quotes() -> None:
    text = (
        'invalid input syntax for type integer: "22N38>22N03|left() takes a length from 0 to 2147483647, '
        'as in Neo4j. -1"'
    )
    error = raised(postgres_error(psycopg.errors.InvalidTextRepresentation, text, text))
    assert str(error) == "left() takes a length from 0 to 2147483647, as in Neo4j. -1"
    assert error.gql_status == "22N38"


def test_a_driver_error_with_no_server_message_is_read_by_its_text() -> None:
    # psycopg's diag has no primary message, nor python-oracledb's argument a message, for an error made by hand.
    for given in (
        psycopg.errors.InvalidTextRepresentation("22N38>22N03|left() takes a length from 0, as in Neo4j. -1"),
        oracledb.DatabaseError("ORA-20419: 22N38>22N03|left() takes a length from 0, as in Neo4j. -1"),
    ):
        error = raised(given)
        assert (str(error), error.gql_status) == ("left() takes a length from 0, as in Neo4j. -1", "22N38")


@pytest.mark.parametrize(
    ("kind", "text", "code", "neo4j"),
    [
        (psycopg.errors.DivisionByZero, "division by zero", "22012", "Neo.ClientError.Statement.ArithmeticError"),
        (
            psycopg.errors.UniqueViolation,
            "duplicate key value",
            "22N79",
            "Neo.ClientError.Schema.ConstraintValidationFailed",
        ),
        (
            psycopg.errors.InvalidRegularExpression,
            "invalid regular expression",
            "22000",
            "Neo.ClientError.Statement.SemanticError",
        ),
        (
            psycopg.errors.DatetimeFieldOverflow,
            'date/time field value out of range: "2021-02-30"',
            "22000",
            "Neo.ClientError.Statement.SyntaxError",
        ),
        (psycopg.errors.DatetimeFieldOverflow, "timestamp out of range", None, None),
    ],
)
def test_postgres_own_errors_map_by_their_sqlstate(
    kind: type[psycopg.Error], text: str, code: str | None, neo4j: str | None
) -> None:
    error = raised(postgres_error(kind, text, text))
    assert (error.gql_status, error.neo4j_code) == (code, neo4j)
    assert str(error) == text


def oracle_error(code: str, text: str) -> oracledb.DatabaseError:
    """An Oracle error of `code` whose text is `text`, as python-oracledb gives it."""
    return oracledb.DatabaseError(SimpleNamespace(full_code=code, message=text))


def test_oracle_reads_the_code_before_its_call_stack() -> None:
    text = (
        "ORA-20419: 22G03>22N01|A condition is a truth value or null, as in Neo4j, not a number\n"
        'ORA-06512: at "DRIVINE.DRIVINE_FAIL", line 6'
    )
    error = raised(oracle_error("ORA-20419", text))
    assert str(error) == "A condition is a truth value or null, as in Neo4j, not a number"
    assert (error.gql_status, error.gql_causes) == ("22G03", ("22N01",))


def test_oracle_reads_the_code_in_ora_01722_s_detail_line_without_the_help_link() -> None:
    text = (
        "ORA-01722: unable to convert string value containing 'N' to a number: \n"
        "ORA-03302: (ORA-01722 details) invalid string value: 22N38>22N03|substring() takes a start from 0 to "
        "2147483647, as in Neo4j. -1\n\nhttps://docs.oracle.com/error-help/db/ora-01722/"
    )
    error = raised(oracle_error("ORA-01722", text))
    assert str(error) == "substring() takes a start from 0 to 2147483647, as in Neo4j. -1"
    assert error.gql_status == "22N38"


@pytest.mark.parametrize(
    ("ora", "code"),
    [
        ("ORA-01476", "22012"),
        ("ORA-00001", "22N79"),
        ("ORA-12726", "22000"),
        ("ORA-01839", "22000"),
        ("ORA-01722", None),
    ],
)
def test_oracles_own_errors_map_by_their_number(ora: str, code: str | None) -> None:
    assert raised(oracle_error(ora, f"{ora}: the store's own words")).gql_status == code


def neo4j_error(**metadata: Any) -> Neo4jError:
    return Neo4jError._hydrate_gql(**metadata)  # pyright: ignore[reportPrivateUsage]


def test_on_neo4j_the_fields_are_the_driver_s() -> None:
    error = raised(
        neo4j_error(
            gql_status="52N37",
            message="vector of the wrong kind",
            description="procedure exception",
            neo4j_code="Neo.ClientError.Statement.TypeError",
            diagnostic_record={"_classification": "CLIENT_ERROR"},
            cause={
                "gql_status": "22N38",
                "message": "invalid argument",
                "description": "d",
                "diagnostic_record": {},
                "cause": {"gql_status": "22N01", "message": "type", "description": "d", "diagnostic_record": {}},
            },
        )
    )
    assert (error.gql_status, error.gql_causes) == ("52N37", ("22N38", "22N01"))
    assert error.neo4j_code == "Neo.ClientError.Statement.TypeError"


def test_a_graph_engine_s_error_that_reads_like_a_code_is_not_read_as_one() -> None:
    falkordb_like = type("ResponseError", (Exception,), {"__module__": "redis.exceptions"})
    assert raised(falkordb_like("22012>22N28|/ by zero")).gql_status is None


def test_an_error_of_no_store_says_no_failure() -> None:
    error = raised(ValueError("something else"))
    assert (error.gql_status, error.gql_causes, error.neo4j_code) == (None, (), None)
    assert failure_of(KeyError("k")) is None


def test_a_drivine_error_wrapped_again_keeps_its_failure() -> None:
    inner = DrivineError.failing("25N13|A node or a relationship the statement deleted is read")
    assert raised(inner).failure == inner.failure


def test_each_code_is_its_chain_of_gqlstates() -> None:
    for code in CODES.values():
        assert ">".join((code.gql_status, *code.gql_causes)) == code.code
    assert carried("a 22G03>22N01 word, no bar") is None


def test_an_error_raised_from_none_hides_the_one_it_was_raised_while_handling() -> None:
    try:
        try:
            raise apsw.SQLError("drivine_fail: 22012>22N28|/ by zero")
        except apsw.SQLError:
            raise ValueError("another failure") from None
    except ValueError as error:
        assert failure_of(error) is None


def test_an_error_raised_while_handling_another_failure_says_its_own() -> None:
    # A statement that fails while the caller handles an earlier failure, in an `except` block, is raised with that one
    # as its `__context__`: it is no cause of the new one, whose code and message are its own.
    try:
        raise DrivineError.failing("22012>22N28|/ by zero")
    except DrivineError:
        error = raised(apsw.SQLError("SQLError: no such table: t"))
    assert (str(error), error.gql_status, error.gql_causes, error.neo4j_code) == (
        "SQLError: no such table: t",
        None,
        (),
        None,
    )


def test_a_neo4j_error_of_a_driver_before_gqlstates_says_its_code_alone() -> None:
    # Drivers before 5.26 give a Neo4jError its code and no GQLSTATE.
    older = type("Neo4jError", (Neo4jError,), {"gql_status": None, "code": "Neo.ClientError.Statement.ArithmeticError"})
    found = failure_of(older("/ by zero"))
    assert found is not None
    assert (found.gql_status, found.gql_causes, found.neo4j_code) == (
        None,
        (),
        "Neo.ClientError.Statement.ArithmeticError",
    )


def test_oracles_unique_constraint_error_is_neo4js_whatever_value_its_detail_line_quotes() -> None:
    # Oracle 23ai's ORA-00001 quotes the row it was broken with before its call stack (ORA-03301), any text a property
    # holds: the store raised the error itself, so no code is read in it.
    text = (
        "ORA-00001: unique constraint (DRIVINE.DRIVINE_UQ_P_K) violated on table DRIVINE.DRIVINE_NODE columns "
        "(SYS_NC00012$)\nORA-03301: (ORA-00001 details) row with column values (SYS_NC00012$:'22G03>22N01|x') "
        "already exists\nORA-06512: at line 5"
    )
    error = raised(oracle_error("ORA-00001", text))
    assert (error.gql_status, error.gql_causes) == ("22N79", ("22N80",))
    assert error.neo4j_code == "Neo.ClientError.Schema.ConstraintValidationFailed"
    assert error.failure is not None and error.failure.message is None


def test_a_long_run_of_white_space_in_a_stores_error_is_read_in_time() -> None:
    # A value a failure names may be any text: a run of white space before no context, nor before Oracle's help link,
    # is read once, not once from each of its characters.
    spaces = " " * 200_000
    started = time.monotonic()
    assert carried(f"no code{spaces}x") is None
    found = carried(f"22N38>22N01|abs() takes a number, as in Neo4j, not a text: a{spaces}b")
    assert time.monotonic() - started < 2
    assert found is not None and found.message.endswith(f"a{spaces}b")


def test_a_failures_message_keeps_every_line_of_the_value_it_names() -> None:
    error = DrivineError.failing("22N38>22N01|abs() takes a number, as in Neo4j, not a text: first\nsecond")
    assert str(error) == "abs() takes a number, as in Neo4j, not a text: first\nsecond"
    text = 'invalid input syntax for type integer: "22N38>22N03|left() takes a length from 0, as in Neo4j: a\nb"'
    assert str(raised(postgres_error(psycopg.errors.InvalidTextRepresentation, text, text))) == (
        "left() takes a length from 0, as in Neo4j: a\nb"
    )


@pytest.mark.parametrize(
    "value", ["a\nDETAIL:  b", "a ORA-06512: at line 5", "a\n  Where: b", "a https://docs.oracle.com/error-help/db/x/"]
)
def test_a_message_the_store_hands_on_alone_keeps_a_value_that_reads_like_a_stores_context(value: str) -> None:
    # SQLite's error has no context, nor Postgres's primary message: a value the failure names that reads like one is
    # the message's, and Oracle's help link too.
    message = f"abs() takes a number, as in Neo4j, not a text: {value}"
    assert str(DrivineError.failing(f"22N38>22N01|{message}")) == message
    assert str(raised(apsw.SQLError(f"SQLError: drivine_abs: 22N38>22N01|{message}"))) == message
    text = f'invalid input syntax for type integer: "22N38>22N01|{message}"'
    assert str(raised(postgres_error(psycopg.errors.InvalidTextRepresentation, text, text))) == message


def test_a_value_that_holds_white_space_other_than_ascii_s_before_a_context_word_is_the_message_s() -> None:
    # A store's context starts after ASCII white space, as drivine4j's Java reads `\s`: a value a failure names that
    # holds a no-break space or a line separator before a context's word, or Oracle's help link, is the message's.
    for value in ("a\u00a0Detail: b", "a\u2028https://docs.oracle.com/error-help/db/x/"):
        message = f"abs() takes a number, as in Neo4j, not a text: {value}"
        text = f'ORA-20419: 22N38>22N01|{message}\nORA-06512: at "DRIVINE.DRIVINE_FAIL", line 6'
        assert str(raised(oracle_error("ORA-20419", text))) == message


def test_a_code_a_carrier_puts_in_parentheses_says_its_message_without_the_closing_one() -> None:
    found = carried("[SQLITE_ERROR] SQL error or missing database (22012>22N28|/ by zero)")
    assert found is not None and (found.code.code, found.message) == ("22012>22N28", "/ by zero")


def test_errors_that_cause_each_other_are_each_read_once() -> None:
    first, second = ValueError("first"), ValueError("second")
    first.__cause__, second.__cause__ = second, first
    assert failure_of(first) is None


def test_on_memgraph_the_fields_are_the_neo4j_driver_s_for_a_server_that_gives_no_gqlstate() -> None:
    # Memgraph's server gives its own error code and no GQLSTATE: the driver it shares with Neo4j gives its general one.
    memgraph = Neo4jError._hydrate_neo4j(  # pyright: ignore[reportPrivateUsage]
        code="Memgraph.ClientError.MemgraphError.MemgraphError", message="22012>22N28|/ by zero"
    )
    error = raised(memgraph)
    assert (error.gql_status, error.gql_causes) == ("50N42", ())
    assert error.neo4j_code == "Memgraph.ClientError.MemgraphError.MemgraphError"
    assert str(error) == str(memgraph)


def test_an_oracle_error_with_no_arguments_says_no_failure() -> None:
    error = raised(oracledb.DatabaseError())
    assert (error.gql_status, error.gql_causes, error.neo4j_code) == (None, (), None)
