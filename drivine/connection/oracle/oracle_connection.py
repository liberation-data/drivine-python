from __future__ import annotations

import logging
import math
import re
import time
from collections.abc import Mapping
from typing import Any, TypeVar

from drivine.backend.graph_statement import StoredFunctionCalls
from drivine.backend.oracle import oracle_indexed_properties
from drivine.backend.oracle.oracle_stored_functions import (
    OracleStoredFunctions,
    StoredFunction,
    era_date_name,
    era_name,
    is_missing,
    named,
    temporal_arithmetic_name,
    temporal_key_name,
)
from drivine.backend.sql.missing_store_function import missing_store_function
from drivine.backend.sql.sql_graph import DEFAULT_GRAPH
from drivine.connection.connection import Connection
from drivine.connection.oracle.oracle_cursor import OracleCursor
from drivine.connection.oracle.oracle_result_mapper import OracleResultMapper
from drivine.connection.oracle.oracle_spec_compiler import OracleSpecCompiler
from drivine.connection.vector_index_catalog import vector_indexes
from drivine.cursor.cursor_specification import CursorSpecification
from drivine.cypher.cypher_specification import cypher_compiled
from drivine.cypher.shared_compiler import drained
from drivine.cypher.sql.compiled_cypher import CompiledCypher
from drivine.drivine_error import DrivineError
from drivine.logger import log_statement
from drivine.query.query_specification import QuerySpecification
from drivine.query.statement import Statement

T = TypeVar("T")

logger = logging.getLogger("drivine.connection")

_BLOCK = re.compile(r"^\s*(DECLARE|BEGIN)\b", re.IGNORECASE)
"""A PL/SQL block, whose rows, if it hands any back, are its first implicit result."""


class OracleConnection(Connection):
    """
    A connection to Oracle. Outside a transaction each statement commits itself, as a statement does on the graph
    engines. A PL/SQL block hands its rows back with `DBMS_SQL.RETURN_RESULT`; the first such set is its result. A
    Cypher statement is compiled to SQL over the graph's tables (see shared_compiler): a read to a query, and a write
    to a block.
    """

    def __init__(
        self,
        connection: Any,
        release: Any,
        session_id: str,
        graph: str = DEFAULT_GRAPH,
        database: str = "",
        cypher_refusal: str | None = None,
    ) -> None:
        """
        `database` is the database and the user the session is of: whether it may call the graph's functions is
        remembered for them (see OracleStoredFunctions). `cypher_refusal` is why the store runs no Cypher, an Oracle
        older than 23.9, as its provider found it (see `oracle_refusal`); None where it runs Cypher.
        """
        self.connection = connection
        self._release = release
        self.session_id = session_id
        self.graph = graph
        self.database = database
        self.cypher_refusal = cypher_refusal
        self.result_mapper = OracleResultMapper()
        self._in_transaction = False

    async def query(self, spec: QuerySpecification[T]) -> list[T]:
        finalized = spec.finalized_copy("SQL")
        sql = await self._compiled(finalized)
        compiled = OracleSpecCompiler(sql).compile()
        start = time.perf_counter()
        self.connection.autocommit = not self._in_transaction
        cursor: Any = self.connection.cursor()
        rows: list[Any] = []
        columns: list[str] = []
        try:
            bindable = await self._bindable(compiled.parameters, cursor)
            statement = _apart(compiled.statement, bindable)
            _prepare(cursor, statement, sql is not finalized)
            try:
                await cursor.execute(statement, bindable, fetch_lobs=False)
            except Exception as error:
                self._raise_missing(error, sql is not finalized)
                raise
            if cursor.description is None and _BLOCK.match(compiled.statement):
                implicit = _implicit_results(cursor)
                cursor.close()
                cursor = implicit[0] if implicit else None
            if cursor is not None and cursor.description is not None:
                rows = await cursor.fetchall()
                columns = [str(it[0]) for it in cursor.description]
        finally:
            if cursor is not None:
                cursor.close()
        log_statement(self.session_id, finalized, start)
        if sql is not finalized:
            return self.result_mapper.map_compiled_rows(await _read_lobs(rows), columns, finalized)
        # The object manager's own rows are in the store layout.
        return self.result_mapper.map_query_results(await _read_lobs(rows), columns, finalized, finalized.store_layout)

    async def open_cursor(self, spec: CursorSpecification[T]) -> OracleCursor[T]:
        finalized = spec.finalized_copy("SQL")
        sql = await self._compiled(finalized)
        compiled = OracleSpecCompiler(sql).compile()
        if sql is not finalized and _BLOCK.match(compiled.statement):
            raise DrivineError(
                "A Cypher statement that writes is a block on Oracle, which hands its rows back whole: run it with "
                "query, not through a cursor.",
                spec,
            )
        self.connection.autocommit = not self._in_transaction
        cursor = self.connection.cursor()
        try:
            cursor.arraysize = spec.batch
            bindable = await self._bindable(compiled.parameters, cursor)
            statement = _apart(compiled.statement, bindable)
            _prepare(cursor, statement, sql is not finalized)
            try:
                await cursor.execute(statement, bindable, fetch_lobs=False)
            except Exception as error:
                self._raise_missing(error, sql is not finalized)
                raise
        except BaseException:
            # A cursor whose statement didn't open is closed here, as `query` closes its own: kept by the failure's
            # traceback, as a transaction keeps the failure it rolls back for, it would hold its statement open on the
            # server until the failure went (liberation-data/drivine-python#691).
            cursor.close()
            raise
        return OracleCursor(
            finalized, cursor, self.result_mapper, finalized.store_layout, compiled=sql is not finalized
        )

    def _raise_missing(self, error: Exception, compiled: bool) -> None:
        """
        Raises what says to ensure the graph where `error`, of a compiled statement, is the store's for a function the
        graph's store doesn't have, where the probes didn't find it missing: see missing_store_function. Returns for any
        other failure, raised as it is.
        """
        missing = missing_store_function(error, self.graph) if compiled else None
        if missing is not None:
            raise missing from error

    async def _compiled(self, finalized: QuerySpecification[T]) -> QuerySpecification[T]:
        """
        The specification, a Cypher statement compiled for Oracle, calling the functions the graph's store keeps where
        the statement needs one and the session may call it, and compiled again to call none it may not call: see
        OracleStoredFunctions. It is compiled knowing the graph's labelled indexes, so a key equality is read through
        one (see oracle_indexed_properties). On an Oracle older than 23.9, which has no UUID() for randomUUID(), plain
        SQL runs, and Cypher is refused with why. The object manager's own statement that calls one is refused where the
        session may not call it (see `_callable`). A refusal as a row reaches it calls the graph's `<graph>_fail`, so
        Oracle fails with ORA-20419 and the compiler's message rather than ORA-01722 (drivine-cypher-spec#400), where
        the session may call it. A statement that may search a vector index is compiled knowing the graph's (see
        vector_index_catalog). One that calls the graph's functions of casing, as `toLower()` and `toUpper()` do, is
        compiled again with the casing written out where the session may not call them, and the object manager's own
        statement that lowers a copy by them runs as written so (`casing_inline`, drivine-cypher-spec#919).
        """
        if self.cypher_refusal and finalized.statement is not None and finalized.statement.language == "CYPHER":
            raise DrivineError(self.cypher_refusal, finalized)
        if isinstance(finalized.parameters, Mapping):
            # Read once, so a compile again binds an iterator in them as its items too, not as none.
            finalized.parameters = drained(finalized.parameters)
        cypher = finalized.statement is not None and finalized.statement.language == "CYPHER"
        indexed = await self._indexed() if cypher else oracle_indexed_properties.NONE
        vectors = await vector_indexes(self, "ORACLE", self.graph, finalized)
        sql, compiled = cypher_compiled(
            finalized, "ORACLE", self.graph, indexed_properties=indexed, fail_stored=True, vector_indexes=vectors
        )
        if compiled is None:
            if finalized.stored_functions is not None:
                await self._callable(finalized.stored_functions, finalized)
            statement = finalized.statement
            if finalized.casing_inline is not None and statement is not None and not await self._calls("casing"):
                # Written again by the object manager with the lowering written out, never rewritten here.
                finalized.statement = Statement(finalized.casing_inline, statement.language)
            return sql
        # Each is asked of apart: a store an earlier version made may have the one and not the others.
        nulls_equal = not compiled.calls_stored_nulls_equal or await self._calls_nulls_equal()
        era = not compiled.calls_stored_era or await self._calls_era()
        arithmetic = not compiled.calls_stored_temporal_arithmetic or await self._calls("temporal_arithmetic")
        fail = not compiled.calls_stored_fail or await self._calls("fail")
        casing = not compiled.calls_stored_casing or await self._calls("casing")
        if nulls_equal and era and arithmetic and fail and casing:
            return sql

        def again(fail_stored: bool) -> tuple[QuerySpecification[T], CompiledCypher | None]:
            return cypher_compiled(
                finalized,
                "ORACLE",
                self.graph,
                nulls_equal_stored=nulls_equal,
                era_stored=era,
                indexed_properties=indexed,
                temporal_arithmetic_stored=arithmetic,
                fail_stored=fail_stored,
                vector_indexes=vectors,
                casing_stored=casing,
            )

        recompiled, recompiler = again(fail)
        # Compiled without a function it calls, a statement may refuse a row where it didn't, as a year read inline that
        # the store can't hold: it calls the function of failure only where the session may call it.
        if not fail or recompiler is None or not recompiler.calls_stored_fail or await self._calls("fail"):
            return recompiled
        return again(False)[0]

    async def _indexed(self) -> oracle_indexed_properties.IndexedProperties:
        """
        The graph's labelled indexes' leading properties, as kept, or read on this connection where what is kept is
        old (see oracle_indexed_properties). A query that fails rolls back only itself, so a transaction open on the
        connection is left as it was.
        """
        key = oracle_indexed_properties.key(self.database, self.graph)
        query = oracle_indexed_properties.query(self.graph)
        if key is None or query is None:
            return oracle_indexed_properties.NONE
        known = oracle_indexed_properties.known(key, self.graph)
        if known is not None:
            return known
        since = oracle_indexed_properties.changes(self.graph)
        self.connection.autocommit = not self._in_transaction
        cursor = self.connection.cursor()
        try:
            await cursor.execute(query)
            # Read inside the try, as drivine4j reads them: a row that can't be read is a catalog that can't be.
            return oracle_indexed_properties.found(key, self.graph, [it[0] for it in await cursor.fetchall()], since)
        except Exception as error:
            return oracle_indexed_properties.failed(key, self.graph, error, since)
        finally:
            cursor.close()

    async def _callable(self, calls: StoredFunctionCalls, spec: QuerySpecification[Any]) -> None:
        """
        Makes sure the session may call the stored functions of the graph that the object manager's statement calls,
        as the shared module's fragments in it say (`calls`): the module compiles a fragment to call those a graph is
        made with, and the library's own SQL can't be compiled again without them, as a Cypher statement is (see
        `_compiled`). Where it may not call one, the statement is refused, saying why, before it runs.
        """
        missing = [
            *(
                [named(calls.graph, "nulls_equal")]
                if calls.nulls_equal and not await self._calls("nulls_equal")
                else []
            ),
            *(
                [era_name(calls.graph), era_date_name(calls.graph), temporal_key_name(calls.graph)]
                if calls.era and not await self._calls("era")
                else []
            ),
            *(
                [temporal_arithmetic_name(calls.graph)]
                if calls.temporal_arithmetic and not await self._calls("temporal_arithmetic")
                else []
            ),
        ]
        if missing:
            raise DrivineError(
                f"The query DSL's statement calls {_listed(missing)}, "
                f"{'functions' if len(missing) > 1 else 'a function'} the Oracle graph '{calls.graph}' keeps, which "
                "this session may not call. Ensure the graph as a user who may make a function (CREATE PROCEDURE, "
                "which the RESOURCE role grants), or compare the value in a Cypher statement.",
                spec,
            )

    async def _calls_nulls_equal(self) -> bool:
        """
        Whether this session may call the graph's function `<graph>_nulls_equal`, and `<graph>_text_float`, which the
        compiler calls on the same flag (see `OracleStoredFunctions.check`), as remembered, or as calling them finds. A
        query that fails rolls back only itself, so an open transaction is left as it was.
        """
        return await self._calls("nulls_equal")

    async def _calls_era(self) -> bool:
        """
        Whether this session may call the graph's era functions, `<graph>_era`, `<graph>_era_date` and
        `<graph>_temporal_key`, as remembered, or as calling them finds: see `OracleStoredFunctions.era_check`.
        """
        return await self._calls("era")

    async def calls_casing(self) -> bool:
        """
        Whether this session may call the graph's functions of casing, `<graph>_lower`, `<graph>_lower_short`,
        `<graph>_upper` and `<graph>_upper_short`, as remembered, or as calling them finds: the object manager asks it
        before it writes the query DSL's fragments that call them, which it writes with the casing written out where
        the session may not, and the schema plan before it samples a refill's keys (drivine-cypher-spec#919).
        """
        return await self._calls("casing")

    async def _calls(self, function: StoredFunction) -> bool:
        """Whether this session may call the graph's `function` (see StoredFunction), as remembered or as found."""
        import oracledb

        key = OracleStoredFunctions.key(self.database, self.graph, function)
        known = OracleStoredFunctions.known(key)
        if known is not None:
            return known
        self.connection.autocommit = not self._in_transaction
        cursor = self.connection.cursor()
        try:
            await cursor.execute(OracleStoredFunctions.checked(self.graph, function))
            await cursor.fetchall()
            found = True
        except oracledb.DatabaseError as error:
            if not is_missing(error):
                raise
            found = False
        finally:
            cursor.close()
        return OracleStoredFunctions.found(key, self.graph, found, function)

    async def _bindable(self, parameters: dict[str, Any], cursor: Any) -> dict[str, Any]:
        """
        The parameters, with each text of more than _MAX_TEXT bytes as a CLOB, as drivine4j binds one, whatever wrote
        the statement: a compiled Cypher statement's parameter is bound as its JSON text, a save's properties as theirs,
        and a schema marker's inventory as one text, any of which may be more than Oracle takes as a VARCHAR2
        (ORA-01460, ORA-01461, or ORA-06502 in a block). A float that is NaN or an infinity is bound as a BINARY_DOUBLE,
        a variable of `cursor`'s, which holds them: python-oracledb binds a float as a NUMBER, which holds neither, and
        refuses it (DPY-4004, #575). A finite float is still bound as a NUMBER, as
        the object manager's JSON writes take it. Its statement is kept apart from its NUMBER-bound runs: see `_apart`.
        """
        import oracledb

        bindable = dict(parameters)
        for name, value in parameters.items():
            if isinstance(value, float) and not math.isfinite(value):
                double: Any = oracledb.DB_TYPE_BINARY_DOUBLE  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
                variable = cursor.var(double)
                variable.setvalue(0, value)
                bindable[name] = variable
                continue
            # A character is at most four bytes of UTF-8, so a text of fewer than a quarter of _MAX_TEXT fits.
            if isinstance(value, str) and len(value) * 4 > _MAX_TEXT and len(value.encode()) > _MAX_TEXT:
                clob: Any = oracledb.DB_TYPE_CLOB  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
                bindable[name] = await self.connection.createlob(clob, value)
        return bindable

    async def start_transaction(self) -> None:
        # Oracle begins a transaction with the first statement that writes; until commit, none commits itself.
        self._in_transaction = True

    async def commit_transaction(self) -> None:
        self._in_transaction = False
        await self.connection.commit()

    async def rollback_transaction(self) -> None:
        self._in_transaction = False
        await self.connection.rollback()

    async def release(self, error: BaseException | None = None) -> None:
        if error is not None:
            logger.debug("Releasing Oracle connection %s with error: %s", self.session_id, error)
        try:
            if self._in_transaction:
                self._in_transaction = False
                await self.connection.rollback()
        finally:
            await self._release(self.connection)


_MAX_TEXT = 32_767
"""The most bytes of text Oracle binds as a VARCHAR2; past it a text is bound as a CLOB."""


def _apart(statement: str, bindable: Mapping[str, Any]) -> str:
    """
    `statement`, where it binds a NaN or an infinity (a BINARY_DOUBLE variable, see `_bindable`), with a comment that
    names those binds, so Oracle shares its cursor only with runs that bind them alike. Shared with one whose bind of
    the same name was a NUMBER, a later run with a NaN or an infinity failed, ORA-01426: Oracle's cursor for the text,
    made for a BINARY_DOUBLE, takes a NUMBER for its next run, and then reads the next BINARY_DOUBLE as a NUMBER, which
    holds neither (#575). On its own line, so no comment the statement ends with takes it in.
    """
    import oracledb

    doubles = [name for name, it in bindable.items() if isinstance(it, oracledb.Var)]
    return f"{statement}\n/* drivine: binary doubles {','.join(doubles)} */" if doubles else statement


def _prepare(cursor: Any, statement: str, compiled_from_cypher: bool) -> None:
    """
    Prepares a statement compiled from Cypher to be left out of the driver's statement cache. Oracle keeps a cursor's
    memory while the driver keeps its statement, and a compiled Cypher statement holds megabytes of it: about 4 MB, and
    over 20 MB where it reads a text past 32 KB. Kept in the driver's cache, 20 statements a session, a few dozen ran
    the instance out of PGA (ORA-04036, liberation-data/drivine4j#313). Closed, its memory goes back. Drivine's own
    statements, a few the same each time, are still kept. The statement is executed as this same text, so it is not
    prepared again: stripped as `execute` strips it before it compares, or a padded one would be prepared again, cached.
    """
    if compiled_from_cypher:
        cursor.prepare(statement.strip(), cache_statement=False)


def _implicit_results(cursor: Any) -> list[Any]:
    """
    The result sets a block handed back. A block that handed back none raises DPY-1004 ("no statement executed") in
    python-oracledb's thin mode, rather than giving none.
    """
    import oracledb

    try:
        return list(cursor.getimplicitresults())
    except oracledb.InterfaceError as error:
        if "DPY-1004" in str(error):
            return []
        raise


async def _read_lobs(rows: list[Any]) -> list[Any]:
    """Rows with each LOB read: an implicit result's CLOB comes back as one, whatever the statement asked."""
    if not any(hasattr(value, "read") for row in rows for value in row):
        return rows
    read: list[Any] = []
    for row in rows:
        read.append([await value.read() if hasattr(value, "read") else value for value in row])
    return read


def _listed(names: list[str]) -> str:
    """The names, the last joined by `and`, the others by commas, as OracleStoredFunctions names the era functions."""
    return f"{', '.join(names[:-1])} and {names[-1]}" if len(names) > 1 else names[0]
