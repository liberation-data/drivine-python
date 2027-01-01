"""
The cursor that reads a new connection's session id, which names the connection, is closed however its query ends
(liberation-data/drivine-python#695), as a statement's own cursor is.
"""

from typing import Any

import pytest

from drivine.connection.oracle.oracle_connection_provider import OracleConnectionProvider
from drivine.sync.connection.oracle.oracle_connection_provider import (
    OracleConnectionProvider as SyncOracleConnectionProvider,
)


class Failure(Exception):
    pass


class Cursor:
    def __init__(self, failing: bool) -> None:
        self.failing = failing
        self.closed = False

    async def execute(self, statement: str) -> None:
        if self.failing:
            raise Failure("execute")

    async def fetchone(self) -> Any:
        return ("42",)

    def close(self) -> None:
        self.closed = True


class SyncCursor(Cursor):
    def execute(self, statement: str) -> None:  # type: ignore[override]
        if self.failing:
            raise Failure("execute")

    def fetchone(self) -> Any:  # type: ignore[override]
        return ("42",)


class Session:
    def __init__(self, failing: bool, sync: bool = False) -> None:
        self.opened = (SyncCursor if sync else Cursor)(failing)

    def cursor(self) -> Cursor:
        return self.opened


async def test_the_cursor_that_reads_the_session_id_is_closed_when_its_query_fails():
    provider = OracleConnectionProvider("ora", "localhost:1521/FREEPDB1")
    session = Session(failing=True)
    with pytest.raises(Failure):
        await provider._connection(None, session)  # pyright: ignore[reportPrivateUsage]
    assert session.opened.closed


def test_the_sync_cursor_that_reads_the_session_id_is_closed_when_its_query_fails():
    provider = SyncOracleConnectionProvider("ora", "localhost:1521/FREEPDB1")
    session = Session(failing=True, sync=True)
    with pytest.raises(Failure):
        provider._connection(None, session)  # pyright: ignore[reportPrivateUsage]
    assert session.opened.closed


async def test_the_cursor_that_reads_the_session_id_is_closed_and_names_the_connection():
    provider = OracleConnectionProvider("ora", "localhost:1521/FREEPDB1")
    session = Session(failing=False)
    connection = await provider._connection(None, session)  # pyright: ignore[reportPrivateUsage]
    assert session.opened.closed
    assert connection.session_id == "oracle.42"
