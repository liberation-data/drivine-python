"""
A registry closed while threads query through it (#665). Each provider lets its pool go and closes it; queries that
raced the close either ran on the pool before it closed or are refused with DrivineError, and nothing else escapes. On
Oracle the pool was closed by force while threads still ran statements on its sessions: a connection given back after
had python-oracledb's bare `ValueError` raised from its release, and twice the interpreter crashed, a statement running
on a session the close was tearing down. It now waits for the connections to come back (see DRAIN_GRACE). A crash
here kills the pytest process rather than failing the test.
"""

import logging
import threading
import time
from typing import Any

import pytest

from drivine import DrivineError, QuerySpecification, cypher_statement
from drivine.sync import PersistenceManagerFactory
from drivine.sync.connection.oracle import oracle_connection_provider
from tests.sync_integration.conftest import ORACLE, POSTGRES
from tests.sync_integration.sql.new_graph import drop_graph, new_graph_registry, registry_on

SQL_STORES = [*(["postgres"] if POSTGRES else []), *(["oracle"] if ORACLE else [])]
THREADS = 32
QUERIES = 5
"""Each thread's queries in a round, the close coming at some moment among them."""
ROUNDS = 12
POOL_MAX = 4
"""
The most connections a round's pool holds: 32 threads still race for them, and Oracle, which frees a closed session's
server process only some time after, isn't left with more than it can hand out to the next connection (ORA-12516).
"""
COUNT = QuerySpecification[Any](cypher_statement("MATCH (w:Warm) RETURN count(w)"))


def sessions(factory: PersistenceManagerFactory, store: str) -> int:
    """The test user's sessions on Postgres, the registry's own among them; 0 on Oracle, which isn't asked."""
    if store == "oracle":
        return 0
    return factory.get(store).get_one(
        QuerySpecification[Any](
            "SELECT COUNT(*) AS n FROM pg_stat_activity WHERE datname = current_database() AND usename = current_user"
        )
    )["n"]


def settle(factory: PersistenceManagerFactory, store: str, want: int) -> int:
    """The sessions, asked again for up to 10 seconds until there are at most `want`: a closed one goes in a while."""
    got = sessions(factory, store)
    for _ in range(50):
        if got <= want:
            break
        time.sleep(0.2)
        got = sessions(factory, store)
    return got


def track(provider: Any) -> list[Any]:
    """Each pool the provider makes from now on."""
    made: list[Any] = []
    new_pool = provider._new_pool

    def recorded() -> Any:
        pool = new_pool()
        made.append(pool)
        return pool

    provider._new_pool = recorded
    return made


def closed(pool: Any) -> bool:
    """Whether a psycopg pool, or a python-oracledb one, is closed: a psycopg pool never opened is too."""
    if hasattr(pool, "closed"):
        return bool(pool.closed) or not getattr(pool, "_opened", True)
    return getattr(pool, "_impl", None) is None


@pytest.mark.parametrize("store", SQL_STORES)
def test_a_registry_closed_as_threads_query_raises_only_drivine_error_and_leaves_nothing_open(
    store: str, factory: PersistenceManagerFactory, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    # Long enough that a slow box drains in time: what is asserted is that the pool closed once its connections were
    # back, not how fast they came back.
    monkeypatch.setattr(oracle_connection_provider, "DRAIN_GRACE", 60.0)
    warm, name = new_graph_registry(store)
    PersistenceManagerFactory(warm).get(store).execute(QuerySpecification[Any](cypher_statement("CREATE (:Warm)")))
    warm.close()
    baseline = settle(factory, store, 0)
    try:
        with caplog.at_level(logging.WARNING, "drivine.connection"):
            for round_ in range(ROUNDS):
                race_round(store, name, factory, baseline, round_)
        # The pool closed once its connections were back, not by force (see DRAIN_GRACE).
        assert [it.getMessage() for it in caplog.records if "by force" in it.getMessage()] == []
    finally:
        drop_graph(factory.get(store), name)


def race_round(store: str, name: str, factory: PersistenceManagerFactory, baseline: int, round_: int) -> None:
    registry = registry_on(store, name, pool_max=POOL_MAX)
    provider = registry.providers[0]
    made = track(provider)
    pm = PersistenceManagerFactory(registry).get(store)
    started = threading.Barrier(THREADS + 1)
    errors: list[BaseException] = []

    def query() -> None:
        started.wait()
        for _ in range(QUERIES):
            try:
                pm.query(COUNT)
            except BaseException as failure:
                errors.append(failure)

    def close() -> None:
        started.wait()
        # At a moment that varies by round: before the first query, among them, or after most.
        time.sleep(0.004 * (round_ % 12))
        registry.close()

    threads = [threading.Thread(target=query) for _ in range(THREADS)] + [threading.Thread(target=close)]
    for it in threads:
        it.start()
    for it in threads:
        it.join()
    kinds = sorted({f"{type(it).__name__}: {str(it)[:80]}" for it in errors})
    assert not any(isinstance(it, ValueError) for it in errors), kinds
    assert all(isinstance(it, DrivineError) for it in errors), kinds
    assert [it for it in made if not closed(it)] == [], "a pool made is still open after the registry closed"
    left = settle(factory, store, baseline) - baseline
    assert left <= 0, f"{left} session(s) left after the registry closed"
