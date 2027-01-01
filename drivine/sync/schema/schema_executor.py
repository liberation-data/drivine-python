# Written by scripts/unasync.py from drivine/schema/schema_executor.py:
# change that, and run the script again.
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from drivine.backend.cypher_grammar import FALKORDB_GRAMMAR, NEO4J_GRAMMAR
from drivine.backend.oracle.oracle_schema_grammar import waits_out_busy_lock
from drivine.backend.postgres.postgres_statement import value_of
from drivine.backend.sqlite.sqlite_contention import locked
from drivine.connection.database_type import DatabaseType
from drivine.drivine_error import DrivineError
from drivine.query.query_specification import QuerySpecification
from drivine.schema.native_operation import NativeOperation
from drivine.sync.connection.connection_provider import ConnectionProvider
from drivine.sync.connection.oracle.oracle_connection import OracleConnection
from drivine.sync.connection.postgres.postgres_connection import PostgresConnection
from drivine.sync.manager.contention import any_cause, ddl_contended, ddl_deadlocked, when_not_contended

_ORACLE_SERIAL = re.compile(r"ORA-08177\b")

_RECORD_ROWS = (DatabaseType.POSTGRES, DatabaseType.SQLITE)
"""The stores that give a row as a record of its columns."""

_INDEX_BUILD = re.compile(r"\s*CREATE\s+(UNIQUE\s+)?INDEX\b", re.IGNORECASE)
"""A Postgres statement that builds an index, as PostgresSchemaGrammar writes one: a uniqueness constraint's too."""


def _contended(failure: BaseException, waited_out_busy: bool) -> bool:
    """
    A transient error over Bolt, FalkorDB turning a write away while another is in progress, an Oracle serialization
    failure, SQLite's file locked by another connection (see locked), or a SQL store turning DDL away because of another
    session's (see ddl_contended), as when managers that start together each make the indexes of the store's key. A
    statement that `waited_out_busy`, as an Oracle index's block does (see waits_out_busy_lock), is taken as turned away
    only for a deadlock (see ddl_deadlocked).
    """
    ddl = ddl_deadlocked(failure) if waited_out_busy else ddl_contended(failure)
    return ddl or any_cause(
        failure,
        lambda it: (
            NEO4J_GRAMMAR.contended(it)
            or FALKORDB_GRAMMAR.contended(it)
            or bool(_ORACLE_SERIAL.search(str(it)))
            or locked(it)
        ),
    )


class SchemaExecutor:
    """
    Runs schema statements on a connection of their own, in auto-commit: schema DDL can't run inside a data transaction.
    """

    def __init__(self, provider: ConnectionProvider) -> None:
        self.provider = provider

    def run(
        self,
        statement: str | NativeOperation,
        bindings: Mapping[str, Any] | None = None,
        once: bool = False,
        casing_inline: str | None = None,
    ) -> list[Any]:
        """
        Runs a statement, again after a pause when the engine turned it away because another write was in progress.
        A statement the schema planner runs `once` (an `execute` of `retry` ONCE) runs exactly once, on every store,
        and its failure is raised to the planner as it came, which reads it, as drivine4j's driver runs one: a Postgres
        deadlock it builds again after (liberation-data/drivine-cypher-spec#382, drivine-python#572), and an Oracle
        deadlock or lock, or a SQLite file locked longer than the connection waits, it decides on, rather than see
        only what this run left after its own attempts (drivine-python#573, liberation-data/drivine#830).
        `casing_inline` is the statement as written for a session that may not call the Oracle graph's functions of
        casing, which `statement` calls: the connection runs the one its session may (see GraphStatement.casing_inline).
        """
        if once:
            return self._run_once(statement, bindings or {}, casing_inline)
        waited_out_busy = isinstance(statement, str) and waits_out_busy_lock(statement)
        return when_not_contended(
            lambda: self._run_once(statement, bindings or {}, casing_inline), lambda it: _contended(it, waited_out_busy)
        )

    def _run_once(
        self, statement: str | NativeOperation, bindings: Mapping[str, Any], casing_inline: str | None = None
    ) -> list[Any]:
        if isinstance(statement, NativeOperation):
            return self._native(statement)
        connection = self.provider.connect()
        spec: QuerySpecification[Any] | None = None
        try:
            spec = QuerySpecification[Any](statement).bind(bindings)
            spec.casing_inline = casing_inline
            if isinstance(connection, PostgresConnection) and _INDEX_BUILD.match(statement):
                # A build in parallel leaves its session holding shared memory: see PostgresConnection.building_index.
                rows = connection.building_index(lambda: connection.query(spec))
            else:
                rows = connection.query(spec)
        except Exception as error:
            connection.release(error)
            raise DrivineError.with_root_cause(error, spec) from error
        connection.release()
        # Postgres and SQLite give a row as a record of its columns, where the graph engines give one column as its
        # value.
        return [value_of(it) for it in rows] if self.provider.type in _RECORD_ROWS else rows

    def casing_stored(self) -> bool:
        """
        Whether a session of the store may call the Oracle graph's functions of casing (see
        OracleConnection.calls_casing), asked on a connection of its own, as remembered or as calling them finds: True
        on every other store, whose statements call none (drivine-cypher-spec#919).
        """
        connection = self.provider.connect()
        try:
            found = connection.calls_casing() if isinstance(connection, OracleConnection) else True
        except Exception as error:
            connection.release(error)
            raise DrivineError.with_root_cause(error) from error
        connection.release()
        return found

    def _native(self, operation: NativeOperation) -> list[Any]:
        constraint = getattr(self.provider, "constraint", None)
        if constraint is None:
            raise DrivineError(f"{operation.native} is a FalkorDB command.")
        constraint(
            "CREATE" if operation.native == "CONSTRAINT_CREATE" else "DROP", operation.label, operation.properties
        )
        return []
