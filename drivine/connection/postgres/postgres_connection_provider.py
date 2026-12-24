from __future__ import annotations

import threading
from typing import Any

from drivine import concurrency
from drivine.backend.postgres.postgres_graph import PostgresGraph
from drivine.backend.postgres.postgres_stored_functions import PostgresStoredFunctions
from drivine.backend.sql.sql_graph import DEFAULT_GRAPH
from drivine.backend.sql.store_layout import stamping
from drivine.backend.store_statements import store_statements
from drivine.connection.connection import Connection
from drivine.connection.connection_provider import ConnectionProvider, closed_error
from drivine.connection.database_type import DatabaseType
from drivine.connection.graph_tables import GraphTables, judge
from drivine.connection.postgres.postgres_connection import PostgresConnection
from drivine.connection.postgres.postgres_startup import PostgresStartup, own_options
from drivine.manager.contention import ddl_deadlocked, when_not_contended


class PostgresConnectionProvider(ConnectionProvider):
    """
    Connections to Postgres, from a pool of its own, through psycopg. Each connection commits a statement as it runs,
    outside a transaction. The graph's tables are made on the first connection when they aren't there (see
    GraphTables), so Cypher or SQL sent through a persistence manager alone finds them, as an object manager's
    statements do. Each connection opens with the module's session, JIT off, before the user's own startup options
    (see PostgresStartup).
    """

    def __init__(
        self,
        name: str,
        host: str,
        port: int,
        database: str,
        user_name: str | None = None,
        password: str | None = None,
        pool_max: int = 10,
        connection_timeout: int | None = None,
        idle_timeout: int | None = None,
        graph: str | None = None,
        options: str | None = None,
    ) -> None:
        """
        `connection_timeout` and `idle_timeout` are in ms. `graph` is the graph this database's managers work on, the
        tables Cypher is compiled to SQL over: `drivine` unless named. `options` are the startup options of the user's
        own, `-c name=value …`, PGOPTIONS where none are given: each connection opens with the module's session first,
        `-c jit_above_cost=-1`, so a setting of the user's own wins (see PostgresStartup).
        """
        self.name = name
        self.type = DatabaseType.POSTGRES
        self.host = host
        self.port = port
        self.database = database
        self.user_name = user_name
        # Kept private (#503): not part of the provider's API, nor of anything that prints its attributes by name.
        self._password = password
        self.pool_max = pool_max
        self.connection_timeout = connection_timeout
        self.idle_timeout = idle_timeout
        # Refuses a name that can't name the graph's tables now, rather than at the first statement.
        self.graph = PostgresGraph(graph or DEFAULT_GRAPH)
        self.graph_name = self.graph.name
        self.options = own_options(options)
        self._pool: Any = None
        self._making_pool = threading.Lock()
        """
        Held while the pool is made or let go: threads of the sync API that connect at once to a provider not yet
        connected share one pool, where each made one of its own and all but the last were left open (#662).
        """
        self._closed = False
        """
        Whether `close` has let the provider go: it makes no pool after, where `end` lets the next connection
        make one.
        """
        self._tables = GraphTables(self.graph.ensuring)
        # The pool's answer to the store's probe of <graph>_list_text, asked once: see `_list_text_stored`.
        self._list_text: bool | None = None
        self._probing = concurrency.Lock()

    async def connect(self) -> Connection:
        """
        A connection, the graph's tables made first if this is the pool's first. The block is one statement, so it is
        applied whole or not at all. One turned away by a deadlock with other sessions' writes (40P01), as a session
        that waited for another's making may be when it then runs the block's statements over tables in use, is run
        again after a pause, and finds the store made (see ddl_deadlocked; #287, liberation-data/drivine#454).
        """
        pool = await self._opened_pool()
        connection = await self._connection_of(pool)
        try:
            await self._tables.ensure(lambda statement: self._ensure(connection, pool, statement))
            stored = await self._list_text_stored(connection)
        except BaseException:
            await pool.putconn(connection)
            raise
        return PostgresConnection(
            connection, pool.putconn, f"postgres.{connection.info.backend_pid}", self.graph.name, stored
        )

    async def _list_text_stored(self, connection: Any) -> bool:
        """
        Whether `toString()` of a list of open kind calls the graph's `<graph>_list_text` on this pool's connections
        (drivine-cypher-spec#566): where the store's probe, the module's, gives a row. It gives one where the function
        is there and the session may call it, and Postgres's JIT won't fire on it (`jit` off, no JIT in the server, or
        `jit_above_cost` negative or at least 10,000,000): Postgres plans that `LANGUAGE sql` function on every call,
        and where JIT fires compiles it on every call too, some 17 ms a row (drivine-cypher-spec#697). Elsewhere a
        statement writes the list's text out where it is read, which gives the same text. Asked once for the pool, on
        `connection`, its first after the graph is ensured, as the module's README says; no row, or any error, leaves it
        off. Each connection outside a transaction commits itself, so a probe that fails leaves nothing behind.
        """
        if self._list_text is not None:
            return self._list_text
        async with self._probing:
            if self._list_text is None:
                probes = (store_statements("postgres", self.graph.name).stored_functions or {}).get("probes", {})
                probe = probes.get("listTextStored")
                found = False
                if probe is not None:
                    try:
                        async with connection.cursor() as cursor:
                            await cursor.execute(probe)
                            found = await cursor.fetchone() is not None
                    except Exception:  # noqa: BLE001 - any error leaves it off, as the module's README says
                        found = False
                self._list_text = found
            return self._list_text

    async def connect_unjudged(self) -> Connection:
        """
        A connection that neither makes the graph's tables nor judges its store layout, as `connect` does first: what a
        store layout migration runs on, as the graph it migrates is one `connect` refuses (see StoreLayoutMigration).
        """
        pool = await self._opened_pool()
        connection = await self._connection_of(pool)
        return PostgresConnection(connection, pool.putconn, f"postgres.{connection.info.backend_pid}", self.graph.name)

    async def prepare_unjudged(self, connection: Connection) -> None:
        """
        Makes the graph's tables on `connection`, one of `connect_unjudged`'s, as a first connection makes them,
        without the layout's verdict: a store layout migration's `prepare`.
        """
        assert isinstance(connection, PostgresConnection)
        statement = self.graph.ensuring
        await when_not_contended(lambda: connection.connection.execute(statement), ddl_deadlocked)
        PostgresStoredFunctions.ensured(self.graph.name)

    def stamp_statement(self) -> tuple[str, dict[str, Any]]:
        """
        The stamp's `assign_if_absent` of this layout, and what it binds: a new id and this moment, as a first
        connection stamps a graph (see store_layout.stamping). A store layout migration's `assignStamp`.
        """
        stamp = stamping("postgres", self.graph.name)
        return stamp.statement, dict(stamp.parameters)

    async def _ensure(self, connection: Any, pool: Any, statement: str) -> None:
        """
        Judges the graph's store layout (see graph_tables.judge), then runs `statement`, the graph's `ensuring`: a graph
        this version doesn't read is refused with StoreLayoutError before anything is made in it.
        """
        graph = self.graph
        await judge(
            "postgres", graph.name, graph.tables_made, PostgresConnection(connection, pool.putconn, "", graph.name)
        )
        await when_not_contended(lambda: connection.execute(statement), ddl_deadlocked)
        # Ensured, the store has <graph>_fail where the user may make it: asked again.
        PostgresStoredFunctions.ensured(graph.name)

    async def end(self) -> None:
        await self._let_go(closing=False)

    async def close(self) -> None:
        """
        Closes the pool, as `end` does, and makes no pool after: a connection asked for then raises DrivineError, where
        after `end` it would make a pool that nothing closed. A connection that read the pool just before is refused by
        the pool, which is closed, and raises DrivineError too (see _opened_pool and _connection_of).
        """
        await self._let_go(closing=True)

    async def _let_go(self, closing: bool) -> None:
        # Cleared before waiting, so a second call made meanwhile doesn't close the pool again.
        with self._making_pool:
            self._closed = self._closed or closing
            pool, self._pool = self._pool, None
        self._tables.forget()
        # A pool closed is a new one when it opens again: asked again.
        self._list_text = None
        if pool is not None:
            await pool.close()

    async def _opened_pool(self) -> Any:
        """
        The provider's pool, open. Opening an open pool does nothing: two first connections open it once. A pool that
        `end` or `close` let go of as it was opened here is closed again, and the next one asked for: psycopg's pool,
        closed before it was ever opened, opens when asked, so it would be left open with no provider to close it. One
        that was open, and was closed as it was opened again here, refuses to open: the next one is asked for too. Once
        the provider is closed, that next one is DrivineError.
        """
        pool = self._pool_of()
        try:
            await pool.open()
        except Exception:
            # One open before, let go of as it was opened again here, is closed, and psycopg won't open it again.
            if self._pool is pool:
                raise
            return await self._opened_pool()
        if self._pool is not pool:
            await pool.close()
            return await self._opened_pool()
        return pool

    async def _connection_of(self, pool: Any) -> Any:
        """
        A connection from `pool`, one `_opened_pool` gave. One asked for as the provider closes, from the pool it
        closes, raises DrivineError, as one asked for after does, not psycopg's PoolClosed.
        """
        try:
            return await pool.getconn()
        except Exception as error:
            if self._closed:
                raise closed_error(self) from error
            raise

    def _pool_of(self) -> Any:
        """
        The provider's pool, made if it has none: one, however many threads ask at once (see _making_pool). Once the
        provider is closed, it makes none, and raises DrivineError.
        """
        # Read first without the lock, which only making it needs: every connection asks, and the pool, once made, is
        # read whole (a single attribute's read is atomic). Asked again under the lock, if another thread made it.
        pool = self._pool
        if pool is not None:
            return pool
        with self._making_pool:
            if self._pool is None:
                if self._closed:
                    raise closed_error(self)
                self._pool = self._new_pool()
            return self._pool

    def _new_pool(self) -> Any:
        """A new pool, not yet open, its connections opened with the startup options: `_pool_of` makes it."""
        import psycopg_pool
        from psycopg import AsyncConnection
        from psycopg.conninfo import make_conninfo
        from psycopg.rows import dict_row

        startup = PostgresStartup(self.name, self.graph.name, self.options)

        class StartupConnection(AsyncConnection[Any]):
            """A connection opened with the startup options, or without them once refused (see PostgresStartup)."""

            @classmethod
            async def connect(cls, conninfo: str = "", **kwargs: Any) -> Any:  # pyright: ignore[reportIncompatibleMethodOverride]
                opening = super().connect
                options = startup.with_options(kwargs)
                if options is not None:
                    try:
                        return await opening(conninfo, **options)
                    except Exception as error:
                        if not startup.refused_by(error):
                            raise
                return await opening(conninfo, **startup.without(kwargs))

        conninfo = make_conninfo(
            host=self.host,
            port=self.port,
            dbname=self.database,
            user=self.user_name,
            password=self._password,
            connect_timeout=max(1, self.connection_timeout // 1000) if self.connection_timeout else None,
        )
        return psycopg_pool.AsyncConnectionPool(
            conninfo,
            connection_class=StartupConnection,
            min_size=0,
            max_size=self.pool_max,
            max_idle=self.idle_timeout / 1000 if self.idle_timeout else 600.0,
            kwargs={"autocommit": True, "row_factory": dict_row},
            open=False,
        )
