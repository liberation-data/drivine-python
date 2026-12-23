# Written by scripts/unasync.py from drivine/connection/neo4j/neo4j_connection_provider.py:
# change that, and run the script again.
from __future__ import annotations

import threading
from typing import Any

from neo4j import Auth, Driver, GraphDatabase, TrustSystemCAs

from drivine.connection.database_type import DatabaseType
from drivine.sync.connection.connection import Connection
from drivine.sync.connection.connection_provider import ConnectionProvider, closed_error
from drivine.sync.connection.neo4j.neo4j_connection import Neo4jConnection
from drivine.utils.short_id import short_id


class Neo4jConnectionProvider(ConnectionProvider):
    """
    Connections to a Bolt engine, on the async Neo4j driver: Neo4j, Memgraph and Neptune. The driver is made on the
    first connection, inside the event loop that will use it.
    """

    def __init__(
        self,
        name: str,
        type: DatabaseType,
        uri: str,
        auth: Auth | tuple[str, str] | None,
        database: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> None:
        self.name = name
        self.type = type
        self.uri = uri
        # Kept private (#503): not part of the provider's API, nor of anything that prints its attributes by name.
        self._auth = auth
        self.database = database
        self.config = config or {}
        self._driver: Driver | None = None
        self._making_driver = threading.Lock()
        """
        Held while the driver is made or let go: threads of the sync API that connect at once to a provider not yet
        connected share one driver, where each made one of its own and all but the last were left open (#662).
        """
        self._closed = False
        """
        Whether `close` has let the provider go: it makes no driver after, where `end` lets the next connection
        make one.
        """

    @property
    def driver(self) -> Driver:
        """
        The provider's driver, made if it has none. Once the provider is closed, it makes none, and raises
        DrivineError.
        """
        # Read first without the lock, which only making it needs: every connection asks, and the driver, once made, is
        # read whole (a single attribute's read is atomic). Asked again under the lock, if another thread made it.
        driver = self._driver
        if driver is not None:
            return driver
        with self._making_driver:
            if self._driver is None:
                if self._closed:
                    raise closed_error(self)
                self._driver = GraphDatabase.driver(self.uri, auth=self._auth, **self.config)  # pyright: ignore[reportUnknownMemberType]
            return self._driver

    def connect(self) -> Connection:
        driver = self.driver
        try:
            session = driver.session(database=self.database)  # pyright: ignore[reportUnknownMemberType]
        except Exception as error:
            # The driver read as the provider closes, and closed: DrivineError, as a connection asked for after gets.
            if self._closed:
                raise closed_error(self) from error
            raise
        if self._closed:
            # The driver gives a session while it closes, marking itself closed only once its pool is: one made then
            # would open a connection the closed driver never closes. It has none yet, as a session connects lazily.
            session.close()
            raise closed_error(self)
        return Neo4jConnection(session, short_id(), engine=self.type)

    def end(self) -> None:
        self._let_go(closing=False)

    def close(self) -> None:
        """
        Closes the driver, as `end` does, and makes no driver after: a connection asked for then raises DrivineError,
        where after `end` it would make a driver that nothing closed. A connection that read the driver just before
        is refused by the driver, which is closed, and raises DrivineError too.
        """
        self._let_go(closing=True)

    def _let_go(self, closing: bool) -> None:
        with self._making_driver:
            self._closed = self._closed or closing
            driver, self._driver = self._driver, None
        if driver is not None:
            driver.close()


def neo4j_provider(
    name: str,
    type: DatabaseType,
    host: str,
    port: int,
    user: str | None,
    password: str | None,
    database: str | None,
    protocol: str,
    pool_max: int | None,
    connection_timeout: int | None,
) -> Neo4jConnectionProvider:
    """
    Neo4j, or Memgraph, whose default install has auth off, so its credentials are optional.
    """
    auth = (user, password or "") if user else None
    return Neo4jConnectionProvider(
        name, type, f"{protocol}://{host}:{port}", auth, database, _config(pool_max, connection_timeout)
    )


def neptune_provider(
    name: str, host: str, port: int, protocol: str, connection_timeout: int | None
) -> Neo4jConnectionProvider:
    """
    Neptune speaks Bolt over TLS. Without IAM auth it takes any basic token, and one connection at a time.
    """
    auth = Auth("basic", "username", "", realm="realm")
    config = _config(1, connection_timeout)
    if protocol == "bolt":
        config.update(encrypted=True, trusted_certificates=TrustSystemCAs())
    return Neo4jConnectionProvider(name, DatabaseType.NEPTUNE, f"{protocol}://{host}:{port}", auth, None, config)


def _config(pool_max: int | None, connection_timeout: int | None) -> dict[str, Any]:
    config: dict[str, Any] = {}
    if pool_max is not None:
        config["max_connection_pool_size"] = pool_max
    if connection_timeout is not None:
        config["connection_timeout"] = connection_timeout / 1000
    return config
