from __future__ import annotations

import itertools
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, TypeVar, cast

from drivine.backend.postgres.postgres_stored_functions import PostgresStoredFunctions
from drivine.backend.sql.missing_store_function import missing_store_function
from drivine.backend.sql.sql_graph import DEFAULT_GRAPH
from drivine.backend.sql.sql_json import to_json
from drivine.connection.connection import Connection
from drivine.connection.postgres.postgres_cursor import PostgresCursor
from drivine.connection.postgres.postgres_non_finite import read_compiled
from drivine.connection.postgres.postgres_result_mapper import PostgresResultMapper
from drivine.connection.postgres.postgres_spec_compiler import PostgresSpecCompiler
from drivine.connection.vector_index_catalog import vector_indexes
from drivine.cursor.cursor_specification import CursorSpecification
from drivine.cypher.cypher_specification import RESULT, cypher_compiled
from drivine.cypher.shared_compiler import drained
from drivine.cypher.sql.compiled_cypher import CompiledCypher
from drivine.logger import log_statement
from drivine.query.query_specification import QuerySpecification

T = TypeVar("T")

logger = logging.getLogger("drivine.connection")

_PARALLEL_WORKERS = "max_parallel_maintenance_workers"
"""The setting an index build turns to 0 (see PostgresConnection.building_index)."""

_CURSORS = itertools.count(1)
"""Numbers the server-side cursors, which a connection names."""


class PostgresConnection(Connection):
    """
    A connection to Postgres, through psycopg. Outside a transaction each statement commits itself, as a statement does
    on the graph engines. A statement without parameters is sent as it is, so it may hold several statements, or a
    block. A Cypher statement is compiled to SQL over the graph's tables (see shared_compiler), and gives a row as a
    graph engine gives it: its one item, or a list of its items. A compiled statement's cursor reads its JSON as
    postgres_non_finite says: the numbers that stand for NaN and the infinities, where it says it was given one, and a
    whole number past a long's range as a float. Every other statement is read as psycopg reads it.
    """

    def __init__(
        self,
        connection: Any,
        release: Any,
        session_id: str,
        graph: str = DEFAULT_GRAPH,
        list_text_stored: bool = False,
    ) -> None:
        """
        `list_text_stored` says whether `toString()` of a list of open kind calls the graph's `<graph>_list_text`: the
        pool's probe's (see PostgresConnectionProvider).
        """
        self.connection = connection
        self._release = release
        self.session_id = session_id
        self.graph = graph
        self.list_text_stored = list_text_stored
        self.result_mapper = PostgresResultMapper()
        self._in_transaction = False

    async def query(self, spec: QuerySpecification[T]) -> list[T]:
        finalized = spec.finalized_copy("SQL")
        sql, cypher = await self._compiled(finalized)
        setup = cypher.setup if cypher else ()
        compiled = PostgresSpecCompiler(sql).compile()
        start = time.perf_counter()
        async with self.connection.cursor() as cursor:
            if cypher is not None or finalized.store_layout:
                read_compiled(cursor, cypher is not None and cypher.non_finite, cypher is not None)
            try:
                for statement in setup:
                    await cursor.execute(statement)
                await cursor.execute(compiled.statement, _bindable(compiled.parameters))
            except Exception as error:
                self._raise_missing(error, cypher is not None or finalized.store_layout, cypher is not None)
                raise
            rows: list[Any] = await cursor.fetchall() if cursor.description is not None else []
        log_statement(self.session_id, finalized, start)
        if sql is not finalized:
            # A compiled statement's row is its one column, as a graph engine's record of one column is its value.
            rows = [it[RESULT] for it in rows]
        return self.result_mapper.map_query_results(rows, finalized)

    async def open_cursor(self, spec: CursorSpecification[T]) -> PostgresCursor[T]:
        """
        A server-side cursor: held past the statement outside a transaction, where each statement commits itself. A
        Cypher statement that writes is read with a cursor of the client's, so it writes when the cursor is opened, as
        on a graph engine: a server-side cursor runs its function at the first fetch, so one closed unread in a
        transaction would write nothing. The function hands its rows back whole all the same.
        """
        finalized = spec.finalized_copy("SQL")
        sql, cypher = await self._compiled(finalized)
        setup = cypher.setup if cypher else ()
        compiled = PostgresSpecCompiler(sql).compile()
        try:
            if setup:
                for statement in setup:
                    await self.connection.execute(statement)
                cursor = self.connection.cursor()
            else:
                cursor = self.connection.cursor(name=f"drivine_{next(_CURSORS)}", withhold=not self._in_transaction)
            if cypher is not None or finalized.store_layout:
                read_compiled(cursor, cypher is not None and cypher.non_finite, cypher is not None)
            await cursor.execute(compiled.statement, _bindable(compiled.parameters))
        except Exception as error:
            self._raise_missing(error, cypher is not None or finalized.store_layout, cypher is not None)
            raise
        return PostgresCursor(finalized, cursor, self.result_mapper, compiled=sql is not finalized)

    async def _compiled(self, finalized: QuerySpecification[T]) -> tuple[QuerySpecification[T], CompiledCypher | None]:
        """
        The specification, a Cypher statement compiled for Postgres, and the compiled statement (see cypher_compiled). A
        refusal as a row reaches it calls the graph's `<graph>_fail`, which fails with the compiler's message alone
        (drivine-cypher-spec#400), where the statement has one and the store keeps the function: asked only of such a
        statement, which is compiled again to cast the message to a number, as before, where it doesn't. See
        PostgresStoredFunctions. A statement that may search a vector index is compiled knowing the graph's (see
        vector_index_catalog).
        """
        statement = finalized.statement
        if statement is not None and statement.language == "CYPHER" and isinstance(finalized.parameters, Mapping):
            # Read once, so a compile again binds an iterator in them as its items too, not as none. A Cypher
            # statement's only: plain SQL's psycopg binds as given, so an iterable it adapts (a Multirange) stays one.
            finalized.parameters = drained(finalized.parameters)
        stored = self.list_text_stored
        indexes = await vector_indexes(self, "POSTGRES", self.graph, finalized)
        sql, cypher = cypher_compiled(
            finalized, "POSTGRES", self.graph, fail_stored=True, list_text_stored=stored, vector_indexes=indexes
        )
        if cypher is None or not cypher.calls_stored_fail or await self._keeps_fail():
            return sql, cypher
        return cypher_compiled(finalized, "POSTGRES", self.graph, list_text_stored=stored, vector_indexes=indexes)

    async def _keeps_fail(self) -> bool:
        """
        Whether the store keeps the graph's `<graph>_fail` and this session may execute it, as remembered or as found. A
        probe that fails, as in a transaction an earlier statement aborted, finds none and is not remembered: the
        statement compiled without it then fails as that transaction says.
        """
        key = PostgresStoredFunctions.key(self.connection.info, self.graph)
        known = PostgresStoredFunctions.known(key)
        if known is not None:
            return known
        try:
            async with self.connection.cursor() as cursor:
                await cursor.execute(PostgresStoredFunctions.probe(self.graph))
                row = await cursor.fetchone()
        except Exception:  # noqa: BLE001 - a probe that fails finds none, and the statement says why it failed
            return False
        return PostgresStoredFunctions.found(key, bool(row and row["found"]))

    def _raise_missing(self, error: Exception, compiled: bool, cypher: bool = False) -> None:
        """
        Raises what says to ensure the graph where `error`, of a compiled statement or the object manager's own (whose
        fragment of a query DSL order by div() calls the text's float), is the store's for a function the graph's store
        doesn't have: see missing_store_function. Returns for any other failure, raised as it is. Where `error`, of a
        compiled Cypher statement, says the graph's `<graph>_fail`, found before, was dropped or revoked since, the next
        statement asks again (see PostgresStoredFunctions).
        """
        if cypher and PostgresStoredFunctions.gone(error, self.graph):
            PostgresStoredFunctions.dropped(self.graph)
        missing = missing_store_function(error, self.graph) if compiled else None
        if missing is not None:
            raise missing from error

    async def start_transaction(self) -> None:
        await self.connection.execute("BEGIN")
        self._in_transaction = True

    async def commit_transaction(self) -> None:
        self._in_transaction = False
        await self.connection.execute("COMMIT")

    async def rollback_transaction(self) -> None:
        self._in_transaction = False
        await self.connection.execute("ROLLBACK")

    async def building_index(self, build: Callable[[], Awaitable[T]]) -> T:
        """
        Runs `build`, an index build, with no parallel workers (`max_parallel_maintenance_workers` 0), and sets the
        session's setting back after to what it was (liberation-data/drivine-python#435). A backend that has run
        anything in parallel, as a `CREATE INDEX` over a table past `min_parallel_table_scan_size` is, keeps a dynamic
        shared memory segment for as long as it lives, and the pool keeps it alive: enough of them left too little of a
        64 MB `/dev/shm` for an HNSW build, which asks for nearly all of `maintenance_work_mem` as one segment.

        A setting the session didn't set itself, as one of `postgresql.conf`, is reset rather than set, so the session
        goes on following the server's.

        drivine4j closes the session after the build instead, which keeps its parallel workers. psycopg_pool can't be
        asked to: a connection given back closed is dropped and replaced, but logged as
        a warning each time, and a warning for each index built would teach a reader to pass over warnings.
        """
        async with self.connection.cursor() as cursor:
            await cursor.execute(
                "SELECT setting AS workers, source = 'session' AS own FROM pg_settings "
                f"WHERE name = '{_PARALLEL_WORKERS}'"
            )
            # The pool's connections give a row as a dict (dict_row).
            row: Any = await cursor.fetchone()
        previous = str(row["workers"]) if row["own"] else None
        await self._parallel_workers("0")
        try:
            return await build()
        finally:
            try:
                if previous is None:
                    await self.connection.execute(f"RESET {_PARALLEL_WORKERS}")
                else:
                    await self._parallel_workers(previous)
            except Exception as error:  # noqa: BLE001 - the build's own failure, if any, is the one raised
                logger.debug("Could not set %s back on %s: %s", _PARALLEL_WORKERS, self.session_id, error)

    async def _parallel_workers(self, value: str) -> None:
        await self.connection.execute(f"SELECT set_config('{_PARALLEL_WORKERS}', %s, false)", (value,))

    async def release(self, error: BaseException | None = None) -> None:
        if error is not None:
            logger.debug("Releasing Postgres connection %s with error: %s", self.session_id, error)
        try:
            if self._in_transaction:
                self._in_transaction = False
                await self.connection.execute("ROLLBACK")
        finally:
            await self._release(self.connection)


def _bindable(parameters: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """
    The values as psycopg binds them, or None for none, so a statement without parameters is sent as it is: a dict as
    `jsonb`, as Drivine's statements take a map, its values written as a save writes them (a date as ISO 8601 text, an
    Enum as its value; see storable), and a list of numbers some of which are whole as floats, as psycopg
    binds a list of one type (a vector, say, `[1, 0.5]`). Everything else psycopg adapts itself.
    """
    if not parameters:
        return None
    from psycopg.types.json import Jsonb

    def bindable(value: Any) -> Any:
        if isinstance(value, dict):
            return Jsonb(value, dumps=to_json)
        if isinstance(value, list):
            items = cast(list[Any], value)
            return [float(it) for it in items] if _mixed_numbers(items) else items
        return value

    return {key: bindable(value) for key, value in parameters.items()}


def _mixed_numbers(values: list[Any]) -> bool:
    """Whether the values are numbers, whole and not."""
    numbers = all(isinstance(it, (int, float)) and not isinstance(it, bool) for it in values)
    return numbers and any(isinstance(it, float) for it in values) and any(isinstance(it, int) for it in values)
