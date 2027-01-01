# apsw's stubs type a bytes value as collections.abc.Buffer, which Python 3.11 lacks: what they give is partly unknown.
# pyright: reportUnknownMemberType=false, reportUnknownArgumentType=false, reportUnknownVariableType=false
"""
One apsw connection to a SQLite file as Drivine opens it, and the calls on it that block: the async and sync connections
both run them on the session's own thread (see concurrency.blocking and SqliteSession.thread).
"""

from __future__ import annotations

import itertools
import logging
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from datetime import time as clock_time
from decimal import Decimal
from enum import Enum
from typing import Any, NoReturn, TypeVar
from uuid import UUID

import apsw

from drivine.backend.sql import value_layout
from drivine.backend.sql.sql_json import storable, to_json
from drivine.backend.sqlite import sqlite_functions
from drivine.backend.sqlite.sqlite_contention import locked
from drivine.backend.sqlite.sqlite_cypher_values import NAN_TEXT, with_nan
from drivine.backend.sqlite.sqlite_graph import JSON_ROWS, SqliteGraph
from drivine.drivine_error import DrivineError

logger = logging.getLogger("drivine.connection")

T = TypeVar("T")

MINIMUM_VERSION = (3, 53, 2)
"""
The oldest SQLite Drivine keeps a graph in: the first to write a float as text to 17 significant digits by default,
not 15 (apsw's 3.53.0 and 3.53.1 still write 15), as compiled Cypher needs to give the floats a graph engine gives,
each value being JSON text there. An older one also refuses a subquery in `json_each` that groups by a column of the
row it is in, which a `CALL { … }` that aggregates may compile to (#376). apsw's wheels bundle a later one. It is past
the floor of a full-text index's FTS5 table too, whose rows are deleted by `rowid` (`contentless_delete`, SQLite 3.43,
liberation-data/drivine-cypher-spec#834).
"""

DEFAULT_BUSY_TIMEOUT = 30_000
"""How long a connection waits for a locked file, in ms: long enough for any one save to finish."""

SEARCH_SAVEPOINT = "drivine_fts_search"
"""The savepoint a search that reads an index's table runs under in a caller's transaction (see searched)."""

CATCH_UP_SAVEPOINT = "drivine_fts_catch_up"
"""The savepoint a search index's catch-up runs under, so one turned away is undone (see SqliteSession.searched)."""

LOCK_WARNING_SECONDS = 5.0
"""How long a transaction may hold the file's write lock before its end is logged as a warning."""

_POSITIONAL = re.compile(r"\$(\d+)(?![0-9])")

_NO_STATEMENT = re.compile(r"(?:\s|--[^\n]*+|/\*(?:[^*]|\*(?!/))*+(?:\*/|\Z)|;)*+")
"""What may follow a statement and holds none: blanks, comments and semicolons, as `sqlite3` let one end with."""


_floors_raised: set[tuple[str, str]] = set()
"""
The stores whose write floor this process has raised, each by its file and graph (drivine-cypher-spec#255): raised once
the transaction that raised it committed, so each is raised once in each process, and never counted where a rollback
undid it. A store in memory, which no other connection reads, is kept on its session alone (see
SqliteSession._floor_key).
"""

_floors_raising = threading.Lock()


def sqlite_version() -> tuple[int, ...]:
    """The version of the SQLite apsw runs."""
    return tuple(int(it) for it in apsw.sqlite_lib_version().split(".")[:3])


def _check_version() -> None:
    """Refuses a SQLite older than MINIMUM_VERSION, as an apsw built against an older SQLite of the system runs."""
    if sqlite_version() < MINIMUM_VERSION:
        raise DrivineError(
            f"Drivine keeps a graph in SQLite 3.53.2 or later, and apsw runs SQLite {apsw.sqlite_lib_version()}. "
            'Install apsw\'s wheel, which bundles a later one: pip install "drivine[sqlite]".'
        )


class Rows:
    """
    A statement's cursor, with the names of its columns, as apsw tells them while it runs: they are read as it begins,
    as apsw tells none once its last row is read. A statement that gave no row has none.
    """

    def __init__(self, cursor: apsw.Cursor) -> None:
        self.cursor = cursor
        try:
            self.names: list[str] = [it[0] for it in cursor.get_description()]
        except apsw.ExecutionCompleteError:
            self.names = []

    def close(self) -> None:
        self.cursor.close()


class SqliteSession:
    """
    A connection to the SQLite file at `path`, opened as Drivine's statements want it, with the functions they call
    registered on it (see sqlite_functions):

    - The journal is a write-ahead log, so readers do not wait for the writer, nor the writer for them.
    - Foreign keys are enforced, so a node's relationships go with it.
    - A connection that finds the file locked waits for it, up to `busy_timeout` ms, before it gives up.
    - A transaction takes the write lock as it begins (`BEGIN IMMEDIATE`), so one that reads and then writes is not
      turned away for what another wrote in between: two such transactions wait their turn.
    - The log is synced at a checkpoint and not at each commit, as is safe with a write-ahead log: a commit may be lost
      to a power cut, and the file is never left corrupt.

    Outside a transaction each statement commits as it runs. The session's account of its transaction is SQLite's own:
    after each statement, begin, commit and rollback, whatever its outcome, apsw is asked whether SQLite is in a
    transaction (see `_synced`). A transaction SQLite rolls back itself, as it does on a full disk, an I/O error, an
    interrupted statement or a trigger's `RAISE(ROLLBACK, …)`, is over: each statement after it, and the commit, is
    refused until it is rolled back (see `_refuse_ended`). Run on, they would each be committed at once, in autocommit,
    and the rollback would undo none of them (liberation-data/drivine-python#689). It is used by one caller at a time.
    Both APIs run each call on `thread`, the connection's own, started with SESSION_STACK, so a regular expression is
    answered as deep whichever thread asks. In the async API, a connection that waits for the file's lock keeps only its
    own thread waiting, never one the connection holding the lock needs to finish, and a call made after one whose
    caller was cancelled runs once that one has ended, never beside it.
    """

    def __init__(self, path: str, busy_timeout: int = DEFAULT_BUSY_TIMEOUT) -> None:
        _check_version()
        try:
            # apsw opens no transaction of its own: outside BEGIN … COMMIT each statement commits as it runs.
            self.connection = apsw.Connection(path)
        except apsw.Error as error:
            # SQLite's message, as for a folder that is not there, does not name the file.
            raise DrivineError(f"Could not open the SQLite file '{path}': {error}.") from error
        try:
            self.busy_timeout = int(busy_timeout)
            self.connection.set_busy_timeout(self.busy_timeout)
            deadline = time.monotonic() + busy_timeout / 1000
            for pragma in ("journal_mode = WAL", "foreign_keys = ON", "synchronous = NORMAL"):
                while True:
                    try:
                        self.connection.execute(f"PRAGMA {pragma}").close()
                        break
                    except apsw.Error as error:
                        # A connection opened as another closes, or recovers the log, is turned away at once, without
                        # SQLite's wait: it tries again, as long as it waits for a locked file.
                        if not locked(error) or time.monotonic() >= deadline:
                            raise
                        time.sleep(0.005)
            sqlite_functions.register(self.connection)
            # Started last, so a connection that fails to open leaves no thread running.
            self.thread = _session_thread()
        except BaseException:
            self.connection.close()
            raise
        self._started: float | None = None
        """When the open transaction began, or None where SQLite is in none, as it last told it (see `_synced`)."""
        self._ended_by: BaseException | None = None
        """The failure of the open transaction's statement that SQLite rolled the transaction back for, if it did."""
        self._floors_pending: set[tuple[str, str]] = set()
        """The stores whose write floor the open transaction raised: counted raised only once it commits."""
        self._floors_here: set[tuple[str, str]] = set()
        """A store in memory's floors raised, where the file is the session's own (see `_floor_key`)."""

    @property
    def in_transaction(self) -> bool:
        """Whether a transaction is open on the session, as SQLite last told it (see `_synced`)."""
        return self._started is not None

    @property
    def left_open(self) -> bool:
        """Whether SQLite is in a transaction on the session now: one given back so is closed, never pooled."""
        return bool(self.connection.in_transaction)

    def query(self, statement: str, parameters: Mapping[str, Any] | Sequence[Any]) -> list[dict[str, Any]]:
        """The rows the statement gives, each a dict of its columns: see `rows`."""
        found = self.execute(statement, parameters)
        try:
            return rows(statement, found, self._guarded(found.cursor.fetchall))
        finally:
            found.close()

    def query_writing(
        self, statement: str, parameters: Mapping[str, Any] | Sequence[Any], floor: str | None = None
    ) -> list[dict[str, Any]]:
        """`query` of a statement that writes, in a transaction of its own where none is open: see `writing`."""
        return self.writing(lambda: self.query(statement, parameters), floor)

    def execute_writing(
        self, statement: str, parameters: Mapping[str, Any] | Sequence[Any], floor: str | None = None
    ) -> Rows:
        """`execute` of a statement that writes, in a transaction of its own where none is open: see `writing`."""
        return self.writing(lambda: self.execute(statement, parameters), floor)

    def writing(self, run: Callable[[], T], floor: str | None = None) -> T:
        """
        What `run` gives, in a transaction of its own where none is open, which takes the write lock as it begins: a
        statement that reads, then writes within it, as compiled Cypher's `drivine_cypher` does, would otherwise be
        turned away at once where another connection wrote after it began to read, without waiting for the lock. With
        `floor`, a graph's name, the graph's write floor is raised first, in the same transaction (see `raise_floor`).
        """
        self._refuse_ended()
        if self.in_transaction:
            if floor is not None:
                self.raise_floor(floor)
            return run()
        self.begin()
        try:
            if floor is not None:
                self.raise_floor(floor)
            done = run()
            self.commit()
        except BaseException:
            self.rollback()
            raise
        return done

    def searched(
        self,
        statement: str,
        parameters: Mapping[str, Any] | Sequence[Any],
        behind: str,
        catch_up: Sequence[str],
        without: Callable[[], tuple[str, Any]],
    ) -> list[dict[str, Any]]:
        """
        The rows of a search that reads its index's table, a full-text index's FTS5 table or a vector index's side table
        of packed embeddings, the table caught up first, as the shared module's plan asks
        (liberation-data/drivine-cypher-spec#834): `behind`, a read, says whether the node table's
        triggers have queued a node the table doesn't hold yet, and only then is `catch_up` run, then the search. A
        statement that writes takes the file's write lock even where it writes nothing, so a catch-up run before every
        search would make each search wait on every writer.

        All three read one snapshot of the file: they run in a transaction of the search's own, begun deferred before
        `behind` is read, or, within a caller's transaction, under a savepoint of the search's own. Run apart, `behind`
        and the search could read two states: a write that changes nothing a search reads, landing between them, has a
        trigger take its node out of the index's table (and, of an FTS5 table, move the label's figures), and the search
        would miss a node the write never changed. So a node written after `behind` read the file isn't found by this
        search, nor half read; the next one finds it.

        The catch-up asks for the write lock without waiting for it (a busy timeout of 0 for the catch-up alone,
        restored after), under a savepoint of its own. Where it can't write, as the file is read-only to this connection
        (SQLITE_READONLY) or locked by another (SQLITE_BUSY, SQLITE_LOCKED), or another connection wrote after the
        snapshot began (SQLITE_BUSY_SNAPSHOT), the savepoint is rolled back and `without()`'s statement and values are
        run in its place, in the same snapshot: a full-text search planned with no FTS5 table, which reads no part of
        the index, or a vector search as it is, which reads each node queued since by its JSON; slower and never stale.
        A caller's transaction goes on as it was. Where SQLite itself ended the transaction as the catch-up failed so,
        the search's own transaction is begun again and `without()` read in it, consistent in any one snapshot, a later
        one here; a caller's transaction that SQLite ended is gone, and the failure is raised, so as not to hide that.
        Any other failure rolls the search's own transaction or savepoint back, and is raised.
        """
        self._refuse_ended()
        own = not self.in_transaction
        if own:
            self._guarded(lambda: self.connection.execute("BEGIN DEFERRED").close())
        else:
            self.connection.execute(f"SAVEPOINT {SEARCH_SAVEPOINT}").close()
        try:
            found = self._searched_in_one_snapshot(statement, parameters, behind, catch_up, without, own)
            # Ended within the try: a COMMIT SQLite refuses, as for a deferred foreign key, leaves the transaction open.
            if own:
                self.commit()
            else:
                self.connection.execute(f"RELEASE {SEARCH_SAVEPOINT}").close()
        except BaseException as error:
            # A failure SQLite rolled the caller's transaction back for is kept, and the rest of it refused.
            self._synced(error)
            if own:
                self.rollback()
            elif self.connection.in_transaction:
                # A failure SQLite rolls the whole transaction back for, as a full disk, leaves no savepoint.
                self._undone(SEARCH_SAVEPOINT)
            raise
        return found

    def _searched_in_one_snapshot(
        self,
        statement: str,
        parameters: Mapping[str, Any] | Sequence[Any],
        behind: str,
        catch_up: Sequence[str],
        without: Callable[[], tuple[str, Any]],
        own: bool,
    ) -> list[dict[str, Any]]:
        """`searched`'s check, catch-up and search, in the transaction or savepoint it opened, its `own` or not."""
        if not self._first_value(behind):
            return self.query(statement, parameters)
        try:
            self._caught_up(catch_up)
        except apsw.Error as error:
            if not (isinstance(error, apsw.ReadOnlyError) or locked(error)):
                raise
            if not self.connection.in_transaction:
                if not own:
                    raise
                # SQLite ended the search's own transaction: `without()` reads in a new one, which `searched` commits.
                self._ended_by = None
                self._guarded(lambda: self.connection.execute("BEGIN DEFERRED").close())
            logger.debug("A search index's catch-up couldn't write (%s); the search runs without it.", error)
            replanned, values = without()
            return self.query(replanned, values)
        return self.query(statement, parameters)

    def _caught_up(self, catch_up: Sequence[str]) -> None:
        """
        `catch_up` run under a savepoint of its own, taking the write lock without waiting for it: undone, and raised,
        where a statement fails. The busy timeout is the connection's own again however it ends.
        """
        self.connection.execute(f"SAVEPOINT {CATCH_UP_SAVEPOINT}").close()
        try:
            self.connection.set_busy_timeout(0)
            try:
                for it in catch_up:
                    self.execute(it, {}).close()
            finally:
                self.connection.set_busy_timeout(self.busy_timeout)
        except BaseException:
            if self.connection.in_transaction:
                self._undone(CATCH_UP_SAVEPOINT)
            raise
        self.connection.execute(f"RELEASE {CATCH_UP_SAVEPOINT}").close()

    def _undone(self, savepoint: str) -> None:
        """What was done since `savepoint` began undone, and the savepoint ended: the transaction it is in goes on."""
        self.connection.execute(f"ROLLBACK TO {savepoint}").close()
        self.connection.execute(f"RELEASE {savepoint}").close()

    def raise_floor(self, graph: str) -> None:
        """
        Raises the write floor of the graph `graph`'s store, in the open transaction, before a statement or a save that
        may write a moment in a time zone by name, which an earlier Drivine would write back at its offset alone, its
        zone lost (drivine-cypher-spec#255): the module's `raiseFloor`, which makes a trigger on each update of the
        graph's tables call the write level's function, `drivine_writes_1`, which the module's extension registers on
        this connection and an earlier Drivine's doesn't, so that one's updates are refused and its reads, inserts and
        deletes go on. Each statement is safe to run again, so it is run once for each store in the process: not again
        once a transaction that raised it committed, and again after one rolled back, which left no floor. Within the
        transaction that raises it, it runs before each such statement, as a ROLLBACK TO a savepoint may have undone it.
        """
        key = self._floor_key(graph)
        # Not skipped for a floor pending in this transaction: a ROLLBACK TO a savepoint may have undone it.
        if self._floor_raised(key):
            return
        from drivine.backend.store_statements import store_statements

        statements = store_statements("sqlite", graph).raise_floor
        if statements is None:
            raise DrivineError(
                "The shared module wrote no statements that raise a SQLite store's write floor: "
                "drivine-cypher-compiler is older than the one this Drivine is built on (drivine-cypher-spec#255)."
            )
        for it in statements:
            self.execute(it, {}).close()
        self._floors_pending.add(key)

    def _floor_key(self, graph: str) -> tuple[str, str]:
        """The store by its file and graph: a file in memory, named by none, is the session's own."""
        return self.connection.filename, graph

    def _floor_raised(self, key: tuple[str, str]) -> bool:
        if not key[0]:
            return key in self._floors_here
        with _floors_raising:
            return key in _floors_raised

    def _floors_committed(self, keys: set[tuple[str, str]]) -> None:
        """The floors a committed transaction raised, counted raised for the process (see `raise_floor`)."""
        self._floors_here.update(it for it in keys if not it[0])
        with _floors_raising:
            _floors_raised.update(it for it in keys if it[0])

    def execute(self, statement: str, parameters: Mapping[str, Any] | Sequence[Any]) -> Rows:
        """
        Runs the statement with its values bound (see `bindable`), and gives its rows to read. A failure inside a
        function Drivine registered is raised as itself, as apsw raises it. A text of more than one statement is
        refused before any runs (see `_one_statement`).
        """
        sql, values = bindable(statement, parameters)
        cursor = self.connection.cursor()
        cursor.exec_trace = _one_statement(sql)
        try:
            return Rows(self._guarded(lambda: cursor.execute(sql, values)))
        except apsw.SQLError as error:
            _refuse_below_floor(error)
            raise

    def fetch(self, statement: str, found: Rows, count: int) -> list[dict[str, Any]]:
        """The next `count` rows at most."""
        return rows(statement, found, self._guarded(lambda: list(itertools.islice(found.cursor, count))))

    def begin(self) -> None:
        """
        Opens a transaction, the file's write lock taken, waiting for it up to the busy timeout. Refused where SQLite
        rolled the last one back itself, until that is rolled back.
        """
        self._guarded(lambda: self.connection.execute("BEGIN IMMEDIATE").close())

    def commit(self) -> None:
        """
        Commits the open transaction: refused where SQLite rolled it back itself, which only a rollback ends. One SQLite
        refuses to commit with the transaction still open, as it does one breaking a deferred foreign key, is left open,
        for the caller to roll back. A write floor the transaction raised is counted raised once it has committed, and
        is raised again just before, as a ROLLBACK TO a savepoint may have undone it after the transaction's last
        statement that raised it.
        """
        raised = self._floors_pending
        for _, graph in sorted(raised):
            self.raise_floor(graph)
        self._guarded(lambda: self.connection.execute("COMMIT").close())
        if not self.connection.in_transaction:
            self._floors_committed(raised)

    def rollback(self) -> None:
        """
        Rolls the open transaction back. One SQLite already rolled back, as it does on a full disk or an interrupted
        statement, is over: the failure that ended it was given by the statement that failed, and this ends it here
        too. A `ROLLBACK` that fails otherwise is raised, "no transaction is active" too, while a transaction is open:
        something ended it that no statement of this session's told it of. Outside one, as after a commit that ended
        it, there is nothing open to roll back.
        """
        ended, self._ended_by = self._ended_by is not None, None
        try:
            if not ended or self.connection.in_transaction:
                self.connection.execute("ROLLBACK").close()
        except apsw.Error as error:
            if self._started is not None or "no transaction is active" not in str(error):
                raise
        finally:
            # A rollback that failed with SQLite still in the transaction leaves it open, for release to end.
            self._synced()

    def released(self) -> None:
        """
        Ends what the session holds as it is given back: a transaction SQLite still has open, as one whose work, commit
        or rollback failed may leave it, is rolled back, so the file's lock goes with it. Where that fails, SQLite is
        still in it, and the session is closed rather than pooled (see `left_open`).
        """
        self._ended_by = None
        if self.connection.in_transaction:
            try:
                self.connection.execute("ROLLBACK").close()
            except apsw.Error as error:
                logger.warning("Rolling back a SQLite transaction as its connection was released failed: %s", error)
        self._synced()

    def _guarded(self, run: Callable[[], T]) -> T:
        """
        What `run` gives, refused where SQLite has rolled the open transaction back itself, with the session's account
        of its transaction brought into step with SQLite's after it, whatever its outcome (see `_synced`). Where it
        fails in a transaction and SQLite is in none, SQLite rolled the transaction back for the failure, which is kept,
        and each statement after it, and the commit, is refused until it is rolled back. One that succeeds and leaves
        SQLite in a transaction, or out of one, as the user's own `BEGIN` or `COMMIT` does, is taken as it is.
        """
        self._refuse_ended()
        try:
            done = run()
        except BaseException as error:
            self._synced(error)
            raise
        self._synced()
        return done

    def _synced(self, failure: BaseException | None = None) -> None:
        """
        Brings the session's account of its transaction into step with SQLite's own, as apsw tells it. Where SQLite is
        in a transaction, the session is; where it is in none, the transaction the session had open has ended, and its
        long hold of the write lock is logged. A `failure` that ended it, as SQLite rolls a transaction back itself for
        a full disk, is kept, and the rest of the unit of work refused (see `_refuse_ended`).
        """
        if self.connection.in_transaction:
            if self._started is None:
                self._started = time.monotonic()
            return
        # Whatever ended the transaction, a floor it raised is counted only by a commit (see `commit`).
        self._floors_pending = set()
        if self._started is not None and failure is not None:
            self._ended_by = failure
        self._ended()

    def _refuse_ended(self) -> None:
        """Refuses a statement, or the commit, of a transaction SQLite rolled back itself, naming why it did."""
        if self._ended_by is not None:
            raise DrivineError(
                "The SQLite transaction was rolled back by SQLite when a statement of it failed "
                f"({self._ended_by}), so nothing it wrote is kept. Roll it back to end it, and run the unit of work "
                "again."
            ) from self._ended_by

    def ensure(self, graph: SqliteGraph) -> None:
        """
        Makes the graph's tables where they are not all there, each statement on its own: a user who may only read the
        file is refused a `CREATE … IF NOT EXISTS` even over a table that is there, so the store is looked for first
        (see SqliteGraph.ensure). A file an earlier Drivine made, whose ids could be reused, is refused with
        ReusedIdsError, and a graph whose store layout this version doesn't read with StoreLayoutError.
        """
        graph.ensure(self._first_value, self.query)

    def _first_value(self, statement: str) -> Any:
        """The first value of the statement's first row; None where it gives none."""
        cursor = self.connection.execute(statement)
        try:
            row = cursor.fetchone()
        finally:
            cursor.close()
        return None if row is None else row[0]

    def close(self) -> None:
        self.connection.close()
        self.thread.shutdown(wait=False)

    def _ended(self) -> None:
        """
        The transaction is over: one that held the write lock past LOCK_WARNING_SECONDS is logged, as every other
        writer to the file waited for it.
        """
        started, self._started = self._started, None
        if started is None:
            return
        held = time.monotonic() - started
        if held > LOCK_WARNING_SECONDS:
            logger.warning(
                "A SQLite transaction held the file's write lock for %d ms: no other writer can write while one is "
                "held.",
                held * 1000,
            )


def _refuse_below_floor(error: apsw.SQLError) -> None:
    """
    Refuses, naming why, an update SQLite turned away as the store's write floor is above the write level this Drivine
    writes at: a later Drivine wrote a value this one would write back with part of it lost, and raised the floor to
    a level whose function this one doesn't register, which the floor's trigger calls (drivine-cypher-spec#255). SQLite
    raises no code of its own for it, so it is told by its message alone, the module's (its gate's `version` refusal);
    any other error is left as it is.
    """
    if "no such function" not in str(error):
        return
    from drivine.backend.sql.sql_graph import DEFAULT_GRAPH
    from drivine.backend.store_statements import store_statements

    gate = store_statements("sqlite", DEFAULT_GRAPH).gate
    refusal = gate.sqlite_floor_refusal if gate is not None else None
    if gate is None or refusal is None or refusal not in str(error):
        return
    raise DrivineError(
        "The SQLite store's write floor is above the write level this Drivine writes at "
        f"({gate.declaration.get('writes')}): a later Drivine wrote a value this one would write back with part of it "
        "lost, so the store refuses this one's updates, and its reads, inserts and deletes go on. Upgrade Drivine to "
        "update it."
    ) from error


def _one_statement(statement: str) -> Callable[[apsw.Cursor, str, Any], bool]:
    """
    A trace for apsw to call as it runs each statement of `statement`, which refuses it before its first runs where it
    holds another: apsw runs each in turn, where `sqlite3` refused them, so a text given as one statement runs as one.
    """
    first = [True]

    def trace(_cursor: apsw.Cursor, sql: str, _bindings: Any) -> bool:
        if first:
            first.clear()
            if _NO_STATEMENT.fullmatch(statement[len(sql) :]) is None:
                raise DrivineError(
                    "SQLite runs one statement at a time, and this one holds another after its first: send each on "
                    "its own."
                )
        return True

    return trace


class _Values(dict[str, Any]):
    """A statement's named values, as apsw looks each up: one it has and isn't given is refused by its name."""

    def __missing__(self, name: str) -> NoReturn:
        raise DrivineError(f"The statement has a parameter ${name}, and no value is bound to it.")


def bindable(statement: str, parameters: Mapping[str, Any] | Sequence[Any]) -> tuple[str, Any]:
    """
    The statement and its values as apsw binds them. SQLite reads `$name` itself, so a statement's named values
    are bound by name, and one not given is refused by its name; each positional `$1` becomes SQLite's `?1`. A map or
    a list is bound as its JSON text, as Drivine's statements take one; a date as ISO 8601 text, an Enum as its value,
    and so on, as a save writes them (see storable).
    """
    if isinstance(parameters, Mapping):
        return statement, _Values({str(key): _value(value) for key, value in parameters.items()})
    if not parameters:
        return statement, ()
    return _POSITIONAL.sub(lambda it: f"?{it.group(1)}", statement), tuple(_value(it) for it in parameters)


def _value(value: Any) -> Any:
    if isinstance(value, (dict, list, tuple, set, frozenset)):
        return to_json(value)
    if isinstance(value, (datetime, date, clock_time, Enum, Decimal)):
        return storable(value)
    if isinstance(value, UUID):
        return str(value)
    return value


def rows(statement: str, found: Rows, fetched: list[Any]) -> list[dict[str, Any]]:
    """
    The rows as dicts of their columns. Where the statement opens with JSON_ROWS, each text value is JSON, which is
    read: SQLite has no JSON type for a column to say so. NaN, which SQLite's JSON holds as the map NAN_TEXT, is read as
    NaN where a value's text holds it, in a list or a map too (see json_value); an infinity, `9e999`, reads as one.
    """
    if not fetched:
        return []
    names = found.names
    documents = statement.lstrip().startswith(JSON_ROWS)
    return [
        {
            name: (json_value(value) if documents and isinstance(value, str) else value)
            for name, value in zip(names, row, strict=True)
        }
        for row in fetched
    ]


SESSION_STACK = 64 * 1024 * 1024
"""
The stack a session's own thread is started with: SQLite's functions, the shared module's among them, run on it, and
its regular expressions take a frame for each repeat of a group, so the depth a pattern is answered to is the thread's
stack's (drivine-cypher-spec#353). On 8 MB, Linux's default, a group repeated about 10,000 times is answered and 20,000
refused; on macOS's 512 KB for a thread past the main one, 500 and 1,000. 64 MB is only address space until it is used.
"""

_starting = threading.Lock()


def _session_thread() -> ThreadPoolExecutor:
    """
    A session's thread, started now with SESSION_STACK. Python sets the stack of the threads it starts next for the
    whole process, so it is set only while this one starts, under a lock, and set back after (a thread another caller
    starts in that moment gets it too: address space only); where the platform takes no such size, the thread starts
    with its default.
    """
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="drivine-sqlite")
    with _starting:
        try:
            previous = threading.stack_size(SESSION_STACK)
        except (ValueError, RuntimeError):
            previous = None
        try:
            executor.submit(lambda: None).result()
        finally:
            if previous is not None:
                threading.stack_size(previous)
    return executor


def json_value(text: str) -> Any:
    """
    The JSON text as the value it is in the store layout, with each map in it that is exactly NAN_TEXT NaN, as
    drivine4j's `JdbcResultMapper.sqliteRows` reads it: a statement given no NaN can still work one out, as `∞ + -∞`.
    A text value that holds those characters holds each quote escaped, so only a map holds them: the look is a cheap
    pass over a value that holds no NaN, which most do, and with_nan takes only the exact map.
    """
    # In the store layout (see value_layout): each tag read as its text and each escaped key unescaped, SQLite's own
    # NaN read first, so a user's map with its key, which the layout holds escaped, stays the map it is.
    return value_layout.read_after(text, with_nan) if NAN_TEXT in text else value_layout.read(text)
