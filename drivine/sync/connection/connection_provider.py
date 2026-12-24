# Written by scripts/unasync.py from drivine/connection/connection_provider.py:
# change that, and run the script again.
from __future__ import annotations

from abc import ABC, abstractmethod

from drivine.connection.database_type import DatabaseType
from drivine.drivine_error import DrivineError
from drivine.sync.connection.connection import Connection


class ConnectionProvider(ABC):
    """
    Provides connections to one database.
    """

    name: str
    """The name the database is registered under."""
    type: DatabaseType
    graph_name: str | None = None
    """
    The graph the store names, where it names one: on Oracle, the property graph and its tables; on Postgres, the
    tables an object manager works on.
    """

    @abstractmethod
    def connect(self) -> Connection: ...

    @abstractmethod
    def end(self) -> None:
        """
        Closes the provider's driver or pool. The provider stays usable: its next connection makes a new one. To let it
        go for good, as a registry does as it closes, call `close`.
        """

    def close(self) -> None:
        """
        Ends the provider for good: closes its driver or pool, as `end` does, and refuses any connection asked for
        after, with DrivineError, rather than make a new one that nothing would close. `DatabaseRegistry.close` calls it
        on each of its providers. Drivine's own providers override it, and closing one again does nothing. Here it is
        `end`, for a provider of the application's own with nothing to make again.
        """
        self.end()

    def __repr__(self) -> str:
        return f"{type(self).__name__}(name={self.name!r}, type={self.type.value})"


def closed_error(provider: ConnectionProvider) -> DrivineError:
    """What a provider that was closed raises when asked for a connection: see ConnectionProvider.close."""
    return DrivineError(
        f"{provider!r} was closed, as its DatabaseRegistry closes it, and makes no more connections. Register the "
        "database in a new DatabaseRegistry to connect to it again."
    )
