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
    full-text search that reads its index's FTS5 table catches the table up first, by `query` (see
    SqliteSession.searched).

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
        start = time.perf_counter()
        catch_up = finalized.full_text_catch_up
        if catch_up is not None:
            rows = concurrency.blocking(
                self.session.searched,
                statement,
                parameters,
                catch_up.behind,
                catch_up.statements,
                lambda: _replanned(finalized, catch_up, self.graph, indexes),
                on=self.session.thread,
            )
        else:
            run = self.session.query_writing if compiled and _writes(statement) else self.session.query
            rows = concurrency.blocking(run, statement, parameters, on=self.session.thread)
        log_statement(self.session_id, finalized, start)
        if compiled:
            # A compiled statement's row is its one column, as a graph engine's record of one column is its value.
            rows = [it[RESULT] for it in rows]
        return self.result_mapper.map_query_results(rows, finalized)

    def open_cursor(self, spec: CursorSpecification[T]) -> SqliteCursor[T]:
        finalized = spec.finalized_copy("SQL")
        indexes = vector_indexes(self, "SQLITE", self.graph, finalized)
        statement, parameters, compiled = _compiled(finalized, self.graph, indexes)
        execute = self.session.execute_writing if compiled and _writes(statement) else self.session.execute
        cursor = concurrency.blocking(execute, statement, parameters, on=self.session.thread)
        opened = SqliteCursor(finalized, self.session, statement, cursor, self.result_mapper, compiled)
        self._cursors.append(opened)
        return opened

    def start_transaction(self) -> None:
        concurrency.blocking(self.session.begin, on=self.session.thread)

    def commit_transaction(self) -> None:
        concurrency.blocking(self.session.commit, on=self.session.thread)

    def rollback_transaction(self) -> None:
        concurrency.blocking(self.session.rollback, on=self.session.thread)

    def release(self, error: BaseException | None = None) -> None:
        """
        Closes each cursor still open, rolls back a transaction still open, and gives the connection back. A cursor not
        read to its end holds the file as it was when it was opened, and the connection's next user would read that.
        """
        if error is not None:
            logger.debug("Releasing SQLite connection %s with error: %s", self.session_id, error)
        try:
            cursors, self._cursors = self._cursors, []
            for cursor in cursors:
                cursor.close()
            if self.session.in_transaction:
                concurrency.blocking(self.session.rollback, on=self.session.thread)
        finally:
            self._release(self.session)


def _compiled(
    spec: QuerySpecification[Any], graph: str, vector_indexes: Sequence[VectorIndexEntry] = ()
) -> tuple[str, Any, bool]:
    """
    The statement as SQLite reads it, with its values, and whether it is compiled Cypher: a Cypher statement is
    compiled to SQL over the graph's tables, opening with `/* drivine:json */`, so its values are read as JSON, knowing
    the graph's `vector_indexes` (see vector_index_catalog). A skip and a limit are written as SQLite reads them, the
    limit first, and none (-1) where only a skip is given.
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
    return " ".join([statement.text, *paged]), spec.parameters, cypher is not None


def _replanned(
    spec: QuerySpecification[Any], catch_up: FullTextCatchUp, graph: str, vector_indexes: Sequence[VectorIndexEntry]
) -> tuple[str, Any]:
    """
    The full-text search `spec` planned with no FTS5 table, as SQLite reads it, with its values: the caller's and the
    view's, which the search planned again binds alike, and its own.
    """
    without = catch_up.without()
    assert spec.statement is not None
    replanned = copy.copy(spec)
    replanned.statement = dataclasses.replace(spec.statement, text=without.text)
    replanned.parameters = {**cast(Mapping[str, Any], spec.parameters), **without.bindings}
    replanned.full_text_catch_up = None
    statement, parameters, _ = _compiled(replanned, graph, vector_indexes)
    return statement, parameters


def _writes(statement: str) -> bool:
    """Whether the compiled statement writes: a procedure `drivine_cypher` carries out."""
    return f"{CYPHER}(" in statement
