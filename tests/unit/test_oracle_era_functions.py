"""
On Oracle a text or a timestamp whose year may be BC is renumbered by the functions the store keeps beside the graph's
tables, `<graph>_era` and `<graph>_era_date` (see `OracleGraph.era`), each operand written once: the test and the
regular expression they stand for wrote it three or four times, and Oracle took up to a minute to plan a statement of
temporal arithmetic in a subquery (liberation-data/drivine#572). A store without them has each statement compiled as
before. drivine4j's OracleEraFunctionTest of liberation-data/drivine4j#584, and its OracleNamesTest and probe's cases.
The SQL itself is the shared compiler's: these test the texts the store keeps and what a session may call.
"""

import itertools
import logging
from typing import Any

import oracledb
import pytest

from drivine import QuerySpecification, cypher_statement
from drivine.backend.oracle import oracle_stored_functions
from drivine.backend.oracle.oracle_graph import OracleGraph
from drivine.backend.oracle.oracle_stored_functions import (
    OracleStoredFunctions,
)
from drivine.connection.oracle.oracle_connection import OracleConnection
from drivine.connection.oracle.oracle_spec_compiler import OracleSpecCompiler
from drivine.cursor.cursor_specification import CursorSpecification
from drivine.cypher.cypher_specification import cypher_compiled
from drivine.drivine_error import DrivineError
from drivine.sync.connection.oracle.oracle_connection import OracleConnection as SyncOracleConnection
from tests.unit.test_oracle_stored_functions import ora

pytestmark = pytest.mark.usefixtures("no_labelled_indexes")

CHECKS = (
    ("nulls_equal", "_nulls_equal(JSON('[1]'), JSON('[1]'))"),
    ("era", "_era('0000-01-01')"),
    ("temporal_arithmetic", "_temporal_arith('+', JSON("),
    ("casing", "_lower(TO_CLOB('A'))"),
)
"""What each check calls, by the function it asks of."""


class Cursor:
    def __init__(self, session: "Session") -> None:
        self.session = session
        self.description: Any = None

    def prepare(self, statement: str, tag: str | None = None, cache_statement: bool = True) -> None:
        pass

    async def execute(self, statement: str, parameters: Any = None, **_: Any) -> None:
        self.session.run.append(statement)
        for function, check in CHECKS:
            if statement.startswith("SELECT ") and check in statement:
                outcome = self.session.outcomes[function].pop(0)
                if outcome != "found":
                    raise ora(outcome)
                self.description = [("R",)]

    async def fetchall(self) -> list[Any]:
        return [(1,)] if self.description else []

    def getimplicitresults(self) -> list[Any]:
        return []

    def close(self) -> None:
        pass


class Session:
    """
    A session whose checks of each function, `nulls_equal`, `era`, `temporal_arithmetic` and `casing`, give their
    outcomes in turn, and whose every other statement gives no rows.
    """

    def __init__(
        self,
        nulls_equal: tuple[int | str, ...] = (),
        era: tuple[int | str, ...] = (),
        temporal_arithmetic: tuple[int | str, ...] = (),
        casing: tuple[int | str, ...] = (),
    ) -> None:
        self.outcomes = {
            "nulls_equal": list(nulls_equal),
            "era": list(era),
            "temporal_arithmetic": list(temporal_arithmetic),
            "casing": list(casing),
        }
        self.run: list[str] = []
        self.autocommit = True

    def cursor(self) -> Cursor:
        return Cursor(self)

    @property
    def checks(self) -> list[str]:
        return [it for it in self.run if it.startswith("SELECT ") and it.endswith("FROM DUAL")]

    @property
    def statements(self) -> list[str]:
        return [it for it in self.run if it not in self.checks]


_graphs = itertools.count()


def a_graph() -> str:
    """A graph of its own for each test: what a session found is remembered for the process."""
    return f"era_{next(_graphs)}_{id(object())}"


@pytest.fixture
def now(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    at = [1_000.0]
    monkeypatch.setattr(oracle_stored_functions, "clock", lambda: at[0])
    return at


def connection(session: Session, graph: str) -> OracleConnection:
    return OracleConnection(session, None, "s", graph, "db|me")


async def test_both_era_functions_are_asked_of_in_one_query_and_a_yes_is_remembered(now):
    g = a_graph()
    found = Session(era=("found",))
    assert await connection(found, g)._calls_era()
    assert await connection(found, g)._calls_era()
    # The shared module's probe, which calls each of them.
    assert found.checks == [
        f"SELECT {g}_era('0000-01-01'), {g}_era_date('-0001-01-01'), {g}_temporal_key('date', '2024-01-01') FROM DUAL"
    ]


async def test_the_era_functions_are_asked_of_apart_from_nulls_equal_and_warned_of_once(
    now, caplog: pytest.LogCaptureFixture
):
    # A store ensured by a version before drivine4j#584 has nulls_equal and not these.
    g = a_graph()
    asked = Session(nulls_equal=("found",), era=(904, 904))
    with caplog.at_level(logging.WARNING, logger="drivine.oracle"):
        assert await connection(asked, g)._calls_nulls_equal()
        assert not await connection(asked, g)._calls_era()
        assert not await connection(asked, g)._calls_era()
        now[0] += OracleStoredFunctions.ABSENT_FOR
        assert not await connection(asked, g)._calls_era()
        assert await connection(asked, g)._calls_nulls_equal()
    assert len(asked.checks) == 3
    warned = [it.getMessage() for it in caplog.records]
    names = f"{g}_era, {g}_era_date and {g}_temporal_key"
    assert len([it for it in warned if f"has no function {names}" in it]) == 1, warned
    assert not [it for it in warned if f"{g}_nulls_equal" in it], warned
    assert "it gives the same rows" in next(it for it in warned if names in it)


@pytest.mark.parametrize("code", [904, 942, 1031, 6575])
async def test_the_errors_of_an_era_function_there_is_none_of_mean_they_are_missing(now, code: int):
    assert not await connection(Session(era=(code,)), a_graph())._calls_era()


async def test_another_failure_of_the_era_check_is_the_statements_to_report(now):
    g = a_graph()
    with pytest.raises(oracledb.DatabaseError):
        await connection(Session(era=(20001,)), g)._calls_era()
    assert await connection(Session(era=("found",)), g)._calls_era()


WRITE = (
    "MATCH (n:CyWrite) WITH n, [null] AS a, [1] AS b CREATE (m:CyWrite {day: n.day + duration('P1D')}) "
    "RETURN [coalesce(a = b, 'null'), toString(m.day)]"
)
"""
A statement that writes, calling both nulls_equal and the era functions: of a stored date, as a literal date's
arithmetic is worked out as the statement compiles, and calls neither.
"""


@pytest.mark.parametrize(
    ("nulls_equal", "era"),
    [("found", "found"), ("found", 904), (904, "found"), (904, 904)],
    ids=["both", "nulls-equal-alone", "era-alone", "neither"],
)
async def test_a_statement_is_compiled_again_to_call_only_the_functions_the_session_may_call(
    now, nulls_equal: int | str, era: int | str
):
    g = a_graph()
    # It calls <graph>_list_text too, which the session may call here.
    session = Session(nulls_equal=(nulls_equal,), era=(era,), temporal_arithmetic=("found",))
    await connection(session, g).query(QuerySpecification[Any](cypher_statement(WRITE)))
    (written,) = session.statements
    assert (f"{g}_nulls_equal(" in written) == (nulls_equal == "found"), written
    assert ("_era" in written) == (era == "found"), written
    # The write may refuse a row, so the store's function of failure is asked of too.
    assert len(session.checks) == 4
    assert f"{g}_fail(NULL)" in session.checks[-1]
    # As compiled with what the session may call, its parameters bound as OracleConnection binds them.
    sql, _ = cypher_compiled(
        QuerySpecification[Any](cypher_statement(WRITE)).finalized_copy("SQL"),
        "ORACLE",
        g,
        nulls_equal_stored=nulls_equal == "found",
        era_stored=era == "found",
        # This session's probe of <graph>_fail runs without an error: the store has it.
        fail_stored=True,
    )
    assert written == OracleSpecCompiler(sql).compile().statement


async def test_a_statement_with_no_year_to_renumber_asks_nothing_of_the_era_functions(now):
    session = Session()
    await connection(session, a_graph()).query(QuerySpecification[Any](cypher_statement("RETURN date('2024-03-15')")))
    assert session.checks == []


async def test_the_graph_ensured_has_every_session_ask_again_of_the_era_functions(now):
    g = a_graph()
    asked = Session(era=(904, "found"))
    assert not await connection(asked, g)._calls_era()
    OracleGraph(g).ensured()
    assert await connection(asked, g)._calls_era()


@pytest.mark.parametrize("arithmetic", ["found", 904])
async def test_a_statement_that_writes_a_lists_text_calls_the_graphs_function_only_where_the_session_may(
    now, arithmetic: int | str
):
    # toString() of a list of open kind calls <graph>_list_text, which the compiler's temporalArithmeticStored gates, as
    # it does <graph>_temporal_arith: a store ensured before drivine-cypher-spec#346, or by a user who may not make a
    # function, has it compiled again to call neither, as drivine4j's CypherCompile.oracle does.
    g = a_graph()
    session = Session(temporal_arithmetic=(arithmetic,))
    await connection(session, g).query(QuerySpecification[Any](cypher_statement("MATCH (n) RETURN toString(n.l)")))
    (written,) = session.statements
    assert (f"{g}_list_text(" in written) == (arithmetic == "found"), written
    # Compiled again without it, the statement writes the list's text inline, which refuses an item it can't write
    # there yet (a text past 4,000 bytes, a map, a list nested deeper) by the graph's <graph>_fail: the session is then
    # asked of that too (drivine-cypher-spec#400).
    fail = [] if arithmetic == "found" else [OracleStoredFunctions.checked(g, "fail")]
    assert session.checks == [OracleStoredFunctions.temporal_arithmetic_check(g), *fail]
    assert f"{g}_list_text(JSON('[1]'))" in session.checks[0]


class Dropped(Session):
    """A session whose temporal arithmetic probe finds the functions, and whose statements fail as `<graph>_list_text`
    dropped after it does: the store's own ORA-00904, naming the function in capitals as Oracle writes it."""

    def __init__(self, graph: str) -> None:
        super().__init__(temporal_arithmetic=("found",))
        self.graph = graph

    def cursor(self) -> Cursor:
        session = self

        class Failing(Cursor):
            async def execute(self, statement: str, parameters: Any = None, **_: Any) -> None:
                await super().execute(statement, parameters)
                if statement not in session.checks:
                    message = f'ORA-00904: "{session.graph.upper()}_LIST_TEXT": invalid identifier'
                    error = oracledb.DatabaseError(type("Detail", (), {"code": 904, "message": message})())
                    error.args = (message,)
                    raise error

        return Failing(self)


async def test_a_compiled_statement_that_finds_the_lists_text_function_missing_says_to_ensure_the_graph(now):
    # The probe found it, and it was dropped after: a query and a cursor fail saying what to do, the store's error kept
    # as the cause. A statement that is not Cypher, which Drivine didn't compile, fails with the store's own error.
    g = a_graph()
    read = "MATCH (n) RETURN toString(n.l)"
    missing = (
        f"needs ensuring by a user with DDL rights: its function {g}_list_text, which toString\\(\\) of a list calls"
    )
    with pytest.raises(DrivineError, match=missing) as failed:
        await connection(Dropped(g), g).query(QuerySpecification[Any](cypher_statement(read)))
    assert isinstance(failed.value.__cause__, oracledb.DatabaseError)
    with pytest.raises(DrivineError, match="store-layout/23"):
        await connection(Dropped(g), g).open_cursor(CursorSpecification[Any](cypher_statement(read)))
    with pytest.raises(oracledb.DatabaseError):
        await connection(Dropped(g), g).query(QuerySpecification[Any](f"SELECT {g}_list_text(v) FROM t"))


class SyncDropped(Dropped):
    """`Dropped`, through the sync API's cursor."""

    def cursor(self) -> Cursor:
        session = self

        class SyncFailing(Cursor):
            def execute(self, statement: str, parameters: Any = None, **_: Any) -> None:  # type: ignore[override]
                session.run.append(statement)
                if statement in session.checks:
                    session.outcomes["temporal_arithmetic"].pop(0)
                    self.description = [("R",)]
                    return
                message = f'ORA-00904: "{session.graph.upper()}_LIST_TEXT": invalid identifier'
                error = oracledb.DatabaseError(type("Detail", (), {"code": 904, "message": message})())
                error.args = (message,)
                raise error

            def fetchall(self) -> list[Any]:  # type: ignore[override]
                return [(1,)] if self.description else []

        return SyncFailing(self)


def test_the_sync_api_says_to_ensure_the_graph_where_a_compiled_statement_finds_the_lists_text_function_missing(now):
    g = a_graph()
    read = "MATCH (n) RETURN toString(n.l)"
    with pytest.raises(DrivineError, match="store-layout/23") as failed:
        SyncOracleConnection(SyncDropped(g), None, "s", g, "db|me").query(
            QuerySpecification[Any](cypher_statement(read))
        )
    assert isinstance(failed.value.__cause__, oracledb.DatabaseError)
    with pytest.raises(DrivineError, match="store-layout/23"):
        SyncOracleConnection(SyncDropped(g), None, "s", g, "db|me").open_cursor(
            CursorSpecification[Any](cypher_statement(read))
        )
    with pytest.raises(oracledb.DatabaseError):
        SyncOracleConnection(SyncDropped(g), None, "s", g, "db|me").query(
            QuerySpecification[Any](f"SELECT {g}_list_text(v) FROM t")
        )
