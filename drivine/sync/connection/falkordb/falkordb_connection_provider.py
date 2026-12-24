# Written by scripts/unasync.py from drivine/connection/falkordb/falkordb_connection_provider.py:
# change that, and run the script again.
from __future__ import annotations

import threading
from typing import Any

from drivine.connection.auto_commit_transactions import AutoCommitTransactions
from drivine.connection.database_type import DatabaseType
from drivine.connection.transaction_mode import TransactionMode
from drivine.sync.connection.connection import Connection
from drivine.sync.connection.connection_provider import ConnectionProvider, closed_error
from drivine.sync.connection.falkordb.falkordb_connection import FalkorDbConnection
from drivine.utils.short_id import short_id


class FalkorDbConnectionProvider(ConnectionProvider):
    """
    Connections to a graph on a FalkorDB server, on the async falkordb client, which is made on the first connection
    and shared.
    """

    def __init__(
        self,
        name: str,
        graph_name: str,
        host: str,
        port: int,
        user_name: str | None = None,
        password: str | None = None,
        connection_timeout: int | None = None,
        transaction_mode: TransactionMode = TransactionMode.WARN,
    ) -> None:
        self.name = name
        self.type = DatabaseType.FALKORDB
        self.graph_name = graph_name
        self.host = host
        self.port = port
        self.user_name = user_name
        # Kept private (#503): not part of the provider's API, nor of anything that prints its attributes by name.
        self._password = password
        self.connection_timeout = connection_timeout
        self.transaction_mode = transaction_mode
        self.transactions = AutoCommitTransactions("FalkorDB", transaction_mode)
        self._client: Any = None
        self._making_client = threading.Lock()
        """
        Held while the client is set or let go: threads of the sync API that connect at once to a provider not yet
        connected share one client, where each made one of its own and all but the last were left open (#662).
        """
        self._closed = False
        """
        Whether `close` has let the provider go: it makes no client after, where `end` lets the next connection
        make one.
        """

    @property
    def client(self) -> Any:
        """
        The provider's client, made if it has none. Once the provider is closed, it makes none, and raises
        DrivineError.
        """
        client = self._client
        if client is not None:
            return client
        if self._closed:
            raise closed_error(self)
        from falkordb import FalkorDB

        # Made outside the lock, because the client asks the server what it is as it's made: threads that lose the race
        # drop theirs, given out to no one, and its one connection closes with it.
        timeout = self.connection_timeout / 1000 if self.connection_timeout is not None else None
        made = FalkorDB(
            host=self.host,
            port=self.port,
            username=self.user_name,
            password=self._password,
            socket_connect_timeout=timeout,
        )
        with self._making_client:
            if self._client is None:
                if self._closed:
                    raise closed_error(self)
                self._client = made
            return self._client

    def connect(self) -> Connection:
        return FalkorDbConnection(self.client.select_graph(self.graph_name), self.transactions, short_id())

    def constraint(self, operation: str, label: str, properties: tuple[str, ...]) -> None:
        """Creates or drops a uniqueness constraint, a Redis command FalkorDB takes in place of DDL."""
        graph = self.client.select_graph(self.graph_name)
        if operation == "CREATE":
            graph.create_node_unique_constraint(label, *properties)
        else:
            graph.drop_node_unique_constraint(label, *properties)

    def end(self) -> None:
        self._let_go(closing=False)

    def close(self) -> None:
        """
        Closes the client, as `end` does, and makes no client after: a connection asked for then raises DrivineError,
        where after `end` it would make a client that nothing closed. A connection given out just before, and used
        after, is redis-py's: its client connects again for it, and that socket is closed only as it is collected.
        """
        self._let_go(closing=True)

    def _let_go(self, closing: bool) -> None:
        # Cleared before waiting, so a second call made meanwhile doesn't close the client again.
        with self._making_client:
            self._closed = self._closed or closing
            client, self._client = self._client, None
        if client is not None:
            client.close()
