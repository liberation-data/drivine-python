from __future__ import annotations

import contextlib
import logging
import re
import threading
import time
from typing import Any

from drivine.backend.oracle.oracle_graph import DEFAULT_GRAPH, OracleGraph
from drivine.backend.sql.store_layout import stamping
from drivine.backend.store_statements import store_statements
from drivine.concurrency import sleep
from drivine.connection.connection import Connection
from drivine.connection.connection_provider import ConnectionProvider, closed_error
from drivine.connection.database_type import DatabaseType
from drivine.connection.graph_tables import GraphTables, judge
from drivine.connection.oracle.oracle_connection import OracleConnection
from drivine.manager.contention import ddl_deadlocked, when_not_contended

logger = logging.getLogger("drivine.connection")

ORACLE_MAJOR = 23
ORACLE_MINOR = 9
"""The oldest Oracle Drivine runs Cypher on, 23.9: see oracle_refusal."""


def oracle_refusal(version: Any) -> str | None:
    """
    Why Drivine runs no Cypher on the Oracle of `version`, as python-oracledb gives it (`connection.version`,
    "23.26.3.0.0"): one older than 23.9, which has no `UUID()`, the random version 4 UUID compiled Cypher's
    `randomUUID()` is (#252, as liberation-data/drivine4j#401). None for 23.9 or later, and for a version that can't be
    read: the database says what is missing when a statement needs it.
    """
    found = re.match(r"(\d+)\.(\d+)", version) if isinstance(version, str) else None
    if found is None or (int(found[1]), int(found[2])) >= (ORACLE_MAJOR, ORACLE_MINOR):
        return None
    return (
        f"Drivine needs Oracle {ORACLE_MAJOR}.{ORACLE_MINOR} or later (it uses UUID()); this database is {version}. "
        f"Upgrade, or use an Oracle Free image {ORACLE_MAJOR}.{ORACLE_MINOR} or newer. Plain SQL over this provider "
        "still runs; Cypher does not."
    )


DRAIN_GRACE = 5.0
"""
How long, in seconds, `end` and `close` wait for the connections out of the pool they let go of to come back before they
close it. python-oracledb's forced close, made while other threads still ran statements on the pool's sessions, took
those sessions from under them: a connection given back after had python-oracledb's `ValueError` ("list.remove(x): x not
in list") raised from its release, and once the interpreter crashed, a statement running on a session the close was
tearing down (#665). Waited for, the statements finish, the connections come back, and the pool closes without force; a
connection asked for meanwhile comes from the next pool, or after `close` is refused (see _acquired). A statement is
normally done in well under a second: one still running after the grace is cut short, the pool forced closed, with a
warning that says how many connections were still out. Nothing out, nothing is waited for: `end` between test suites
stays quick. A connection the caller of `end` or `close` holds itself is waited for too, the whole grace: give it back
first.
"""

DRAIN_POLL = 0.01
"""How often, in seconds, `end` and `close` look again whether the pool they let go of has its connections back."""

POOL_NOT_OPEN = "DPY-1002"
"""
python-oracledb's error of a pool closed, as a connection is given back to, or asked of, one `end` or `close` closed.
"""

POOL_HAS_BUSY_CONNECTIONS = "DPY-1005"
"""python-oracledb's refusal to close a pool, without force, that has connections out or a request waiting for one."""


def _driver_code(error: BaseException) -> str | None:
    """The code python-oracledb gives `error`, its `full_code` ("DPY-1005"); None for an error of another kind."""
    detail = error.args[0] if error.args else None
    code = getattr(detail, "full_code", None)
    return code if isinstance(code, str) else None


NO_ADAPTIVE_PLANS = "ALTER SESSION SET OPTIMIZER_ADAPTIVE_PLANS = FALSE"
"""
Run in each session the pool opens: Oracle makes no adaptive plan in it. An adaptive plan picks its joins as it runs,
and once the graph's tables had grown and shrunk without statistics, one gave no rows for a join that filters a node by
a label and a property, where the same plan, fixed, gave them all (#146, liberation-data/drivine#331). A walk's step
already asks for no adaptive plan; this covers every statement. One statement can ask for an adaptive plan again:
`/*+ OPT_PARAM('optimizer_adaptive_plans' 'true') */`.
"""


class OracleConnectionProvider(ConnectionProvider):
    """
    Connections to Oracle, from a pool of its own, through python-oracledb in thin mode (no Instant Client). The
    graph's tables are made on the first connection when they aren't there (see GraphTables), so Cypher or SQL sent
    through a persistence manager alone finds them, as an object manager's statements do.

    Drivine needs Oracle 23.9 or later. The first connection's version, read once for the pool as the tables are made,
    says whether the store runs Cypher: on an older Oracle a connection is still handed out and plain SQL runs, and
    Cypher, which needs Oracle's `UUID()`, is refused with why (see oracle_refusal).
    """

    def __init__(
        self,
        name: str,
        connect_string: str,
        user_name: str | None = None,
        password: str | None = None,
        pool_max: int = 10,
        connection_timeout: int | None = None,
        graph: str | None = None,
        sets_no_adaptive_plans: bool = True,
    ) -> None:
        """
        `connect_string` is `host:port/service`, say `localhost:1521/FREEPDB1`; `connection_timeout` is in ms.
        `sets_no_adaptive_plans` is whether each session the pool opens is set to make no adaptive plan (see
        NO_ADAPTIVE_PLANS). On by default: an adaptive plan can give a read of the graph no rows, and no error (#146).
        False leaves the plans as Oracle makes them; run the statement in each session yourself then, or tune the
        database. Each session is set to compare text as Cypher does either way (see session_statements).
        """
        self.name = name
        self.type = DatabaseType.ORACLE
        self.connect_string = connect_string
        self.user_name = user_name
        # Kept private (#503): not part of the provider's API, nor of anything that prints its attributes by name.
        self._password = password
        self.pool_max = pool_max
        self.connection_timeout = connection_timeout
        self.sets_no_adaptive_plans = sets_no_adaptive_plans
        # Refuses a name that can't name the graph's tables now, rather than at the first connection.
        self.graph = OracleGraph(graph or DEFAULT_GRAPH)
        self.graph_name = self.graph.name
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
        self._cypher_refusal: str | None = None
        """Why this store runs no Cypher, found on the first connection: see oracle_refusal. None where it runs it."""

    async def connect(self) -> Connection:
        """
        A connection, the graph's tables made first if this is the pool's first (schema statements commit on their own).
        """
        pool, connection = await self._acquired()
        try:
            await self._tables.ensure(lambda statement: self._ensure(connection, statement))
            return await self._connection(pool, connection)
        except BaseException:
            await self._give_back(pool, connection)
            raise

    async def connect_unjudged(self) -> Connection:
        """
        A connection that neither makes the graph's tables nor judges its store layout, as `connect` does first: what a
        store layout migration runs on, as the graph it migrates is one `connect` refuses (see StoreLayoutMigration).
        """
        pool, connection = await self._acquired()
        try:
            self._check_version(connection)
            return await self._connection(pool, connection)
        except BaseException:
            await self._give_back(pool, connection)
            raise

    async def prepare_unjudged(self, connection: Connection) -> None:
        """
        Makes the graph's tables on `connection`, one of `connect_unjudged`'s, as a first connection makes them,
        without the layout's verdict: a store layout migration's `prepare`.
        """
        assert isinstance(connection, OracleConnection)
        statement = self.graph.ensuring
        await when_not_contended(lambda: self._run(connection.connection, statement), ddl_deadlocked)
        self.graph.ensured()

    def stamp_statement(self) -> tuple[str, dict[str, Any]]:
        """
        The stamp's `assign_if_absent` of this layout, and what it binds: a new id and this moment, as a first
        connection stamps a graph (see store_layout.stamping). A store layout migration's `assignStamp`.
        """
        stamp = stamping("oracle", self.graph.name)
        return stamp.statement, dict(stamp.parameters)

    async def _connection(self, pool: Any, connection: Any) -> OracleConnection:
        """The pool's `connection` as Drivine's, named by its session's id."""
        cursor = connection.cursor()
        try:
            await cursor.execute("SELECT SYS_CONTEXT('USERENV', 'SID') FROM dual")
            row = await cursor.fetchone()
        finally:
            # Closed however the query ends, as `OracleConnection.query` closes its own (drivine-python#695).
            cursor.close()

        async def give_back(it: Any) -> None:
            await self._give_back(pool, it)

        return OracleConnection(
            connection,
            give_back,
            f"oracle.{row[0] if row else '?'}",
            self.graph.name,
            f"{self.connect_string}|{self.user_name or ''}",
            self._cypher_refusal,
        )

    async def end(self) -> None:
        await self._let_go(closing=False)

    async def close(self) -> None:
        """
        Closes the pool, as `end` does, and makes no pool after: a connection asked for then raises DrivineError, where
        after `end` it would make a pool that nothing closed. A connection that read the pool just before is refused by
        the pool, which is closed, and raises DrivineError too (see _acquired).
        """
        await self._let_go(closing=True)

    async def _let_go(self, closing: bool) -> None:
        # Cleared before waiting, so a second call made meanwhile doesn't close the pool again, and no connection is
        # asked of it after.
        with self._making_pool:
            self._closed = self._closed or closing
            pool, self._pool = self._pool, None
        self._tables.forget()
        if pool is not None:
            await self._drain(pool)

    async def _drain(self, pool: Any) -> None:
        """
        Closes `pool`, one `_let_go` let go of, once the connections out of it are back: without force, as soon as none
        is out, and forced, with a warning, if some are still out after DRAIN_GRACE. A connection taken from it in the
        meantime, by a thread that read the pool just before it was let go of, is waited for too. A wait cut short, the
        task cancelled or the thread interrupted, closes the pool by force before it raises: the provider has let go of
        it, and nothing else would close it.
        """
        deadline = time.monotonic() + DRAIN_GRACE
        try:
            while True:
                if pool.busy == 0:
                    try:
                        await pool.close(force=False)
                        return
                    except Exception as error:
                        # A connection was taken, or is being waited for, since: waited for, as the rest are.
                        if _driver_code(error) != POOL_HAS_BUSY_CONNECTIONS:
                            raise
                if time.monotonic() >= deadline:
                    break
                await sleep(DRAIN_POLL)
        except BaseException:
            with contextlib.suppress(Exception):
                await pool.close(force=True)
            raise
        logger.warning(
            "ORACLE database '%s': %d connection(s) still out of the pool %.1f s after it was let go of; closing it "
            "by force, which ends the statements they run.",
            self.name,
            pool.busy,
            DRAIN_GRACE,
        )
        await pool.close(force=True)

    async def _give_back(self, pool: Any, connection: Any) -> None:
        """
        Gives `connection` back to `pool`, the one it came from. One given back to a pool that `end` or `close` let go
        of and has closed, by force where its grace ran out, is refused by python-oracledb, closed (DPY-1002), or,
        given back as the close took its session, with a bare `ValueError` (#665): the pool closed its session, and
        there is nothing left to give back. It is closed here, quietly, rather than the error raised from a query that
        had its answer. A release that fails for another reason, or to a pool still the provider's, raises.
        """
        try:
            await pool.release(connection)
        except Exception as error:
            let_go = self._pool is not pool
            if not let_go or not (isinstance(error, ValueError) or _driver_code(error) == POOL_NOT_OPEN):
                raise
            logger.debug(
                "Oracle connection given back to a pool of '%s' already closed; closing it instead.",
                self.name,
                exc_info=True,
            )
            with contextlib.suppress(Exception):
                await connection.close()

    async def _ensure(self, connection: Any, statement: str) -> None:
        """
        Runs `statement`, the graph's `ensuring`, and has every session asked again whether it may call the graph's
        functions (see OracleStoredFunctions), as the block makes them where they were missing. First it reads the
        database's version, which the driver found as it connected and which needs no grant (see oracle_refusal), and
        judges the graph's store layout (see graph_tables.judge): a graph this version doesn't read is refused with
        StoreLayoutError before anything is made in it.

        A block turned away by a deadlock with another session, as when the DDL of one pool's first connection and other
        pools' first writes each wait on the other's lock on the node table (ORA-04020), is run again after a pause (see
        ddl_deadlocked): what the block made before it was turned away stays, and the block makes the rest, or finds the
        store another session finished meanwhile and does nothing (#287, liberation-data/drivine#454). One whose lock
        stayed busy (ORA-00054) is not: it has been tried again inside the block for 30 seconds already.
        """
        self._check_version(connection)
        graph = self.graph
        await judge("oracle", graph.name, graph.tables_made, OracleConnection(connection, None, "", graph.name))
        await when_not_contended(lambda: self._run(connection, statement), ddl_deadlocked)
        self.graph.ensured()

    def _check_version(self, connection: Any) -> None:
        """Finds whether the Oracle behind `connection` is too old for Cypher, and warns if so."""
        try:
            self._cypher_refusal = oracle_refusal(connection.version)
        except Exception:
            logger.debug("Could not read the version of Oracle database '%s'.", self.name, exc_info=True)
            self._cypher_refusal = None
        if self._cypher_refusal:
            logger.warning("ORACLE database '%s': %s", self.name, self._cypher_refusal)

    async def _run(self, connection: Any, statement: str) -> None:
        cursor = connection.cursor()
        try:
            await cursor.execute(statement)
        finally:
            cursor.close()

    def session_statements(self) -> list[str]:
        """
        What each session the pool opens runs once, before any other statement. First the session the shared module
        states (its `storeStatements` answer `session`, drivine-cypher-spec#372): compiled Cypher compares, sorts,
        groups and finds text in the order the session's `NLS_COMP` and `NLS_SORT` give, and a database or a logon that
        set a linguistic sort, such as `BINARY_CI`, would have `'B' < 'a'` false and `'a' = 'A'` true, with no error.
        The module's statements set them back to code-point order, as Cypher compares text (#566). Then, unless the
        application asked otherwise, NO_ADAPTIVE_PLANS.
        """
        module = store_statements("oracle", self.graph.name).session or []
        return [*module, *([NO_ADAPTIVE_PLANS] if self.sets_no_adaptive_plans else [])]

    async def _acquired(self) -> tuple[Any, Any]:
        """
        The provider's pool, and a connection from it. One asked of a pool that `end` or `close` let go of and closed
        as it asked, refused by the pool (DPY-1002), is asked again: of the next pool after `end`, and after `close`
        refused with DrivineError, as one asked for after is, not python-oracledb's error of a closed pool. Asked again
        only for a pool let go of, so each try needs another `end`. Any other error of one asked for as the provider
        closes is DrivineError too.
        """
        pool = self._pool_of()
        try:
            return pool, await pool.acquire()
        except Exception as error:
            if self._pool is not pool and _driver_code(error) == POOL_NOT_OPEN:
                return await self._acquired()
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
        """A new pool, of sessions each set as session_statements says: `_pool_of` makes it, under its lock."""
        import oracledb

        pool: Any = None

        statements = self.session_statements()

        async def set_up(connection: Any, _requested_tag: str | None) -> None:
            """
            Sets a session the pool opens, before any other statement runs in it: see session_statements. One that
            can't be set is dropped from the pool and its error raised from `acquire`, rather than given out unset:
            python-oracledb keeps a session whose callback failed counted as out, and an async pool at its size
            then waits for it for ever (oracle/python-oracledb#626).
            """
            try:
                for statement in statements:
                    await self._run(connection, statement)
            except BaseException:
                with contextlib.suppress(Exception):
                    await pool.drop(connection)
                raise

        pool = oracledb.create_pool_async(
            user=self.user_name,
            password=self._password,
            dsn=self.connect_string,
            min=0,
            max=self.pool_max,
            tcp_connect_timeout=self.connection_timeout / 1000 if self.connection_timeout else None,
            session_callback=set_up if statements else None,
        )
        return pool
