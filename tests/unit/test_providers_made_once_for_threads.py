"""
Threads of the sync API that connect at once to a provider not yet connected share one pool, or one driver, where each
made one of its own and all but the last were left open: an Oracle pool so left raised DPY-4011 from its background
thread at exit, once the database had gone (#662). tests/sync/test_graph_tables_threads.py, whose six threads left five
Oracle pools open, runs it on the stores.
"""

import threading
import time
from collections.abc import Callable
from typing import Any

import falkordb
import oracledb
import psycopg_pool
import pytest

from drivine.connection.database_type import DatabaseType
from drivine.sync.connection.connection_provider import ConnectionProvider
from drivine.sync.connection.falkordb.falkordb_connection_provider import FalkorDbConnectionProvider
from drivine.sync.connection.neo4j import neo4j_connection_provider
from drivine.sync.connection.neo4j.neo4j_connection_provider import Neo4jConnectionProvider
from drivine.sync.connection.oracle.oracle_connection_provider import OracleConnectionProvider
from drivine.sync.connection.postgres.postgres_connection_provider import PostgresConnectionProvider

THREADS = 8


class Made:
    """What a stub made, each slow to make, so that threads that ask at once all ask before the first is made."""

    def __init__(self) -> None:
        self.made: list[object] = []
        self.closed: list[object] = []

    def make(self, *_: Any, **__: Any) -> object:
        time.sleep(0.05)
        made = self

        class It:
            busy = 0

            def close(self, *_: Any, **__: Any) -> None:
                made.closed.append(self)

        it = It()
        self.made.append(it)
        return it


def at_once(get: Callable[[], object]) -> list[object]:
    """What `get` gives each of THREADS threads that call it at once."""
    started = threading.Barrier(THREADS)
    got: list[object] = []

    def call() -> None:
        started.wait()
        got.append(get())

    threads = [threading.Thread(target=call) for _ in range(THREADS)]
    for it in threads:
        it.start()
    for it in threads:
        it.join()
    return got


def answers_while_locked(get: Callable[[], object], lock: Any) -> object:
    """What `get` gives while another thread holds `lock`: a provider already connected takes no lock to give it."""
    got: list[object] = []
    with lock:
        asking = threading.Thread(target=lambda: got.append(get()), daemon=True)
        asking.start()
        asking.join(timeout=5)
    assert got, "the provider waited for the lock to give what it had already made"
    return got[0]


@pytest.fixture
def made() -> Made:
    return Made()


def oracle(made: Made, monkeypatch: pytest.MonkeyPatch) -> tuple[ConnectionProvider, Callable[[], object]]:
    monkeypatch.setattr(oracledb, "create_pool", made.make)
    provider = OracleConnectionProvider("ora", "localhost:1521/FREEPDB1")
    return provider, provider._pool_of


def postgres(made: Made, monkeypatch: pytest.MonkeyPatch) -> tuple[ConnectionProvider, Callable[[], object]]:
    monkeypatch.setattr(psycopg_pool, "ConnectionPool", made.make)
    provider = PostgresConnectionProvider("pg", "localhost", 5432, "drivine")
    return provider, provider._pool_of


def neo4j(made: Made, monkeypatch: pytest.MonkeyPatch) -> tuple[ConnectionProvider, Callable[[], object]]:
    class GraphDatabase:
        driver = staticmethod(made.make)

    monkeypatch.setattr(neo4j_connection_provider, "GraphDatabase", GraphDatabase)
    provider = Neo4jConnectionProvider("neo", DatabaseType.NEO4J, "bolt://localhost:7687", None)
    return provider, lambda: provider.driver


@pytest.mark.parametrize("store", [oracle, postgres, neo4j], ids=["oracle", "postgres", "neo4j"])
def test_threads_that_connect_at_once_share_one_pool_which_end_closes(
    store: Callable[..., tuple[ConnectionProvider, Callable[[], object]]], made: Made, monkeypatch: pytest.MonkeyPatch
):
    provider, get = store(made, monkeypatch)
    got = at_once(get)
    assert len(made.made) == 1
    assert got == made.made * THREADS
    lock = getattr(provider, "_making_driver", None) or provider._making_pool  # pyright: ignore[reportAttributeAccessIssue]
    assert answers_while_locked(get, lock) is made.made[0]
    provider.end()
    assert made.closed == made.made
    # Ended, the provider makes a new one when next asked, and only one.
    assert at_once(get) == [made.made[1]] * THREADS
    assert len(made.made) == 2


def test_threads_that_connect_at_once_to_falkordb_share_one_client_which_end_closes(
    made: Made, monkeypatch: pytest.MonkeyPatch
):
    # FalkorDB's client asks the server what it is as it's made, so each thread makes one outside the lock: all are
    # given the first one set, which end closes, and the others are dropped.
    monkeypatch.setattr(falkordb, "FalkorDB", made.make)
    provider = FalkorDbConnectionProvider("falkor", "drivine", "localhost", 6379)
    got = at_once(lambda: provider.client)
    assert len({id(it) for it in got}) == 1
    assert got[0] in made.made
    assert answers_while_locked(lambda: provider.client, provider._making_client) is got[0]
    provider.end()
    assert made.closed == [got[0]]
    again = at_once(lambda: provider.client)
    assert len({id(it) for it in again}) == 1
    assert again[0] is not got[0]
