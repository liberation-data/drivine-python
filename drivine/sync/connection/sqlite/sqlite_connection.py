# Written by scripts/unasync.py from drivine/connection/sqlite/sqlite_connection.py:
# change that, and run the script again.
from __future__ import annotations

import copy
import dataclasses
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any, TypeVar, cast

from drivine.backend.graph_statement import FullTextCatchUp
from drivine.backend.sql.sql_graph import DEFAULT_GRAPH
from drivine.backend.sqlite.sqlite_graph import CYPHER, JSON_ROWS
from drivine.connection.postgres.postgres_result_mapper import PostgresResultMapper
from drivine.connection.sqlite.sqlite_session import SqliteSession
from drivine.cursor.cursor_specification import CursorSpecification
from drivine.cypher.cypher_specification import RESULT, cypher_compiled
from drivine.cypher.shared_compiler import VectorIndexEntry
from drivine.cypher.sql.compiled_cypher import CompiledCypher
from drivine.drivine_error import DrivineError
from drivine.logger import log_statement
from drivine.query.query_specification import QuerySpecification
from drivine.query.query_specification_compiler import QuerySpecificationCompiler
from drivine.sync import concurrency
from drivine.sync.connection.connection import Connection
from drivine.sync.connection.sqlite.sqlite_cursor import SqliteCursor
from drivine.sync.connection.vector_index_catalog import vector_indexes

T = TypeVar("T")

logger = logging.getLogger("drivine.connection")


class SqliteConnection(Connection):
    """
    A connection to a SQLite file, through apsw (see SqliteSession). Outside a transaction each
    statement commits itself, as a statement does on the graph engines. A transaction takes the file's write lock as it
    begins, so one writer works at a time. Rows are dicts of their columns, as on Postgres; a statement that opens with
    `/* drivine:json */` has its text values read as JSON. A Cypher statement is compiled to SQL over the graph's tables
    (see shared_compiler), and gives a row as a graph engine gives it: its one item, or a list of its items. A
    search that reads its index's table, a full-text index's FTS5 table or a vector index's side table, catches the
    table up first, by `query`, its check, catch-up and read in one snapshot (see SqliteSession.searched); `open_cursor`
    refuses a full-text one, and opens a vector one as it is, right without its catch-up. A statement that may write a
    moment in a time zone by name, compiled Cypher the module says so of or a save of such a value, raises the store's
    write floor first, in its transaction (see SqliteSession.raise_floor).

    Each call on the file blocks, so it runs on the session's own thread and the event loop goes on meanwhile (see
    concurrency.blocking); the sync API runs it there too, as that thread has the stack SQLite's functions want (see
    SqliteSession.thread).
    """

    def __init__(
        self,
        session: SqliteSession,
        release: Callable[[SqliteSession], None],
        session_id: str,
        graph: str = DEFAULT_GRAPH,
    ) -> None:
        self.session = session
        self.graph = graph
        self._release = release
        self.session_id = session_id
        self.result_mapper = PostgresResultMapper()
        self._cursors: list[SqliteCursor[Any]] = []
        """The cursors opened on the connection: each still open is closed as it is released (see release)."""

    def query(self, spec: QuerySpecification[T]) -> list[T]:
        finalized = spec.finalized_copy("SQL")
        indexes = vector_indexes(self, "SQLITE", self.graph, finalized)
        statement, parameters, compiled = _compiled(finalized, self.graph, indexes)
        floor = self._floor(compiled, finalized)
        start = time.perf_counter()
        catch_up = finalized.full_text_catch_up
        ran = finalized
        if catch_up is not None:

            def without() -> tuple[str, Any]:
                nonlocal ran
                if catch_up.without is None:
                    return statement, parameters
                ran = _replanned(finalized, catch_up)
                replanned, values, _ = _compiled(ran, self.graph, indexes)
                return replanned, values

            rows = concurrency.blocking(
                self.session.searched,
                statement,
                parameters,
                catch_up.behind,
                catch_up.statements,
                without,
                on=self.session.thread,
            )
        else:
            if floor is not None or (compiled is not None and _writes(statement)):
                rows = concurrency.blocking(
                    self.session.query_writing, statement, parameters, floor, on=self.session.thread
                )
            else:
                rows = concurrency.blocking(self.session.query, statement, parameters, on=self.session.thread)
        # The statement that ran: on a full-text catch-up that couldn't write, the search planned again.
        log_statement(self.session_id, ran, start)
        if compiled is not None:
            # A compiled statement's row is its one column, as a graph engine's record of one column is its value.
            rows = [it[RESULT] for it in rows]
        return self.result_mapper.map_query_results(rows, finalized)

    def open_cursor(self, spec: CursorSpecification[T]) -> SqliteCursor[T]:
        finalized = spec.finalized_copy("SQL")
        catch_up = finalized.full_text_catch_up
        if catch_up is not None and catch_up.without is not None:
            # A cursor's statement isn't run by `searched`, so it would read the FTS5 table as stale as it is. A vector
            # search is opened as it is, as one whose catch-up can't write is run: it reads each queued node's JSON.
            raise DrivineError(
                "A full-text search that reads its index's FTS5 table catches the table up before it runs, which a "
                "cursor doesn't: run it as a query.",
                finalized,
            )
        indexes = vector_indexes(self, "SQLITE", self.graph, finalized)
        statement, parameters, compiled = _compiled(finalized, self.graph, indexes)
        floor = self._floor(compiled, finalized)
        if floor is not None or (compiled is not None and _writes(statement)):
            cursor = concurrency.blocking(
                self.session.execute_writing, statement, parameters, floor, on=self.session.thread
            )
        else:
            cursor = concurrency.blocking(self.session.execute, statement, parameters, on=self.session.thread)
        opened = SqliteCursor(finalized, self.session, statement, cursor, self.result_mapper, compiled is not None)
        self._cursors.append(opened)
        return opened

    def _floor(self, compiled: CompiledCypher | None, spec: QuerySpecification[Any]) -> str | None:
        """
        The graph whose write floor is raised before the statement runs, where it may write a moment in a time zone by
        name (drivine-cypher-spec#255): a compiled statement the module says so of, or a save of a value that holds one
        (QuerySpecification.raises_floor). None otherwise.
        """
        if (compiled is not None and compiled.raises_floor) or spec.raises_floor:
            return self.graph
        return None

    def start_transaction(self) -> None:
        concurrency.blocking(self.session.begin, on=self.session.thread)

    def commit_transaction(self) -> None:
        concurrency.blocking(self.session.commit, on=self.session.thread)

    def rollback_transaction(self) -> None:
        concurrency.blocking(self.session.rollback, on=self.session.thread)

    def release(self, error: BaseException | None = None) -> None:
        """
        Closes each cursor still open, rolls back a transaction SQLite still has open, and gives the connection back. A
        cursor not read to its end holds the file as it was when it was opened, and the connection's next user would
        read that. The rollback runs however the cursors close, and a session SQLite is still in a transaction on is
        closed rather than pooled (see SqliteSession.released), so none is given out again inside one.
        """
        if error is not None:
            logger.debug("Releasing SQLite connection %s with error: %s", self.session_id, error)
        try:
            cursors, self._cursors = self._cursors, []
            for cursor in cursors:
                cursor.close()
        finally:
            try:
                concurrency.blocking(self.session.released, on=self.session.thread)
            finally:
                self._release(self.session)


def _compiled(
    spec: QuerySpecification[Any], graph: str, vector_indexes: Sequence[VectorIndexEntry] = ()
) -> tuple[str, Any, CompiledCypher | None]:
    """
    The statement as SQLite reads it, with its values, and the compiled statement where it is Cypher: a Cypher
    statement is compiled to SQL over the graph's tables, opening with `/* drivine:json */`, so its values are read as
    JSON, knowing the graph's `vector_indexes` (see vector_index_catalog). A skip and a limit are written as SQLite
    reads them, the limit first, and none (-1) where only a skip is given.
    """
    sql, cypher = cypher_compiled(spec, "SQLITE", graph, vector_indexes=vector_indexes)
    if cypher is not None:
        assert sql.statement is not None
        sql.statement = dataclasses.replace(sql.statement, text=f"{JSON_ROWS}\n{sql.statement.text}")
        spec = sql
    statement = QuerySpecificationCompiler(spec).statement
    if statement.language != "SQL":
        raise DrivineError(f"{statement.language} is not supported on SQLite.", spec)
    paged = [
        *([f"LIMIT {spec._limit if spec._limit is not None else -1}"] if spec._limit is not None or spec._skip else []),
        *([f"OFFSET {spec._skip}"] if spec._skip else []),
    ]
    return " ".join([statement.text, *paged]), spec.parameters, cypher


def _replanned(spec: QuerySpecification[T], catch_up: FullTextCatchUp) -> QuerySpecification[T]:
    """
    The full-text search `spec` planned with no FTS5 table, with its values: the caller's and the view's, which the
    search planned again binds alike, and its own.
    """
    assert catch_up.without is not None
    without = catch_up.without()
    assert spec.statement is not None
    replanned = copy.copy(spec)
    replanned.statement = dataclasses.replace(spec.statement, text=without.text)
    # A spec bound no values holds an empty list.
    replanned.parameters = {**cast(Mapping[str, Any], spec.parameters or {}), **without.bindings}
    replanned.full_text_catch_up = None
    return replanned


def _writes(statement: str) -> bool:
    """Whether the compiled statement writes: a procedure `drivine_cypher` carries out."""
    return f"{CYPHER}(" in statement
