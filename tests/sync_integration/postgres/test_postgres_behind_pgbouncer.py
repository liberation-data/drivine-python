# Written by scripts/unasync.py from tests/integration/postgres/test_postgres_behind_pgbouncer.py:
# change that, and run the script again.
"""
Behind PgBouncer, which by default refuses a connection whose startup carries `options` (08P01, "unsupported startup
parameter"), Drivine connects without its own startup options, says so once, and works: without the fallback, every
connection would be refused (#647). The unit tests (tests/unit/test_postgres_startup.py) test the fallback alone; this
runs it against a real PgBouncer, in transaction mode, before Postgres 16, as Drivine for TypeScript's
PostgresBehindPgBouncer.spec.ts does. The two containers are this suite's own, on a network of their own.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest

from drivine.sync import QuerySpecification
from drivine.sync.connection.postgres.postgres_connection_provider import PostgresConnectionProvider
from tests.sync_integration.postgres.conftest import ON_POSTGRES

pytestmark = ON_POSTGRES

USER = "drivine"
PASSWORD = "drivine"
DATABASE = "drivine"


@pytest.fixture(scope="module")
def pgbouncer() -> Iterator[tuple[str, int]]:
    """PgBouncer in transaction mode before Postgres 16: the host and port it is reached at."""
    from testcontainers.core.container import DockerContainer
    from testcontainers.core.network import Network
    from testcontainers.core.wait_strategies import LogMessageWaitStrategy, PortWaitStrategy

    with Network() as network:
        postgres = (
            DockerContainer("postgres:16")
            .with_network(network)
            .with_network_aliases("pg")
            .with_env("POSTGRES_USER", USER)
            .with_env("POSTGRES_PASSWORD", PASSWORD)
            .with_env("POSTGRES_DB", DATABASE)
            .waiting_for(
                LogMessageWaitStrategy(
                    re.compile(r"database system is ready to accept connections"), times=2
                ).with_startup_timeout(120)
            )
        )
        with postgres:
            bouncer = (
                DockerContainer("edoburu/pgbouncer:latest")
                .with_network(network)
                .with_env("DATABASE_URL", f"postgres://{USER}:{PASSWORD}@pg:5432/{DATABASE}")
                .with_env("POOL_MODE", "transaction")
                .with_env("AUTH_TYPE", "scram-sha-256")
                .with_exposed_ports(5432)
                .waiting_for(PortWaitStrategy(5432).with_startup_timeout(120))
            )
            with bouncer:
                host, port = bouncer.get_container_host_ip(), int(bouncer.get_exposed_port(5432))
                ready(host, port)
                yield host, port


def ready(host: str, port: int) -> None:
    """
    Waits for PgBouncer to hand a connection on to Postgres: it listens before it does, and closes a connection
    meanwhile ("server closed the connection unexpectedly").
    """
    deadline = time.monotonic() + 60
    while True:
        try:
            psycopg.connect(host=host, port=port, user=USER, password=PASSWORD, dbname=DATABASE).close()
            return
        except psycopg.OperationalError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.5)


def test_a_connection_whose_startup_carries_options_is_refused(pgbouncer: tuple[str, int]):
    host, port = pgbouncer
    reach: dict[str, Any] = {"host": host, "port": port, "user": USER, "password": PASSWORD, "dbname": DATABASE}
    with pytest.raises(psycopg.OperationalError, match="unsupported startup parameter"):
        psycopg.connect(**reach, options="-c jit_above_cost=-1")


def test_drivine_connects_without_its_startup_options_and_says_so_once(
    pgbouncer: tuple[str, int], caplog: pytest.LogCaptureFixture
):
    host, port = pgbouncer
    provider = PostgresConnectionProvider("pgbouncer", host, port, DATABASE, USER, PASSWORD, graph="cy_bouncer")
    try:
        with caplog.at_level(logging.WARNING, logger="drivine.connection"):
            for _ in range(3):
                connection = provider.connect()
                try:
                    # The database's own threshold, Drivine's options not sent, and no SET in their place.
                    rows = connection.query(QuerySpecification[Any]("SHOW jit_above_cost"))
                    assert rows == [{"jit_above_cost": "100000"}]
                finally:
                    connection.release()
        refusals = [it.getMessage() for it in caplog.records if "refuses startup options" in it.getMessage()]
        assert len(refusals) == 1, refusals
    finally:
        provider.end()
