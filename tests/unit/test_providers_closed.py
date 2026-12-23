"""
A registry closes its providers for good (#662): a provider closed makes no pool, driver or client after, and a
connection asked of it raises DrivineError. `DatabaseRegistry.close` ended them, as `end` does, and `end` leaves a
provider usable, so a query that raced the close, or ran after it, made a new pool that nothing ended, the registry
having forgotten the provider: a Postgres pool was seen left open with 9 sessions. `end` still lets the next connection
make another, as tests/integration/conftest.py's `end_oracle_sessions` needs.

Each provider's pool, driver or client is a stub here, slow to make, as in
tests/unit/test_providers_made_once_for_threads.py; SQLite's sessions are real, in a file of the test's own.
"""

import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import falkordb
import falkordb.asyncio
import oracledb
import psycopg_pool
import pytest

from drivine import DatabaseRegistry, DrivineError, PersistenceManagerFactory, QuerySpecification
from drivine.connection.database_type import DatabaseType
from drivine.connection.falkordb.falkordb_connection_provider import (
    FalkorDbConnectionProvider as AsyncFalkorDbConnectionProvider,
)
from drivine.connection.neo4j import neo4j_connection_provider as async_neo4j_module
from drivine.connection.neo4j.neo4j_connection_provider import Neo4jConnectionProvider as AsyncNeo4jConnectionProvider
from drivine.connection.oracle.oracle_connection_provider import (
    OracleConnectionProvider as AsyncOracleConnectionProvider,
)
from drivine.connection.postgres.postgres_connection_provider import (
    PostgresConnectionProvider as AsyncPostgresConnectionProvider,
)
from drivine.connection.sqlite.sqlite_connection_provider import (
    SqliteConnectionProvider as AsyncSqliteConnectionProvider,
)
from drivine.sync import DatabaseRegistry as SyncDatabaseRegistry
from drivine.sync import PersistenceManagerFactory as SyncPersistenceManagerFactory
from drivine.sync.connection.connection_provider import ConnectionProvider
from drivine.sync.connection.falkordb.falkordb_connection_provider import FalkorDbConnectionProvider
from drivine.sync.connection.neo4j import neo4j_connection_provider
from drivine.sync.connection.neo4j.neo4j_connection_provider import Neo4jConnectionProvider
from drivine.sync.connection.oracle.oracle_connection_provider import OracleConnectionProvider
from drivine.sync.connection.postgres.postgres_connection_provider import PostgresConnectionProvider
from drivine.sync.connection.sqlite.sqlite_connection_provider import SqliteConnectionProvider

THREADS = 8
CLOSED = "was closed, as its DatabaseRegistry closes it"


class Pool:
    """
    A pool, driver or client a stub made. One made `lazy`, as psycopg's is, is open only once opened, and closing it
    before then does nothing: opened after, it is open.
    """

    def __init__(self, lazy: bool) -> None:
        self.opened = not lazy
        self.closed = False
        self.on_open: Callable[[], None] | None = None

    @property
    def open_now(self) -> bool:
        return self.opened and not self.closed

    def _open(self) -> None:
        if self.on_open is not None:
            on_open, self.on_open = self.on_open, None
            on_open()
        if self.closed:
            raise RuntimeError("the pool is closed and cannot be reused")
        self.opened = True

    def _close(self) -> None:
        if self.opened:
            self.closed = True


class Asked(Exception):
    """Raised by a stub pool asked for a connection, naming it: which pool a connection would have come from."""

    def __init__(self, pool: Pool) -> None:
        super().__init__()
        self.pool = pool


class SyncPool(Pool):
    def open(self, *_: Any, **__: Any) -> None:
        self._open()

    def getconn(self, *_: Any, **__: Any) -> None:
        raise Asked(self)

    def close(self, *_: Any, **__: Any) -> None:
        self._close()


class AsyncPool(Pool):
    async def open(self, *_: Any, **__: Any) -> None:
        self._open()

    async def close(self, *_: Any, **__: Any) -> None:
        self._close()

    async def aclose(self) -> None:
        self._close()


class Made:
    """What a stub made, each slow to make, so that threads that ask at once all ask before the first is made."""

    def __init__(self, kind: type[Pool], lazy: bool = False) -> None:
        self.kind = kind
        self.lazy = lazy
        self.made: list[Pool] = []

    def make(self, *_: Any, **__: Any) -> Pool:
        time.sleep(0.05)
        it = self.kind(self.lazy)
        self.made.append(it)
        return it

    @property
    def left_open(self) -> list[Pool]:
        return [it for it in self.made if it.open_now]


Store = Callable[[pytest.MonkeyPatch], tuple[Any, Callable[[], Any], Made]]
"""A provider over stubs, how it gets its pool, driver or client, and what the stubs made."""


def oracle(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Callable[[], Any], Made]:
    made = Made(SyncPool)
    monkeypatch.setattr(oracledb, "create_pool", made.make)
    provider = OracleConnectionProvider("ora", "localhost:1521/FREEPDB1")
    return provider, lambda: provider._pool_of(), made


def postgres(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Callable[[], Any], Made]:
    made = Made(SyncPool, lazy=True)
    monkeypatch.setattr(psycopg_pool, "ConnectionPool", made.make)
    provider = PostgresConnectionProvider("pg", "localhost", 5432, "drivine")
    return provider, lambda: provider._opened_pool(), made


def neo4j(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Callable[[], Any], Made]:
    made = Made(SyncPool)

    class GraphDatabase:
        driver = staticmethod(made.make)

    monkeypatch.setattr(neo4j_connection_provider, "GraphDatabase", GraphDatabase)
    provider = Neo4jConnectionProvider("neo", DatabaseType.NEO4J, "bolt://localhost:7687", None)
    return provider, lambda: provider.driver, made


def falkor(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Callable[[], Any], Made]:
    made = Made(SyncPool)
    monkeypatch.setattr(falkordb, "FalkorDB", made.make)
    provider = FalkorDbConnectionProvider("falkor", "drivine", "localhost", 6379)
    return provider, lambda: provider.client, made


def async_oracle(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Callable[[], Any], Made]:
    made = Made(AsyncPool)
    monkeypatch.setattr(oracledb, "create_pool_async", made.make)
    provider = AsyncOracleConnectionProvider("ora", "localhost:1521/FREEPDB1")
    return provider, lambda: provider._pool_of(), made


def async_postgres(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Callable[[], Any], Made]:
    made = Made(AsyncPool, lazy=True)
    monkeypatch.setattr(psycopg_pool, "AsyncConnectionPool", made.make)
    provider = AsyncPostgresConnectionProvider("pg", "localhost", 5432, "drivine")
    return provider, lambda: provider._opened_pool(), made


def async_neo4j(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Callable[[], Any], Made]:
    made = Made(AsyncPool)

    class AsyncGraphDatabase:
        driver = staticmethod(made.make)

    monkeypatch.setattr(async_neo4j_module, "AsyncGraphDatabase", AsyncGraphDatabase)
    provider = AsyncNeo4jConnectionProvider("neo", DatabaseType.NEO4J, "bolt://localhost:7687", None)
    return provider, lambda: provider.driver, made


def async_falkor(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Callable[[], Any], Made]:
    made = Made(AsyncPool)
    monkeypatch.setattr(falkordb.asyncio, "FalkorDB", made.make)
    provider = AsyncFalkorDbConnectionProvider("falkor", "drivine", "localhost", 6379)
    return provider, lambda: provider.client, made


STORES = [oracle, postgres, neo4j, falkor]
ASYNC_STORES = [async_oracle, async_postgres, async_neo4j, async_falkor]
IDS = ["oracle", "postgres", "neo4j", "falkordb"]


@pytest.mark.parametrize("store", STORES, ids=IDS)
def test_a_closed_provider_closes_what_it_made_and_refuses_a_connection_making_nothing(
    store: Store, monkeypatch: pytest.MonkeyPatch
):
    provider, get, made = store(monkeypatch)
    get()
    provider.close()
    assert made.left_open == []
    with pytest.raises(DrivineError, match=CLOSED):
        get()
    with pytest.raises(DrivineError, match=CLOSED):
        provider.connect()
    assert len(made.made) == 1
    # Ending a closed provider leaves it closed.
    provider.end()
    with pytest.raises(DrivineError, match=CLOSED):
        provider.connect()
    assert len(made.made) == 1


@pytest.mark.parametrize("store", STORES, ids=IDS)
def test_a_provider_closed_before_it_connected_makes_nothing(store: Store, monkeypatch: pytest.MonkeyPatch):
    provider, get, made = store(monkeypatch)
    provider.close()
    with pytest.raises(DrivineError, match=CLOSED):
        get()
    assert made.made == []


@pytest.mark.parametrize("store", STORES, ids=IDS)
def test_closing_twice_closes_once_and_does_no_harm(store: Store, monkeypatch: pytest.MonkeyPatch):
    provider, get, made = store(monkeypatch)
    get()
    closes: list[Pool] = []
    close = made.made[0]._close
    made.made[0]._close = lambda: (closes.append(made.made[0]), close())[-1]  # type: ignore[method-assign]
    provider.close()
    provider.close()
    assert closes == [made.made[0]]
    assert made.left_open == []


@pytest.mark.parametrize("store", STORES, ids=IDS)
def test_an_ended_provider_makes_another_when_next_asked_and_close_ends_it(
    store: Store, monkeypatch: pytest.MonkeyPatch
):
    provider, get, made = store(monkeypatch)
    first = get()
    provider.end()
    second = get()
    assert second is not first
    assert made.left_open == [second]
    provider.close()
    assert made.left_open == []


@pytest.mark.parametrize("store", STORES, ids=IDS)
def test_a_connection_racing_close_gets_the_pool_close_ends_or_the_error_and_leaves_none_open(
    store: Store, monkeypatch: pytest.MonkeyPatch
):
    provider, get, made = store(monkeypatch)
    started = threading.Barrier(THREADS + 1)
    got: list[Any] = []

    def call() -> None:
        started.wait()
        try:
            got.append(get())
        except DrivineError as error:
            got.append(error)

    threads = [threading.Thread(target=call) for _ in range(THREADS)]
    for it in threads:
        it.start()
    started.wait()
    # The threads are making the pool, slowly: closed while they are.
    time.sleep(0.01)
    provider.close()
    for it in threads:
        it.join()
    assert len(got) == THREADS
    given = [it for it in got if not isinstance(it, DrivineError)]
    refused = [it for it in got if isinstance(it, DrivineError)]
    assert all(CLOSED in str(it) for it in refused)
    # One pool, or none, given out: the one close ended. FalkorDB's threads each make a client outside the lock, and
    # those not set are dropped, given out to no one.
    assert len({id(it) for it in given}) <= 1
    if provider.type is not DatabaseType.FALKORDB:
        assert len(made.made) <= 1
        assert made.left_open == []
    else:
        assert all(not it.open_now for it in given)
    with pytest.raises(DrivineError, match=CLOSED):
        get()


@pytest.mark.parametrize("ending", ["end", "close"])
def test_a_postgres_pool_let_go_of_as_a_connection_opens_it_is_closed_and_not_given_out(
    ending: str, monkeypatch: pytest.MonkeyPatch
):
    # psycopg's pool, closed before it was opened, opens when asked: one `end` or `close` let go of between a
    # connection's reading it and opening it was left open, with no provider to close it.
    provider, _, made = postgres(monkeypatch)
    pool = provider._pool_of()
    pool.on_open = getattr(provider, ending)
    if ending == "close":
        with pytest.raises(DrivineError, match=CLOSED):
            provider.connect()
        assert made.made == [pool]
    else:
        # Ended, the connection comes from a pool of the provider's, made after.
        with pytest.raises(Asked) as asked:
            provider.connect()
        assert asked.value.pool is made.made[-1]
        assert made.left_open == [made.made[-1]]
        provider.end()
    assert made.left_open == []


@pytest.mark.parametrize("ending", ["end", "close"])
def test_a_postgres_pool_that_was_open_and_let_go_of_as_a_connection_opens_it_again_is_not_its_error(
    ending: str, monkeypatch: pytest.MonkeyPatch
):
    # psycopg won't open a pool it opened and closed: a connection that read the open pool just before `end` or
    # `close` let go of it raised psycopg's PoolClosed, where after `end` the next pool serves it and after `close` it
    # is refused.
    provider, get, made = postgres(monkeypatch)
    pool = get()
    pool.on_open = getattr(provider, ending)
    if ending == "close":
        with pytest.raises(DrivineError, match=CLOSED):
            provider.connect()
        assert made.made == [pool]
    else:
        with pytest.raises(Asked) as asked:
            provider.connect()
        assert asked.value.pool is made.made[-1] is not pool
        provider.end()
    assert made.left_open == []


@pytest.mark.parametrize(
    ("store", "asking"), [(oracle, "acquire"), (postgres, "getconn"), (neo4j, "session")], ids=IDS[:3]
)
def test_a_connection_asked_of_a_pool_as_it_closes_raises_drivine_error(
    store: Store, asking: str, monkeypatch: pytest.MonkeyPatch
):
    # One that read the pool or driver just before the close was refused by it, closed, with the driver's own error.
    provider, get, _ = store(monkeypatch)
    pool = get()

    def refused(*_: Any, **__: Any) -> None:
        raise RuntimeError("the pool is not open")

    # Not closed, the driver's own error is the driver's.
    setattr(pool, asking, refused)
    with pytest.raises(RuntimeError):
        provider.connect()

    def closing(*_: Any, **__: Any) -> None:
        provider.close()
        refused()

    setattr(pool, asking, closing)
    with pytest.raises(DrivineError, match=CLOSED) as raised:
        provider.connect()
    assert isinstance(raised.value.__cause__, RuntimeError)


def test_a_neo4j_session_given_by_a_driver_as_it_closes_is_closed_and_not_given_out(monkeypatch: pytest.MonkeyPatch):
    # neo4j's driver marks itself closed only once its pool has closed: a session asked of it meanwhile is given, and
    # would open a connection into a pool that nothing closes again.
    provider, get, _ = neo4j(monkeypatch)
    driver = get()
    sessions: list[Any] = []

    class Session:
        closed = False

        def close(self) -> None:
            self.closed = True

    def session(*_: Any, **__: Any) -> Session:
        provider.close()
        sessions.append(Session())
        return sessions[-1]

    driver.session = session
    with pytest.raises(DrivineError, match=CLOSED):
        provider.connect()
    assert [it.closed for it in sessions] == [True]


@pytest.mark.parametrize("store", ASYNC_STORES, ids=IDS)
async def test_a_closed_async_provider_closes_what_it_made_and_refuses_a_connection_making_nothing(
    store: Store, monkeypatch: pytest.MonkeyPatch
):
    provider, get, made = store(monkeypatch)
    first = get()
    if provider.type is DatabaseType.POSTGRES:
        await first
    await provider.end()
    second = get()
    if provider.type is DatabaseType.POSTGRES:
        await second
    await provider.close()
    await provider.close()
    assert len(made.made) == 2
    assert made.left_open == []
    with pytest.raises(DrivineError, match=CLOSED):
        await provider.connect()
    assert len(made.made) == 2


def sqlite_path(tmp_path: Path) -> str:
    return str(tmp_path / "graph.db")


def test_a_closed_sqlite_provider_closes_its_sessions_and_opens_none(tmp_path: Path):
    provider = SqliteConnectionProvider("sqlite", sqlite_path(tmp_path))
    provider.connect().release()
    held = provider.connect()
    # Ended, it opens sessions again.
    provider.end()
    provider.connect().release()
    assert len(provider._idle) == 1
    provider.close()
    provider.close()
    assert provider._idle == []
    with pytest.raises(DrivineError, match=CLOSED):
        provider.connect()
    # A connection given out before is closed as it is given back, not kept.
    held.release()
    assert provider._idle == []


async def test_a_closed_async_sqlite_provider_closes_its_sessions_and_opens_none(tmp_path: Path):
    provider = AsyncSqliteConnectionProvider("sqlite", sqlite_path(tmp_path))
    await (await provider.connect()).release()
    held = await provider.connect()
    await provider.end()
    await (await provider.connect()).release()
    assert len(provider._idle) == 1
    await provider.close()
    await provider.close()
    assert provider._idle == []
    with pytest.raises(DrivineError, match=CLOSED):
        await provider.connect()
    await held.release()
    assert provider._idle == []


COUNT = QuerySpecification[Any]("SELECT 1 AS one")


def make_it(provider: Any) -> Any:
    """The provider's pool, driver or client, made: a Postgres pool not yet opened."""
    if provider.type is DatabaseType.NEO4J:
        return provider.driver
    if provider.type is DatabaseType.FALKORDB:
        return provider.client
    return provider._pool_of()


def test_a_query_after_its_registry_closed_raises_and_leaves_no_provider_holding_a_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    registry = SyncDatabaseRegistry()
    sqlite = SqliteConnectionProvider("sqlite", sqlite_path(tmp_path))
    registry.register(sqlite)
    stubs = [store(monkeypatch) for store in STORES]
    for provider, _, _ in stubs:
        registry.register(provider)
        make_it(provider)
    pm = SyncPersistenceManagerFactory(registry).get("sqlite")
    assert pm.query(COUNT) == [{"one": 1}]
    registry.close()
    assert registry.providers == []
    with pytest.raises(DrivineError, match=CLOSED):
        pm.query(COUNT)
    assert sqlite._idle == []
    for provider, _, made in stubs:
        with pytest.raises(DrivineError, match=CLOSED):
            provider.connect()
        assert len(made.made) == 1
        assert made.left_open == []


async def test_a_query_after_its_async_registry_closed_raises_and_leaves_no_provider_holding_a_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    sqlite = AsyncSqliteConnectionProvider("sqlite", sqlite_path(tmp_path))
    async with DatabaseRegistry() as registry:
        registry.register(sqlite)
        stubs = [store(monkeypatch) for store in ASYNC_STORES]
        for provider, _, _ in stubs:
            registry.register(provider)
            make_it(provider)
        pm = PersistenceManagerFactory(registry).get("sqlite")
        assert await pm.query(COUNT) == [{"one": 1}]
    with pytest.raises(DrivineError, match=CLOSED):
        await pm.query(COUNT)
    assert sqlite._idle == []
    for provider, _, made in stubs:
        with pytest.raises(DrivineError, match=CLOSED):
            await provider.connect()
        assert len(made.made) == 1
        assert made.left_open == []


class Reusable(ConnectionProvider):
    """A provider of the application's own, with nothing to make again: `close` is its `end`."""

    def __init__(self) -> None:
        self.name = "own"
        self.type = DatabaseType.NEO4J
        self.ended = 0

    def connect(self):  # type: ignore[override]
        raise NotImplementedError

    def end(self) -> None:
        self.ended += 1


def test_a_provider_without_a_close_of_its_own_is_ended_by_its_registry():
    provider = Reusable()
    with SyncDatabaseRegistry() as registry:
        registry.register(provider)
    assert provider.ended == 1
