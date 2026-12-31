"""
The fail channel (liberation-data/drivine-cypher-spec#1019): a compiled statement that fails as it runs, where Neo4j
fails the same statement over the same row, fails with Neo4j's code at the start of its message, `<code>|<message>`, or
`<code>;<neo4j>|<message>` where Neo4j gives the failure another error code than its code's. Each store's carrier hands
the text on inside its own error: Postgres's `<graph>_fail` and its cast of the text to an integer, Oracle's
`<graph>_fail`, a write's `RAISE_APPLICATION_ERROR` and its cast to a number (in ORA-01722's ORA-03302 detail line),
SQLite's `drivine_fail`, a write program's `raise` step and the module's host functions.

This reads the code back out of a store's error, as the spec's host.yaml `failures` pins it, so a failure raises with
Neo4j's GQLSTATE, its causes and its error code whatever store ran it. An error that carries no code is the store's
own, but for the few `NATIVE` maps to one (a division by zero, a uniqueness constraint broken, a pattern or a temporal
value's text the store can't read). The tables here are host.yaml's, which tests/unit/test_host_spec.py holds them to.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

SqlStore = Literal["postgres", "oracle", "sqlite"]

NOT_HELD = "DRIVINE_NOT_HELD"
"""Drivine's own code: the statement is Cypher Neo4j answers, and the store can't hold the value or the compiler can't
work it out on it yet. Never one of Neo4j's errors, so it has no GQLSTATE chain and no Neo4j error code."""


@dataclass(frozen=True)
class FailCode:
    """One of the codes a failure carries: its GQLSTATE chain, `22G03>22N01`, and Neo4j's error code for it."""

    code: str
    name: str
    neo4j: str | None

    @property
    def gql_status(self) -> str:
        """The chain's head: the GQLSTATE of the failure itself."""
        return self.code.split(">")[0]

    @property
    def gql_causes(self) -> tuple[str, ...]:
        """The GQLSTATE of each cause beneath the failure, outermost first; none where the code is not chained."""
        return tuple(self.code.split(">")[1:])


CODES: dict[str, FailCode] = {
    it.code: it
    for it in (
        FailCode("22G03>22N01", "TYPE_MISMATCH", "Neo.ClientError.Statement.TypeError"),
        FailCode("22G03>22N27", "ENTITY_TYPE", "Neo.ClientError.Statement.SyntaxError"),
        FailCode("22G03>22N37", "COERCION", "Neo.ClientError.Statement.TypeError"),
        FailCode("22G03>22N31", "MERGE_NULL", "Neo.ClientError.Statement.SemanticError"),
        FailCode("22G03>22N39", "PROPERTY_LIST", "Neo.ClientError.Statement.TypeError"),
        FailCode("22N38>22N01", "ARGUMENT_TYPE", "Neo.ClientError.Statement.TypeError"),
        FailCode("22N38>22N03", "ARGUMENT_VALUE", "Neo.ClientError.Statement.ArgumentError"),
        FailCode("42001>42I51", "TEMPORAL_CALL", "Neo.ClientError.Procedure.ProcedureCallFailed"),
        FailCode("22G06>22N40", "TEMPORAL_FIELD_TYPE", "Neo.ClientError.Statement.TypeError"),
        FailCode("22G08>22N40", "DURATION_FIELD_TYPE", "Neo.ClientError.Statement.TypeError"),
        FailCode("22007>22N30", "TEMPORAL_FIELD_NULL", "Neo.ClientError.Statement.ArgumentError"),
        FailCode("22000>22N11", "INVALID_VALUE", "Neo.ClientError.Statement.TypeError"),
        FailCode("22G05>22N15", "TEMPORAL_FIELD_NAME", "Neo.ClientError.Statement.TypeError"),
        FailCode("22003>22N28", "ARITHMETIC_OVERFLOW", "Neo.ClientError.Statement.ArithmeticError"),
        FailCode("22003>22N03", "NUMBER_RANGE", "Neo.ClientError.Statement.ArgumentError"),
        FailCode("22007>22N11", "TEMPORAL_FIELD_RANGE", "Neo.ClientError.Statement.ArgumentError"),
        FailCode("22007>22N03", "FRACTION_RANGE", "Neo.ClientError.Statement.ArgumentError"),
        FailCode("22007>22N36", "TEMPORAL_PARSE", "Neo.ClientError.Statement.SyntaxError"),
        FailCode("22015>22N28", "DURATION_OVERFLOW", "Neo.ClientError.Statement.ArgumentError"),
        FailCode("22012>22N28", "DIVISION_BY_ZERO", "Neo.ClientError.Statement.ArithmeticError"),
        FailCode("25N13", "DELETED_ENTITY", "Neo.ClientError.Statement.EntityNotFound"),
        FailCode("G1001", "DELETE_CONNECTED", "Neo.ClientError.Schema.ConstraintValidationFailed"),
        FailCode("22N79>22N80", "UNIQUE_CONSTRAINT", "Neo.ClientError.Schema.ConstraintValidationFailed"),
        FailCode("52N37>51N65", "VECTOR_DIMENSIONS", "Neo.ClientError.Statement.TypeError"),
        FailCode("52N37>22N06", "VECTOR_NULL", "Neo.ClientError.Statement.ArgumentError"),
        FailCode("52N37>22N38>22N01", "VECTOR_TYPE", "Neo.ClientError.Statement.TypeError"),
        FailCode("52N37>22NBG", "VECTOR_VALUE", "Neo.ClientError.Statement.ArgumentError"),
        FailCode(NOT_HELD, NOT_HELD, None),
    )
}
"""Each code a failure may carry, by its text: host.yaml's `failures.codes`."""

PATTERN = re.compile(
    r"(?:^|[^0-9A-Za-z_>])(DRIVINE_NOT_HELD|[0-9A-Z]{5}(?:>[0-9A-Z]{5})*)(?:;(Neo\.[A-Za-z]+\.[A-Za-z]+\.[A-Za-z]+))?\|"
)
"""A code in a store's error text, group 1, and the Neo4j error code after it where the failure has another than its
code's, group 2: host.yaml's `failures.pattern`."""

CONTEXT = re.compile(
    r"\s+(?:Where|Detail|Hint|Position|Location|CONTEXT|DETAIL|HINT|QUERY|STATEMENT|LINE [0-9]+):|ORA-06512:",
    re.ASCII,
)
"""Where a store's error turns to its context, which a code is never read in: Postgres's `Where:`, `Detail:` and
`Hint:` parts, which quote a write's procedure and so the text of its other failures, and Oracle's call stack.
host.yaml's `failures.context`. Its white space is ASCII's, as drivine4j's Java reads it: a value a failure names that
holds a no-break space before `Detail:` is the message's."""


@dataclass(frozen=True)
class Native:
    """An error a store raises itself, which a host maps to a code: host.yaml's `failures.native`."""

    store: SqlStore
    errors: frozenset[str]
    code: str
    neo4j: str | None = None
    message: str | None = None
    """Words the error's text holds too, where the store's code names more than one failure."""


NATIVE: tuple[Native, ...] = (
    Native("postgres", frozenset({"22012"}), "22012>22N28"),
    Native("oracle", frozenset({"ORA-01476"}), "22012>22N28"),
    Native("postgres", frozenset({"23505"}), "22N79>22N80"),
    Native("oracle", frozenset({"ORA-00001"}), "22N79>22N80"),
    Native("sqlite", frozenset({"SQLITE_CONSTRAINT_UNIQUE"}), "22N79>22N80"),
    Native("postgres", frozenset({"2201B"}), "22000>22N11", "Neo.ClientError.Statement.SemanticError"),
    Native(
        "oracle",
        frozenset(f"ORA-127{n}" for n in range(25, 34)),
        "22000>22N11",
        "Neo.ClientError.Statement.SemanticError",
    ),
    Native(
        "postgres",
        frozenset({"22008"}),
        "22000>22N11",
        "Neo.ClientError.Statement.SyntaxError",
        "date/time field value out of range",
    ),
    Native(
        "oracle",
        frozenset({"ORA-01839", "ORA-01843", "ORA-01847"}),
        "22000>22N11",
        "Neo.ClientError.Statement.SyntaxError",
    ),
)


@dataclass(frozen=True)
class Carried:
    """The code a failure carries, Neo4j's error code for it, and the message after the code's bar."""

    code: FailCode
    neo4j: str | None
    message: str

    @property
    def gql_status(self) -> str:
        """The failure's GQLSTATE, or DRIVINE_NOT_HELD, Drivine's own."""
        return self.code.gql_status

    @property
    def gql_causes(self) -> tuple[str, ...]:
        """The GQLSTATE of each cause beneath the failure, outermost first: the code's, so none for DRIVINE_NOT_HELD."""
        return self.code.gql_causes


_CONTEXT_AT_RUN = re.compile(r"(?<!\s)" + CONTEXT.pattern, re.ASCII)
"""`CONTEXT`, tried only where a run of white space starts, which finds the same context first: tried from each of a
run's characters, a long run before no context, as a value a failure names may hold, is read once for each of them."""


def before_context(text: str) -> str:
    """The error's text up to its context, which a code is never read in (`CONTEXT`)."""
    found = _CONTEXT_AT_RUN.search(text)
    return text[: found.start()] if found else text


def carried(text: str, context: bool = True) -> Carried | None:
    """
    The code `text`, a store's error, carries: the first match of `PATTERN` before the error's context whose code is
    one of `CODES`, as a word of five capitals before a bar that is none of them is no code. Neo4j's error code is the
    one the text gives after the code, else the code's own; DRIVINE_NOT_HELD has none, whatever a text gives. The
    message is the text after the bar, without the quote a cast's error closes the failure's text with. `context`
    False where `text` is the error's message alone, as SQLite's and Postgres's primary message are: then no part of it
    is context, nor Oracle's help link, and a value the message names that reads like one is kept.
    """
    head = before_context(text) if context else text
    for match in PATTERN.finditer(head):
        code = CODES.get(match.group(1))
        if code is None:
            continue
        neo4j = None if code.code == NOT_HELD else (match.group(2) or code.neo4j)
        return Carried(code, neo4j, _message(head, match, context))
    return None


_ORACLE_HELP = re.compile(r"(?<!\s)\s+(?:Help: )?https://docs\.oracle\.com/\S*$", re.ASCII)
"""The link to Oracle's help that Oracle 23ai writes after an error's lines, on a line of its own or on the same: tried
only where a run of white space starts, as `_CONTEXT_AT_RUN` is."""

_CLOSING = {'"': '"', "(": ")"}
"""The mark a carrier closes the failure's text with, by the one it opens it with: Postgres's cast quotes it."""


def _message(head: str, match: re.Match[str], context: bool) -> str:
    """
    The failure's message, the text after its code's bar, every line of it, as the value a message names may hold more
    than one: without the help link Oracle writes after it, nor the mark a carrier closes the text with where it opens
    it with one.
    """
    message = (_ORACLE_HELP.sub("", head[match.end() :]) if context else head[match.end() :]).rstrip()
    opened = head[match.start(1) - 1] if match.start(1) > 0 else ""
    closing = _CLOSING.get(opened)
    return message[:-1] if closing is not None and message.endswith(closing) else message


def native(store: SqlStore, error: str, text: str) -> Carried | None:
    """The code an error `store` raises itself, `error` (its SQLSTATE, ORA- number or SQLite result code), maps to."""
    for it in NATIVE:
        if it.store == store and error in it.errors and (it.message is None or it.message in text):
            code = CODES[it.code]
            return Carried(code, it.neo4j or code.neo4j, text)
    return None


@dataclass(frozen=True)
class Failure:
    """
    What a DrivineError says of the failure beneath it, alike on every store: Neo4j's GQLSTATE, its causes, Neo4j's
    error code, and, where a compiled statement's failure carried its code, the message after the code.
    """

    gql_status: str | None
    gql_causes: tuple[str, ...]
    neo4j_code: str | None
    message: str | None = None


def failure_of(error: BaseException) -> Failure | None:
    """
    The failure `error` and the errors that caused it (`__cause__`) say, nearest first: one a
    DrivineError holds already, a Neo4j driver error's own GQLSTATE, causes and code, the code a SQL store's own error
    maps to (`native`), or the code a SQL store's error carries in its text (`carried`). A store's own error is no
    carrier, so its text is not read for a code: Oracle's ORA-00001 quotes the row that broke the constraint, any text.
    None where none does: the store's own error, raised as it is. A graph engine's failure holds what its driver
    reports and no more: Neo4j's and Memgraph's the fields of the Neo4j driver they share, FalkorDB's none.
    """
    for it in _chain(error):
        held = getattr(it, "failure", None)
        if isinstance(held, Failure):
            return held
        found = _neo4j(it) or _native(it) or _carried_by(it)
        if found is not None:
            return found
    return None


def _chain(error: BaseException) -> list[BaseException]:
    """
    `error` and those that caused it, each once. Not the error it was raised while handling (`__context__`), which is
    no cause of it: a statement that fails while the caller handles an earlier failure would say that one's code and
    message. Drivine raises each error it makes of another `from` it (ruff's B904).
    """
    out: list[BaseException] = []
    at: BaseException | None = error
    while at is not None and all(at is not it for it in out):
        out.append(at)
        at = at.__cause__
    return out


def _neo4j(error: BaseException) -> Failure | None:
    """
    A Neo4j driver error's GQLSTATE, the GQLSTATE of each cause beneath it, and its Neo4j error code. A driver before
    5.26 gives no GQLSTATE, so there only the code is said.
    """
    try:
        from neo4j.exceptions import Neo4jError
    except ImportError:  # pragma: no cover: the driver is an extra, drivine[neo4j]; without it no error is its
        return None
    if not isinstance(error, Neo4jError):
        return None
    causes: list[str] = []
    cause = error.__cause__
    while isinstance(getattr(cause, "gql_status", None), str):
        causes.append(cause.gql_status)  # type: ignore[union-attr]
        cause = cause.__cause__  # type: ignore[union-attr]
    status = getattr(error, "gql_status", None)
    return Failure(status if isinstance(status, str) else None, tuple(causes), error.code)


def _carried_by(error: BaseException) -> Failure | None:
    """
    The code a SQL store's error carries in its message: on Postgres its primary message alone, without its context.
    Only the SQL stores' drivers' errors are read so: a graph engine's failure is its driver's, and Drivine makes up no
    code for it.
    """
    context = True
    if _of(error, "psycopg"):
        primary = getattr(getattr(error, "diag", None), "message_primary", None)
        text, context = (primary, False) if isinstance(primary, str) else (str(error), True)
    elif _of(error, "oracledb"):
        given = getattr(error.args[0], "message", None) if error.args else None
        text = given if isinstance(given, str) else str(error)
    elif _of(error, "apsw"):
        text, context = str(error), False
    else:
        return None
    found = carried(text, context)
    return None if found is None else Failure(found.gql_status, found.gql_causes, found.neo4j, found.message)


def _native(error: BaseException) -> Failure | None:
    """The code a store's own error maps to, by its SQLSTATE, ORA- number or SQLite extended result code."""
    store: SqlStore
    if _of(error, "psycopg"):
        store, code = "postgres", getattr(error, "sqlstate", None)
    elif _of(error, "oracledb"):
        store, code = "oracle", getattr(error.args[0], "full_code", None) if error.args else None
    elif _of(error, "apsw"):
        result = getattr(error, "extendedresult", None)
        store, code = "sqlite", _SQLITE_RESULTS.get(result) if isinstance(result, int) else None
    else:
        return None
    found = native(store, code, str(error)) if isinstance(code, str) else None
    return None if found is None else Failure(found.gql_status, found.gql_causes, found.neo4j)


_SQLITE_RESULTS = {2067: "SQLITE_CONSTRAINT_UNIQUE"}
"""SQLite's extended result codes a native entry names, by their number: apsw gives an error's as `extendedresult`."""


def _of(error: BaseException, library: str) -> bool:
    """Whether `error` is one of a driver's, by its module, so no driver need be installed to tell."""
    module = type(error).__module__
    return module == library or module.startswith(f"{library}.")
