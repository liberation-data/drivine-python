"""
Whether a Postgres graph's store keeps `<graph>_fail`, the function a refusal as a row reaches it calls, and the
statements compiled to call it on Postgres and Oracle where the store keeps it (drivine-cypher-spec#400): Drivine for
TypeScript's PostgresStoredFunctions.spec.ts, and drivine4j's tests of liberation-data/drivine4j#987.
"""

import itertools
from types import SimpleNamespace
from typing import Any

import pytest
from psycopg.types.multirange import Multirange
from psycopg.types.range import Range

from drivine import QuerySpecification, cypher_statement
from drivine.backend.postgres import postgres_stored_functions
from drivine.backend.postgres.postgres_stored_functions import PostgresStoredFunctions
from drivine.connection.oracle.oracle_connection import OracleConnection
from drivine.connection.postgres.postgres_connection import PostgresConnection
from drivine.cursor.cursor_specification import CursorSpecification
from drivine.cypher.shared_compiler import compile_cypher
from drivine.sync.connection.oracle.oracle_connection import OracleConnection as SyncOracleConnection
from drivine.sync.connection.postgres.postgres_connection import PostgresConnection as SyncPostgresConnection

KEYS_OF_LIST = "MATCH (n:T) RETURN keys(collect(n.vn)[0])"
"""drivine-cypher-spec#706's: `keys()` of a list, refused only as a row reaches it."""

MERGE_ARITHMETIC = "MATCH (n:DivP) WHERE n.i = 3 MERGE (n)-[r:DB {w: n.flag + 1}]->(n) RETURN r.w"
"""#400's own: a write whose guard over values only the row tells Postgres runs before the statement."""

_graphs = itertools.count(1)


def a_graph() -> str:
    """A graph of its own for each test: what a session found is remembered for the process."""
    return f"unit_fail_{next(_graphs)}"


@pytest.fixture
def now(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The clock the store's absence is remembered by, which a test moves on."""
    at = [1000.0]
    monkeypatch.setattr(postgres_stored_functions, "clock", lambda: at[0])
    return at


INFO = SimpleNamespace(host="pg", port=5432, dbname="db", user="me")


class Error(Exception):
    """What psycopg raises: its message, and its SQLSTATE."""

    def __init__(self, message: str, sqlstate: str) -> None:
        super().__init__(message)
        self.sqlstate = sqlstate


def test_asks_whether_the_session_may_execute_the_function_by_the_catalog() -> None:
    assert PostgresStoredFunctions.probe("g") == (
        "SELECT coalesce(has_function_privilege(to_regprocedure('g_fail(text)'), 'EXECUTE'), false) AS \"found\""
    )


def test_remembers_a_yes_for_the_server_the_database_the_user_and_the_graph(now: list[float]) -> None:
    g = a_graph()
    key = PostgresStoredFunctions.key(INFO, g)
    assert key == f"pg:5432/db|me|{g}"
    assert PostgresStoredFunctions.known(key) is None
    assert PostgresStoredFunctions.found(key, True) is True
    now[0] += 10 * PostgresStoredFunctions.ABSENT_FOR
    assert PostgresStoredFunctions.known(key) is True
    # Another user is asked of its own.
    assert (
        PostgresStoredFunctions.known(PostgresStoredFunctions.key(SimpleNamespace(**{**vars(INFO), "user": "x"}), g))
        is None
    )


def test_remembers_a_no_for_a_while_and_asks_again_after_it_or_once_the_graph_is_ensured(now: list[float]) -> None:
    g = a_graph()
    key = PostgresStoredFunctions.key(INFO, g)
    assert PostgresStoredFunctions.found(key, False) is False
    now[0] += PostgresStoredFunctions.ABSENT_FOR - 1
    assert PostgresStoredFunctions.known(key) is False
    now[0] += 1
    assert PostgresStoredFunctions.known(key) is None
    PostgresStoredFunctions.found(key, False)
    PostgresStoredFunctions.ensured(g)
    assert PostgresStoredFunctions.known(key) is None


def test_asks_again_of_a_function_found_once_a_statement_finds_it_dropped_or_revoked() -> None:
    g = a_graph()
    key = PostgresStoredFunctions.key(INFO, g)
    PostgresStoredFunctions.found(key, True)
    PostgresStoredFunctions.dropped(g)
    assert PostgresStoredFunctions.known(key) is None


def test_tells_postgress_errors_for_the_graphs_function_gone_or_revoked_from_any_other() -> None:
    def gone(message: str, sqlstate: str) -> bool:
        return PostgresStoredFunctions.gone(Error(message, sqlstate), "myGraph")

    assert gone("function mygraph_fail(text) does not exist", "42883")
    assert gone("permission denied for function mygraph_fail", "42501")
    # Another function, another graph's, or another error, is not.
    assert not gone("function mygraph_list_text(jsonb) does not exist", "42883")
    assert not gone("permission denied for function mygraph_fail_other", "42501")
    assert not gone("permission denied for table mygraph_node", "42501")
    assert not gone('invalid input syntax for type integer: "mygraph_fail("', "22P02")


@pytest.mark.parametrize("store", ["POSTGRES", "ORACLE"])
def test_a_statement_calls_the_function_only_where_asked_to_and_says_so(store: Any) -> None:
    asked = compile_cypher(KEYS_OF_LIST, {}, store, "g", fail_stored=True)
    assert "g_fail(" in asked.sql
    assert asked.calls_stored_fail
    # A write's guard over values only the row tells, which Postgres runs before the statement, calls it too.
    assert compile_cypher(MERGE_ARITHMETIC, {}, store, "g", fail_stored=True).calls_stored_fail
    # A statement with no such refusal calls none, asked to or not.
    assert not compile_cypher("MATCH (n:T) RETURN n.vn", {}, store, "g", fail_stored=True).calls_stored_fail
    left = compile_cypher(KEYS_OF_LIST, {}, store, "g")
    assert "g_fail(" not in left.sql
    assert not left.calls_stored_fail


class AsyncCursor:
    """A psycopg cursor whose probe finds what its session says, and which records every other statement."""

    def __init__(self, session: "PgSession") -> None:
        self.session = session
        self.description: Any = None
        self.row: Any = None
        # What read_compiled registers its JSON loaders with, which a statement here never reads.
        self.adapters = SimpleNamespace(register_loader=lambda *_: None)

    async def __aenter__(self) -> "AsyncCursor":
        return self

    async def __aexit__(self, *_: Any) -> None:
        pass

    async def execute(self, statement: str, parameters: Any = None) -> None:
        self.ran(statement, parameters)

    def ran(self, statement: str, parameters: Any = None) -> None:
        self.session.run.append(statement)
        self.session.bound.append(parameters)
        if "has_function_privilege" in statement:
            outcome = self.session.outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            self.row = {"found": outcome}
        elif self.session.failure is not None and "_fail(" in statement:
            raise self.session.failure

    async def fetchone(self) -> Any:
        return self.row

    async def fetchall(self) -> list[Any]:
        return []


class SyncCursor(AsyncCursor):
    def __enter__(self) -> "SyncCursor":
        return self

    def __exit__(self, *_: Any) -> None:
        pass

    def execute(self, statement: str, parameters: Any = None) -> None:  # type: ignore[override]
        self.ran(statement, parameters)

    def fetchone(self) -> Any:  # type: ignore[override]
        return self.row

    def fetchall(self) -> list[Any]:  # type: ignore[override]
        return []


class PgSession:
    """A psycopg connection whose probes find `outcomes` in turn: True, False, or an error."""

    def __init__(self, *outcomes: bool | Exception, sync: bool = False, user: str = "me") -> None:
        self.outcomes = list(outcomes)
        self.run: list[str] = []
        self.bound: list[Any] = []
        self.sync = sync
        self.failure: Exception | None = None
        self.info = SimpleNamespace(host="pg", port=5432, dbname="db", user=user)

    def cursor(self, **_: Any) -> AsyncCursor:
        return SyncCursor(self) if self.sync else AsyncCursor(self)

    def execute(self, statement: str, parameters: Any = None) -> Any:
        """What a cursor opened after a write's setup runs that setup by, outside a cursor."""
        AsyncCursor(self).ran(statement, parameters)
        if self.sync:
            return None

        async def done() -> None:
            return None

        return done()

    @property
    def probes(self) -> list[str]:
        return [it for it in self.run if "has_function_privilege" in it]

    def calls_fail(self, graph: str) -> bool:
        statements = [it for it in self.run if "has_function_privilege" not in it]
        return any(f"{graph}_fail(" in it for it in statements)


async def run_pg(session: PgSession, graph: str, cypher: str, list_text_stored: bool = False) -> None:
    spec = QuerySpecification[Any](cypher_statement(cypher))
    if session.sync:
        SyncPostgresConnection(session, None, "s", graph, list_text_stored).query(spec)
    else:
        await PostgresConnection(session, None, "s", graph, list_text_stored).query(spec)


@pytest.mark.parametrize("sync", [False, True])
async def test_postgres_calls_the_function_where_the_store_keeps_it_and_asks_once(sync: bool) -> None:
    g = a_graph()
    session = PgSession(True, sync=sync)
    await run_pg(session, g, KEYS_OF_LIST)
    await run_pg(session, g, KEYS_OF_LIST)
    assert session.calls_fail(g)
    assert len(session.probes) == 1


@pytest.mark.parametrize("sync", [False, True])
async def test_postgres_casts_where_the_store_has_no_function_and_doesnt_ask_of_a_statement_without_a_refusal(
    sync: bool, now: list[float]
) -> None:
    g = a_graph()
    session = PgSession(False, sync=sync)
    await run_pg(session, g, "MATCH (n:T) RETURN n.vn")
    assert session.probes == []
    await run_pg(session, g, KEYS_OF_LIST)
    await run_pg(session, g, MERGE_ARITHMETIC)
    assert not session.calls_fail(g)
    assert len(session.probes) == 1


@pytest.mark.parametrize("sync", [False, True])
@pytest.mark.parametrize("stored", [True, False])
async def test_postgres_hands_list_text_stored_to_both_compiles_the_one_that_casts_the_message_too(
    sync: bool, stored: bool, now: list[float]
) -> None:
    # Where the store has no <graph>_fail the statement is compiled again without it: that compile keeps the pool's
    # answer of <graph>_list_text too (liberation-data/drivine#953).
    g = a_graph()
    session = PgSession(False, sync=sync)
    await run_pg(session, g, "MATCH (n:T) RETURN keys(collect(n.vn)[0]), toString(n.l)", stored)
    statement = [it for it in session.run if "has_function_privilege" not in it][-1]
    assert f"{g}_fail(" not in statement
    assert (f"{g}_list_text(" in statement) is stored


@pytest.mark.parametrize("sync", [False, True])
async def test_postgres_doesnt_remember_a_probe_that_fails(sync: bool) -> None:
    g = a_graph()
    session = PgSession(Exception("current transaction is aborted"), True, sync=sync)
    await run_pg(session, g, KEYS_OF_LIST)
    assert not session.calls_fail(g)
    await run_pg(session, g, KEYS_OF_LIST)
    assert session.calls_fail(g)
    assert len(session.probes) == 2


@pytest.mark.parametrize(
    ("sync", "error"),
    [
        (sync, error)
        for sync in (False, True)
        for error in ("function {g}_fail(text) does not exist|42883", "permission denied for function {g}_fail|42501")
    ],
)
async def test_postgres_asks_again_once_a_statement_finds_the_function_dropped_or_revoked(
    sync: bool, error: str
) -> None:
    g = a_graph()
    message, sqlstate = error.format(g=g).split("|")
    session = PgSession(True, False, sync=sync)
    await run_pg(session, g, KEYS_OF_LIST)
    session.failure = Error(message, sqlstate)
    with pytest.raises(Error):
        await run_pg(session, g, KEYS_OF_LIST)
    session.failure = None
    session.run.clear()
    await run_pg(session, g, KEYS_OF_LIST)
    assert len(session.probes) == 1
    assert not session.calls_fail(g)


async def open_pg(session: PgSession, graph: str, cypher: str) -> None:
    spec = CursorSpecification[Any](cypher_statement(cypher))
    if session.sync:
        SyncPostgresConnection(session, None, "s", graph).open_cursor(spec)
    else:
        await PostgresConnection(session, None, "s", graph).open_cursor(spec)


@pytest.mark.parametrize("sync", [False, True])
@pytest.mark.parametrize("found", [True, False])
@pytest.mark.parametrize("cypher", [KEYS_OF_LIST, MERGE_ARITHMETIC], ids=["server-side", "after-setup"])
async def test_postgres_opens_a_cursor_on_a_statement_compiled_as_a_query_compiles_it(
    sync: bool, found: bool, cypher: str, now: list[float]
) -> None:
    # A read is a server-side cursor; a write's guard, which calls the function, is a setup run before its cursor.
    setup = compile_cypher(cypher, {}, "POSTGRES", "g", fail_stored=True).setup
    assert any("g_fail(" in it for it in setup) is (cypher == MERGE_ARITHMETIC)
    g = a_graph()
    session = PgSession(found, sync=sync)
    await open_pg(session, g, cypher)
    await open_pg(session, g, cypher)
    assert session.calls_fail(g) is found
    assert len(session.probes) == 1


@pytest.mark.parametrize("sync", [False, True])
async def test_postgres_asks_again_once_a_cursors_setup_finds_the_function_dropped(sync: bool) -> None:
    g = a_graph()
    session = PgSession(True, False, sync=sync)
    await open_pg(session, g, MERGE_ARITHMETIC)
    session.failure = Error(f"function {g}_fail(text) does not exist", "42883")
    with pytest.raises(Error):
        await open_pg(session, g, MERGE_ARITHMETIC)
    session.failure = None
    session.run.clear()
    await open_pg(session, g, MERGE_ARITHMETIC)
    assert len(session.probes) == 1
    assert not session.calls_fail(g)


@pytest.mark.parametrize("sync", [False, True])
async def test_postgres_binds_a_plain_sql_statements_parameters_as_given(sync: bool) -> None:
    # Only a Cypher statement, which may be compiled twice, has its iterators read into lists: psycopg adapts an
    # iterable of its own, as a Multirange, which a list of its items would bind as an array of ranges.
    multirange = Multirange([Range(1, 3)])
    session = PgSession(sync=sync)
    spec = QuerySpecification[Any]("SELECT $m").bind({"m": multirange})
    if sync:
        SyncPostgresConnection(session, None, "s", a_graph()).query(spec)
    else:
        await PostgresConnection(session, None, "s", a_graph()).query(spec)
    assert session.bound[-1]["m"] is multirange
    assert session.probes == []


class OracleSession:
    """Enough of a python-oracledb connection to compile a statement and record what runs."""

    def __init__(self) -> None:
        self.run: list[str] = []
        self.autocommit = True


@pytest.mark.parametrize("sync", [False, True])
@pytest.mark.parametrize("callable_", [True, False])
async def test_oracle_calls_the_function_only_where_the_session_may(
    sync: bool, callable_: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []
    connection_type: Any = SyncOracleConnection if sync else OracleConnection

    def answer(function: str) -> bool:
        asked.append(function)
        return callable_ or function != "fail"

    if sync:
        monkeypatch.setattr(connection_type, "_calls", lambda self, function: answer(function))
    else:

        async def calls(self: Any, function: str) -> bool:
            return answer(function)

        monkeypatch.setattr(connection_type, "_calls", calls)
    connection = connection_type(OracleSession(), None, "s", "g", "db|me")
    if sync:
        monkeypatch.setattr(connection, "_indexed", lambda: ())
        compiled = connection._compiled(QuerySpecification[Any](cypher_statement(KEYS_OF_LIST)).finalized_copy("SQL"))
    else:

        async def indexed() -> Any:
            return ()

        monkeypatch.setattr(connection, "_indexed", indexed)
        compiled = await connection._compiled(
            QuerySpecification[Any](cypher_statement(KEYS_OF_LIST)).finalized_copy("SQL")
        )
    assert ("g_fail(" in compiled.statement.text) is callable_
    assert asked == ["fail"]


@pytest.mark.parametrize("sync", [False, True])
@pytest.mark.parametrize("callable_", [True, False])
async def test_oracle_asks_of_the_function_once_more_where_a_compile_again_newly_calls_it(
    sync: bool, callable_: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # toString() of a list of open kind calls <graph>_list_text; compiled again without it, where the session may not
    # call it, the list's text is written inline, which refuses an item it can't write by <graph>_fail: called only
    # where the session may.
    asked: list[str] = []
    connection_type: Any = SyncOracleConnection if sync else OracleConnection

    def answer(function: str) -> bool:
        asked.append(function)
        return function == "fail" and callable_

    if sync:
        monkeypatch.setattr(connection_type, "_calls", lambda self, function: answer(function))
    else:

        async def calls(self: Any, function: str) -> bool:
            return answer(function)

        monkeypatch.setattr(connection_type, "_calls", calls)
    connection = connection_type(OracleSession(), None, "s", "g", "db|me")
    spec = QuerySpecification[Any](cypher_statement("MATCH (n) RETURN toString(n.l)")).finalized_copy("SQL")
    if sync:
        monkeypatch.setattr(connection, "_indexed", lambda: ())
        compiled = connection._compiled(spec)
    else:

        async def indexed() -> Any:
            return ()

        monkeypatch.setattr(connection, "_indexed", indexed)
        compiled = await connection._compiled(spec)
    assert "g_list_text(" not in compiled.statement.text
    assert ("g_fail(" in compiled.statement.text) is callable_
    assert asked == ["temporal_arithmetic", "fail"]
