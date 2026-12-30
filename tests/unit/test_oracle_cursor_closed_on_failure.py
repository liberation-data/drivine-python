"""
On Oracle a cursor whose statement fails to bind, prepare or run is closed before the failure is raised, as `query`
closes its own: kept open by the failure, as a transaction keeps the one it rolls back for, it would hold its
statement on the server (liberation-data/drivine-python#691).
"""

import asyncio
from typing import Any

import pytest

from drivine import cypher_statement
from drivine.connection.oracle.oracle_connection import OracleConnection
from drivine.cursor.cursor_specification import CursorSpecification
from drivine.drivine_error import DrivineError
from drivine.sync.connection.oracle.oracle_connection import OracleConnection as SyncOracleConnection

pytestmark = pytest.mark.usefixtures("no_labelled_indexes")


class Failure(Exception):
    pass


class Cursor:
    def __init__(self, session: "Session") -> None:
        self.session = session
        self.description: Any = None
        self.arraysize = 100
        self.closed = False

    def prepare(self, statement: str, tag: str | None = None, cache_statement: bool = True) -> None:
        if self.session.failing == "prepare":
            raise Failure("prepare")

    async def execute(self, statement: str, parameters: Any = None, **_: Any) -> None:
        if self.session.failing == "execute":
            raise Failure("execute")

    def close(self) -> None:
        self.closed = True


class SyncCursor(Cursor):
    def execute(self, statement: str, parameters: Any = None, **_: Any) -> None:  # type: ignore[override]
        if self.session.failing == "execute":
            raise Failure("execute")


class Session:
    """A session whose cursors fail at `failing`, and which keeps each cursor it opened."""

    def __init__(self, failing: str, sync: bool = False) -> None:
        self.failing = failing
        self.sync = sync
        self.cursors: list[Cursor] = []
        self.autocommit = True

    def cursor(self) -> Cursor:
        cursor = SyncCursor(self) if self.sync else Cursor(self)
        self.cursors.append(cursor)
        return cursor


SQL = "SELECT 1 FROM dual"


def statement(failing: str) -> Any:
    """A statement whose cursor reaches `failing`: only a statement compiled from Cypher is prepared apart."""
    return cypher_statement("MATCH (n:Claim) RETURN n.id") if failing == "prepare" else SQL


@pytest.mark.parametrize("failing", ["prepare", "execute"])
async def test_a_cursor_whose_statement_fails_is_closed(failing: str):
    session = Session(failing)
    connection = OracleConnection(session, None, "s", "cursor_unit", "db|me")
    with pytest.raises(Failure, match=failing):
        await connection.open_cursor(CursorSpecification[Any](statement(failing)))
    assert [it.closed for it in session.cursors] == [True]


@pytest.mark.parametrize("failing", ["prepare", "execute"])
def test_a_sync_cursor_whose_statement_fails_is_closed(failing: str):
    session = Session(failing, sync=True)
    connection = SyncOracleConnection(session, None, "s", "cursor_unit", "db|me")
    with pytest.raises(Failure, match=failing):
        connection.open_cursor(CursorSpecification[Any](statement(failing)))
    assert [it.closed for it in session.cursors] == [True]


async def test_a_cursor_whose_statement_opens_is_left_open_for_its_reads():
    session = Session("nothing")
    connection = OracleConnection(session, None, "s", "cursor_unit", "db|me")
    await connection.open_cursor(CursorSpecification[Any](SQL))
    assert [it.closed for it in session.cursors] == [False]


async def test_a_cursor_whose_parameters_fail_to_bind_is_closed():
    session = Session("nothing")

    async def createlob(kind: Any, value: str) -> Any:
        raise Failure("bind")

    session.createlob = createlob  # type: ignore[attr-defined]
    connection = OracleConnection(session, None, "s", "cursor_unit", "db|me")
    with pytest.raises(Failure, match="bind"):
        await connection.open_cursor(CursorSpecification[Any]("SELECT $text FROM dual").bind({"text": "x" * 40_000}))
    assert [it.closed for it in session.cursors] == [True]


class Failing(Session):
    """A session whose cursors' execute raises `error`."""

    def __init__(self, error: BaseException) -> None:
        super().__init__("nothing")
        self.error = error

    def cursor(self) -> Cursor:
        error = self.error

        class Raising(Cursor):
            async def execute(self, statement: str, parameters: Any = None, **_: Any) -> None:
                raise error

        cursor = Raising(self)
        self.cursors.append(cursor)
        return cursor


async def test_a_cursor_whose_statement_needs_the_graph_ensured_is_closed():
    session = Failing(Failure('ORA-00904: "CURSOR_UNIT_LIST_TEXT": invalid identifier'))
    connection = OracleConnection(session, None, "s", "cursor_unit", "db|me")
    with pytest.raises(DrivineError, match="needs ensuring"):
        await connection.open_cursor(CursorSpecification[Any](cypher_statement("MATCH (n:Claim) RETURN n.id")))
    assert [it.closed for it in session.cursors] == [True]


async def test_a_cursor_whose_execute_is_cancelled_is_closed():
    session = Failing(asyncio.CancelledError())
    connection = OracleConnection(session, None, "s", "cursor_unit", "db|me")
    with pytest.raises(asyncio.CancelledError):
        await connection.open_cursor(CursorSpecification[Any](SQL))
    assert [it.closed for it in session.cursors] == [True]
