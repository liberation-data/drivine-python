"""
Each connection of a Postgres pool Drivine makes opens with the module's session, JIT off, before the user's own startup
options (drivine-cypher-spec#697, #647); where the server, or PgBouncer before it, refuses them (08P01, "unsupported
startup parameter"), the pool logs it once and opens each connection without them from then on. Ported from drivine4j's
PostgresStartupDataSourceTest and Drivine for TypeScript's PostgresConnectionProvider.spec.ts.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

import psycopg
import pytest

from drivine.backend.store_statements import store_statements
from drivine.connection.postgres.postgres_connection_provider import PostgresConnectionProvider
from drivine.connection.postgres.postgres_startup import PostgresStartup, own_options, refuses_options
from drivine.sync.connection.postgres.postgres_connection_provider import (
    PostgresConnectionProvider as SyncPostgresConnectionProvider,
)

SESSION = "-c jit_above_cost=-1"


class Refusal(psycopg.OperationalError):
    """A failure to connect as psycopg raises PgBouncer's refusal: no SQLSTATE, its message the server's."""


def refusal() -> BaseException:
    return Refusal("connection failed: FATAL:  unsupported startup parameter in options: jit_above_cost")


def refused_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [it.getMessage() for it in caplog.records if "refuses startup options" in it.getMessage()]


@pytest.fixture(autouse=True)
def no_pgoptions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PGOPTIONS", raising=False)


def test_the_modules_session_is_jit_off():
    session = store_statements("postgres", "drivine").postgres_session
    assert session is not None
    assert (session.options, session.statements) == (SESSION, ["SET jit_above_cost = -1"])


def test_the_modules_options_go_before_the_users_own_which_win():
    assert PostgresStartup("pg", "drivine", None).options == SESSION
    assert (
        PostgresStartup("pg", "drivine", "-c jit_above_cost=500 -c statement_timeout=0").options
        == f"{SESSION} -c jit_above_cost=500 -c statement_timeout=0"
    )


def test_the_users_own_options_are_those_given_else_pgoptions(monkeypatch: pytest.MonkeyPatch):
    assert own_options(None) is None
    assert own_options("  ") is None
    monkeypatch.setenv("PGOPTIONS", "-c search_path=other")
    # libpq reads PGOPTIONS only where a connection names no options, which Drivine's would hide: it is taken as the
    # user's own, as libpq would, and options given win over it.
    assert own_options(None) == "-c search_path=other"
    assert own_options("") == "-c search_path=other"
    assert own_options("-c statement_timeout=5") == "-c statement_timeout=5"


def test_a_provider_takes_the_users_options_or_pgoptions(monkeypatch: pytest.MonkeyPatch):
    assert PostgresConnectionProvider("pg", "localhost", 5432, "d", options="-c work_mem=64MB").options == (
        "-c work_mem=64MB"
    )
    monkeypatch.setenv("PGOPTIONS", "-c search_path=other")
    assert PostgresConnectionProvider("pg", "localhost", 5432, "d").options == "-c search_path=other"


def test_only_a_protocol_violation_that_names_options_is_taken_for_a_refusal_of_them():
    assert refuses_options(refusal())
    assert refuses_options(Refusal("connection failed: FATAL:  unsupported startup parameter: options"))
    coded = psycopg.OperationalError("unsupported startup parameter in options: jit_above_cost")
    coded.sqlstate = "08P01"  # pyright: ignore[reportAttributeAccessIssue]
    assert refuses_options(coded)
    wrapped = RuntimeError("wrapped")
    wrapped.__cause__ = refusal()
    assert refuses_options(wrapped)
    other = psycopg.OperationalError("invalid message length")
    other.sqlstate = "08P01"  # pyright: ignore[reportAttributeAccessIssue]
    assert not refuses_options(other)
    assert not refuses_options(psycopg.OperationalError("connection refused: is the server running on port 5432?"))
    assert not refuses_options(psycopg.OperationalError('password authentication failed for user "options"'))
    assert not refuses_options(None)


class Opener:
    """psycopg's `connect` as the pool calls it: fails as `failures` say, in turn, and records each call's options."""

    def __init__(self, *failures: BaseException | None) -> None:
        self.failures = list(failures)
        self.options: list[str | None] = []

    def __call__(self, conninfo: str, **kwargs: Any) -> str:
        self.options.append(kwargs.get("options"))
        failure = self.failures.pop(0) if self.failures else None
        if failure is not None:
            raise failure
        return "connection"


def opening(monkeypatch: pytest.MonkeyPatch, opener: Opener, own: str | None = None) -> Callable[[], Any]:
    """
    How the sync provider's pool opens a connection, psycopg's `connect` replaced by `opener`: through the connection
    class the pool is given, StartupConnection.
    """
    provider = SyncPostgresConnectionProvider("pg", "localhost", 5432, "d", graph="pg_startup", options=own)
    connect: Callable[..., Any] = lambda cls, conninfo="", **kwargs: opener(conninfo, **kwargs)  # noqa: E731
    monkeypatch.setattr(psycopg.Connection, "connect", classmethod(connect))
    startup_connection = provider._pool_of().connection_class  # pyright: ignore[reportPrivateUsage]
    return lambda: startup_connection.connect("", autocommit=True)


def test_each_connection_is_opened_with_drivines_options_where_they_are_taken(monkeypatch: pytest.MonkeyPatch):
    opener = Opener()
    open_one = opening(monkeypatch, opener, "-c statement_timeout=0")
    open_one()
    open_one()
    assert opener.options == [f"{SESSION} -c statement_timeout=0"] * 2


def test_refused_each_connection_is_opened_without_them_and_the_refusal_is_logged_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    opener = Opener(refusal())
    open_one = opening(monkeypatch, opener, "-c statement_timeout=0")
    with caplog.at_level(logging.WARNING, logger="drivine.connection"):
        for _ in range(3):
            assert open_one() == "connection"
    # The user's own options are still sent, alone; no SET in place of Drivine's.
    assert opener.options == [f"{SESSION} -c statement_timeout=0", *["-c statement_timeout=0"] * 3]
    (message,) = refused_messages(caplog)
    assert "ALTER ROLE <user> SET jit_above_cost = -1" in message
    assert "Postgres pool 'pg'" in message


def test_refused_with_no_options_of_the_users_own_a_connection_is_opened_with_none(monkeypatch: pytest.MonkeyPatch):
    opener = Opener(refusal())
    opening(monkeypatch, opener)()
    assert opener.options == [SESSION, None]


def test_another_failure_to_connect_is_raised_and_the_next_connection_tries_the_options_again(
    monkeypatch: pytest.MonkeyPatch,
):
    down = psycopg.OperationalError("connection refused")
    opener = Opener(down)
    open_one = opening(monkeypatch, opener)
    with pytest.raises(psycopg.OperationalError) as failed:
        open_one()
    assert failed.value is down
    open_one()
    assert opener.options == [SESSION, SESSION]


def test_a_refusal_of_the_users_own_options_is_raised_from_the_connection_without_drivines(
    monkeypatch: pytest.MonkeyPatch,
):
    opener = Opener(refusal(), refusal())
    with pytest.raises(Refusal):
        opening(monkeypatch, opener, "-c nonsense=1")()
    assert opener.options == [f"{SESSION} -c nonsense=1", "-c nonsense=1"]


async def test_the_async_pools_connections_open_with_the_options_and_fall_back(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    provider = PostgresConnectionProvider("pg", "localhost", 5432, "d", graph="pg_startup", options="-c work_mem=8MB")
    opener = Opener(refusal(), refusal(), refusal())

    async def connect(cls: Any, conninfo: str = "", **kwargs: Any) -> Any:
        # Gives way, as connecting to a server does, so the three below overlap.
        await asyncio.sleep(0)
        return opener(conninfo, **kwargs)

    monkeypatch.setattr(psycopg.AsyncConnection, "connect", classmethod(connect))
    startup_connection = provider._pool_of().connection_class  # pyright: ignore[reportPrivateUsage]
    with caplog.at_level(logging.WARNING, logger="drivine.connection"):
        # Three refused together: each is opened, and the refusal is logged once.
        opened = await asyncio.gather(*(startup_connection.connect("", autocommit=True) for _ in range(3)))
        assert opened == ["connection"] * 3
        await startup_connection.connect("", autocommit=True)
    assert opener.options == [f"{SESSION} -c work_mem=8MB"] * 3 + ["-c work_mem=8MB"] * 4
    assert len(refused_messages(caplog)) == 1


def test_a_module_with_no_session_opens_each_connection_with_the_users_own_options_alone(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr("drivine.connection.postgres.postgres_startup.session_options", lambda graph: None)
    startup = PostgresStartup("pg", "drivine", "-c statement_timeout=0")
    assert startup.options == "-c statement_timeout=0"
    assert startup.with_options({"autocommit": True}) is None
    assert startup.without({"autocommit": True}) == {"autocommit": True, "options": "-c statement_timeout=0"}
    assert PostgresStartup("pg", "drivine", None).without({"autocommit": True}) == {"autocommit": True}
