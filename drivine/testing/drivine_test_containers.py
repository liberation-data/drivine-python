from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import MutableMapping
from dataclasses import dataclass, field

from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import LogMessageWaitStrategy, PortWaitStrategy

from drivine.connection.database_type import DatabaseType
from drivine.testing.container_connection import ContainerConnection
from drivine.testing.test_container_spec import TestContainerSpec

logger = logging.getLogger("drivine.testing")

TEST_CONTAINER_USER = "drivine"
"""The user every container that takes one is made with."""
TEST_CONTAINER_PASSWORD = "drivine-test"
"""At least eight characters, which Neo4j wants."""


def _neo4j(image: str) -> DockerContainer:
    return (
        DockerContainer(image)
        .with_env("NEO4J_AUTH", f"neo4j/{TEST_CONTAINER_PASSWORD}")
        .with_exposed_ports(7687)
        .waiting_for(LogMessageWaitStrategy(re.compile(r"Started\.")).with_startup_timeout(120))
    )


def _memgraph(image: str) -> DockerContainer:
    # Memgraph logs that it is running before Bolt takes connections, and opens the port before it answers on it:
    # wait on the port, then on Bolt.
    return DockerContainer(image).with_exposed_ports(7687).waiting_for(PortWaitStrategy(7687))


def _bolt_ready(reach: ContainerConnection, timeout: float = 60) -> None:
    from neo4j import GraphDatabase

    auth = (reach.user_name, reach.password or "") if reach.user_name else None
    deadline = time.monotonic() + timeout
    while True:
        try:
            with GraphDatabase.driver(f"bolt://{reach.host}:{reach.port}", auth=auth) as driver:  # pyright: ignore[reportUnknownMemberType]
                driver.verify_connectivity()  # pyright: ignore[reportUnknownMemberType]
            return
        except Exception:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.25)


def _reach(port: int, user_name: str | None = None, password: str | None = None):
    def connection(started: DockerContainer) -> ContainerConnection:
        return ContainerConnection(
            started.get_container_host_ip(), int(started.get_exposed_port(port)), user_name, password
        )

    return connection


def _falkordb(image: str) -> DockerContainer:
    return DockerContainer(image).with_exposed_ports(6379).waiting_for(PortWaitStrategy(6379))


def _redis_ready(reach: ContainerConnection, timeout: float = 60) -> None:
    import socket

    deadline = time.monotonic() + timeout
    while True:
        try:
            with socket.create_connection((reach.host, reach.port), timeout=1) as connection:
                connection.sendall(b"PING\r\n")
                if connection.recv(16).startswith(b"+PONG"):
                    return
        except OSError:
            pass
        if time.monotonic() > deadline:
            raise TimeoutError(f"FalkorDB at {reach.host}:{reach.port} didn't answer PING.")
        time.sleep(0.25)


def _oracle(image: str) -> DockerContainer:
    # The listener is up before the pluggable database is open and the user made in it.
    return (
        DockerContainer(image)
        .with_env("ORACLE_PASSWORD", TEST_CONTAINER_PASSWORD)
        .with_env("APP_USER", TEST_CONTAINER_USER)
        .with_env("APP_USER_PASSWORD", TEST_CONTAINER_PASSWORD)
        .with_exposed_ports(1521)
        .waiting_for(LogMessageWaitStrategy(re.compile(r"DATABASE IS READY TO USE!")).with_startup_timeout(300))
    )


def _oracle_reach(started: DockerContainer) -> ContainerConnection:
    # An ordinary user of the pluggable database: the administrators' tablespace can't hold a graph's JSON column.
    return ContainerConnection(
        started.get_container_host_ip(),
        int(started.get_exposed_port(1521)),
        TEST_CONTAINER_USER,
        TEST_CONTAINER_PASSWORD,
        "FREEPDB1",
    )


TEST_CONTAINER_DATABASE = "drivine"
"""The database a Postgres container is made with, which its datasources are pointed at."""


def _postgres(image: str) -> DockerContainer:
    # The server is ready once, for the init scripts, before it restarts and is ready for good.
    return (
        DockerContainer(image)
        .with_env("POSTGRES_USER", TEST_CONTAINER_USER)
        .with_env("POSTGRES_PASSWORD", TEST_CONTAINER_PASSWORD)
        .with_env("POSTGRES_DB", TEST_CONTAINER_DATABASE)
        .with_exposed_ports(5432)
        .waiting_for(
            LogMessageWaitStrategy(
                re.compile(r"database system is ready to accept connections"), times=2
            ).with_startup_timeout(120)
        )
    )


def _postgres_reach(started: DockerContainer) -> ContainerConnection:
    return ContainerConnection(
        started.get_container_host_ip(),
        int(started.get_exposed_port(5432)),
        TEST_CONTAINER_USER,
        TEST_CONTAINER_PASSWORD,
        TEST_CONTAINER_DATABASE,
    )


TEST_CONTAINER_SPECS: dict[DatabaseType, TestContainerSpec] = {
    # FalkorDB and Memgraph run their latest images, as drivine4j's containers do, so a new engine release reaches the
    # tests as soon as it is out. `<TYPE>_TEST_IMAGE` pins one to hold it back. Neo4j runs 2026.10.2, the last release
    # the Cypher spec passes on, until the spec moves to 2026.11.0, which gives other rows for a float divided or taken
    # % by an integer zero, toString() of a list of one kind and a duration's field that is NaN (#633).
    DatabaseType.NEO4J: TestContainerSpec(
        "neo4j:2026.10.2", 7687, _neo4j, _reach(7687, "neo4j", TEST_CONTAINER_PASSWORD)
    ),
    DatabaseType.FALKORDB: TestContainerSpec(
        "falkordb/falkordb:latest", 6379, _falkordb, _reach(6379), ready=_redis_ready
    ),
    DatabaseType.MEMGRAPH: TestContainerSpec(
        "memgraph/memgraph:latest", 7687, _memgraph, _reach(7687), ready=_bolt_ready
    ),
    # Pinned to the last 23-faststart python-oracledb reads: the image republished on 2026-11-17 writes OSON version 2,
    # which python-oracledb 26.0.1 refuses (DPY-3021), and 26.1.0 names no fix of. Unpin once a release reads it.
    DatabaseType.ORACLE: TestContainerSpec(
        "gvenzl/oracle-free:23-faststart@sha256:33322969a450d72c507b08d7f690d9e1d9b60aebaebc35a75b7c0b8ab4baac77",
        1521,
        _oracle,
        _oracle_reach,
    ),
    # pgvector's image: Postgres with the extension a vector search uses, which the object manager makes where it can.
    DatabaseType.POSTGRES: TestContainerSpec("pgvector/pgvector:pg16", 5432, _postgres, _postgres_reach),
}
"""The containers Drivine can start, by the type of the datasource that wants one."""

_TYPE_KEY = re.compile(r"^(?:(.+)_)?DATABASE_TYPE$")


@dataclass
class DrivineTestContainers:
    """
    Test containers for the datasources configured in the environment, as TypeScript's Drivine and drivine4j start
    them.

    For each datasource (`DATABASE_TYPE`, or `<NAME>_DATABASE_TYPE` for a named one) of a type that has a container,
    a container is started, and the datasource's host and port, and whatever else the container fixes, are rewritten
    to reach it. Datasources of one type share one container.

    `USE_LOCAL_<TYPE>=true` starts no container for that type and leaves its datasources as they are, to work against
    an instance of your own. `<TYPE>_TEST_IMAGE` picks another image.
    """

    started: dict[DatabaseType, DockerContainer] = field(default_factory=lambda: {})

    @staticmethod
    def use_local(type: DatabaseType, env: MutableMapping[str, str]) -> bool:
        return env.get(f"USE_LOCAL_{type.value}", "").lower() == "true"

    @staticmethod
    def image(type: DatabaseType, env: MutableMapping[str, str]) -> str | None:
        """The image the type's container runs: `<TYPE>_TEST_IMAGE`, or the type's default. None for no container."""
        spec = TEST_CONTAINER_SPECS.get(type)
        return None if spec is None else env.get(f"{type.value}_TEST_IMAGE") or spec.image

    @staticmethod
    def datasources(env: MutableMapping[str, str]) -> list[tuple[str, DatabaseType]]:
        """The prefix of each datasource in the environment, '' for the default one, with its type."""
        found: list[tuple[str, DatabaseType]] = []
        for key, value in env.items():
            match = _TYPE_KEY.match(key)
            if match is None or not value.strip():
                continue
            try:
                kind = DatabaseType(value.strip().upper())
            except ValueError:
                continue
            found.append((f"{match.group(1)}_" if match.group(1) else "", kind))
        return found

    @classmethod
    def start(cls, env: MutableMapping[str, str] | None = None) -> DrivineTestContainers:
        env = os.environ if env is None else env
        containers = cls()
        try:
            for prefix, kind in cls.datasources(env):
                spec = TEST_CONTAINER_SPECS.get(kind)
                if spec is None or cls.use_local(kind, env):
                    continue
                started = containers.started.get(kind)
                if started is None:
                    image = cls.image(kind, env) or spec.image
                    logger.info("Starting %s for %s", image, kind.value)
                    started = spec.container(image).start()
                    containers.started[kind] = started
                    if spec.ready is not None:
                        spec.ready(spec.connection(started))
                reach = spec.connection(started)
                env[f"{prefix}DATABASE_HOST"] = reach.host
                env[f"{prefix}DATABASE_PORT"] = str(reach.port)
                for name, value in (
                    ("DATABASE_USER", reach.user_name),
                    ("DATABASE_PASSWORD", reach.password),
                    ("DATABASE_NAME", reach.database_name),
                ):
                    if value is not None:
                        env[f"{prefix}{name}"] = value
        except BaseException:
            containers.stop()
            raise
        return containers

    def stop(self) -> None:
        for kind, container in self.started.items():
            try:
                container.stop()
            except Exception as error:
                logger.warning("Stopping the %s container failed: %s", kind.value, error)
        self.started.clear()
