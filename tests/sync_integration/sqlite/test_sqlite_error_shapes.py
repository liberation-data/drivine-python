# Written by scripts/unasync.py from tests/integration/sqlite/test_sqlite_error_shapes.py:
# change that, and run the script again.
"""
A failure of the store reaches the caller in one shape, however it comes: a DrivineError with the store's own text,
the statement that failed where there is one, and the driver's exception as its cause, as a statement's failure does;
a DrivineError of Drivine's own as it is (liberation-data/drivine-python#693). Run on SQLite, as each path is the
same on every store.
"""

from pathlib import Path
from typing import Any

import apsw
import pytest

from drivine.cursor.cursor_specification import CursorSpecification
from drivine.sync import (
    DatabaseRegistry,
    DrivineError,
    PersistenceManager,
    PersistenceManagerFactory,
    QuerySpecification,
    transactional,
)
from drivine.sync.connection.sqlite.sqlite_connection_provider import SqliteConnectionProvider
from drivine.sync.schema.schema_executor import SchemaExecutor


def manager(path: str, busy_timeout: int = 30_000) -> tuple[DatabaseRegistry, PersistenceManager]:
    registry = DatabaseRegistry()
    registry.register(SqliteConnectionProvider("sqlite", path, busy_timeout=busy_timeout))
    return registry, PersistenceManagerFactory(registry).get("sqlite")


@pytest.fixture
def not_a_database(tmp_path: Path) -> str:
    path = tmp_path / "graph.db"
    path.write_text("not a database, but long enough for SQLite to read its header as one")
    return str(path)


def test_a_connection_that_fails_to_open_outside_a_transaction_fails_as_a_statement_does(not_a_database: str):
    registry, pm = manager(not_a_database)
    spec = QuerySpecification[Any]("SELECT 1 AS n")
    try:
        with pytest.raises(DrivineError) as failed:
            pm.query(spec)
        assert isinstance(failed.value.__cause__, apsw.NotADBError)
        assert failed.value.spec is spec
        with pytest.raises(DrivineError) as failed:
            pm.open_cursor(CursorSpecification[Any]("SELECT 1 AS n"))
        assert isinstance(failed.value.__cause__, apsw.NotADBError)
    finally:
        registry.close()


def test_a_connection_that_fails_to_open_in_a_transaction_fails_as_a_statement_does(not_a_database: str):
    registry, pm = manager(not_a_database)
    spec = QuerySpecification[Any]("SELECT 1 AS n")

    @transactional()
    def work() -> None:
        pm.query(spec)

    try:
        with pytest.raises(DrivineError) as failed:
            work()
        assert isinstance(failed.value.__cause__, apsw.NotADBError)
        assert failed.value.spec is spec
    finally:
        registry.close()


def test_a_drivine_error_from_opening_a_connection_is_raised_as_it_is(tmp_path: Path):
    registry, pm = manager(str(tmp_path / "no such folder" / "graph.db"))

    @transactional()
    def work() -> None:
        pm.query(QuerySpecification[Any]("SELECT 1 AS n"))

    try:
        for run in (lambda: pm.query(QuerySpecification[Any]("SELECT 1 AS n")), work):
            with pytest.raises(DrivineError, match="Could not open the SQLite file") as failed:
                run()
            # Not wrapped in another: its own message and its cause, the driver's, are the caller's.
            assert isinstance(failed.value.__cause__, apsw.CantOpenError)
    finally:
        registry.close()


def test_a_transaction_that_fails_to_begin_fails_as_a_statement_does(path: str):
    holder = SqliteConnectionProvider("holder", path)
    held = holder.connect()
    registry, pm = manager(path, busy_timeout=50)
    spec = QuerySpecification[Any]("SELECT 1 AS n")

    @transactional()
    def work() -> None:
        pm.query(spec)

    try:
        held.start_transaction()
        with pytest.raises(DrivineError, match="locked") as failed:
            work()
        assert isinstance(failed.value.__cause__, apsw.BusyError)
        assert failed.value.spec is spec
    finally:
        held.rollback_transaction()
        held.release()
        holder.end()
        registry.close()


def test_a_commit_that_fails_says_what_the_store_said(pm: PersistenceManager):
    pm.execute(QuerySpecification[Any]("CREATE TABLE parent (id INTEGER PRIMARY KEY)"))
    pm.execute(
        QuerySpecification[Any](
            "CREATE TABLE child (parent INTEGER REFERENCES parent (id) DEFERRABLE INITIALLY DEFERRED)"
        )
    )

    @transactional()
    def orphan() -> None:
        pm.execute(QuerySpecification[Any]("INSERT INTO child (parent) VALUES (1)"))

    with pytest.raises(DrivineError, match="Committing transaction .* failed: FOREIGN KEY constraint failed"):
        orphan()


def test_a_cursor_read_that_fails_outside_a_transaction_names_its_statement(pm: PersistenceManager):
    spec = CursorSpecification[Any](
        "SELECT json_extract(column1, '$') AS n FROM (VALUES ('1'), ('not json'))"
    ).batch_size(1)
    cursor = pm.open_cursor(spec)
    with pytest.raises(DrivineError) as failed:
        for _ in cursor:
            pass
    assert failed.value.spec is spec
    assert isinstance(failed.value.__cause__, apsw.Error)


def test_a_schema_statement_that_fails_names_its_statement(path: str):
    provider = SqliteConnectionProvider("sqlite", path)
    try:
        with pytest.raises(DrivineError, match="no such table") as failed:
            SchemaExecutor(provider).run("CREATE INDEX x ON no_such_table (z)", once=True)
        assert failed.value.spec is not None
        assert failed.value.spec.statement is not None
        assert "no_such_table" in failed.value.spec.statement.text
    finally:
        provider.end()
