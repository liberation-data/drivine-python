# Written by scripts/unasync.py from tests/integration/sqlite/test_sqlite_transaction_state.py:
# change that, and run the script again.
"""
A SQLite connection's account of its transaction is SQLite's own (liberation-data/drivine-python#689, ports of
liberation-data/drivine#1019 and #1020): a transaction SQLite rolled back itself refuses the rest of its unit of
work, and a connection is never pooled inside a transaction.
"""

from typing import Any

import apsw
import pytest

from drivine.cursor.cursor_specification import CursorSpecification
from drivine.query.statement import cypher_statement
from drivine.sync import DrivineError, PersistenceManager, QuerySpecification, transactional
from drivine.sync.connection.connection import Connection
from drivine.sync.connection.sqlite.sqlite_connection import SqliteConnection
from drivine.sync.connection.sqlite.sqlite_connection_provider import SqliteConnectionProvider

ABORTING = (
    "CREATE TABLE t (v TEXT)",
    "CREATE TRIGGER t_abort BEFORE INSERT ON t WHEN NEW.v = 'abort' BEGIN SELECT RAISE(ROLLBACK, 'aborted'); END",
)
"""A table whose trigger has SQLite roll the transaction back itself, as a full disk does, for a value of 'abort'."""

ROLLED_BACK = "rolled back by SQLite when a statement of it failed"


def run(connection: Connection, statement: str) -> list[Any]:
    return connection.query(QuerySpecification[Any](statement))


def values(connection: Connection) -> list[str]:
    return [it["v"] for it in run(connection, "SELECT v FROM t ORDER BY rowid")]


@pytest.fixture
def provider(path: str):
    provider = SqliteConnectionProvider("sqlite", path, pool_max=1)
    try:
        yield provider
    finally:
        provider.end()


@pytest.fixture
def connection(provider: SqliteConnectionProvider):
    connection = provider.connect()
    for statement in ABORTING:
        run(connection, statement)
    try:
        yield connection
    finally:
        connection.release()


def test_after_sqlite_rolls_a_transaction_back_itself_its_later_statements_and_its_commit_are_refused(connection):
    connection.start_transaction()
    run(connection, "INSERT INTO t (v) VALUES ('a')")
    with pytest.raises(Exception, match="aborted"):
        run(connection, "INSERT INTO t (v) VALUES ('abort')")
    # Run on, it would be committed at once, in autocommit, and the rollback would undo none of it.
    with pytest.raises(DrivineError, match=ROLLED_BACK) as refused:
        run(connection, "INSERT INTO t (v) VALUES ('after')")
    assert "aborted" in str(refused.value)
    with pytest.raises(DrivineError, match=ROLLED_BACK):
        connection.commit_transaction()
    connection.rollback_transaction()
    assert values(connection) == []
    connection.start_transaction()
    run(connection, "INSERT INTO t (v) VALUES ('ok')")
    connection.commit_transaction()
    assert values(connection) == ["ok"]


def test_a_transaction_sqlite_rolls_back_for_a_full_disk_refuses_its_later_statements_too(connection):
    run(connection, "CREATE TABLE big (b BLOB)")
    [row] = run(connection, "PRAGMA page_count")
    run(connection, f"PRAGMA max_page_count = {row['page_count'] + 2}")
    connection.start_transaction()
    run(connection, "INSERT INTO t (v) VALUES ('a')")
    with pytest.raises(Exception, match="full"):
        run(connection, "INSERT INTO big (b) VALUES (zeroblob(1000000))")
    with pytest.raises(DrivineError, match=ROLLED_BACK):
        run(connection, "INSERT INTO t (v) VALUES ('after')")
    connection.rollback_transaction()
    assert values(connection) == []


def test_a_transaction_sqlite_rolled_back_keeps_none_of_its_writes_through_the_persistence_manager(
    pm: PersistenceManager,
):
    for statement in ABORTING:
        pm.execute(QuerySpecification[Any](statement))

    @transactional()
    def caught() -> None:
        pm.execute(QuerySpecification[Any]("INSERT INTO t (v) VALUES ('a')"))
        try:
            pm.execute(QuerySpecification[Any]("INSERT INTO t (v) VALUES ('abort')"))
        except Exception:
            pass
        pm.execute(QuerySpecification[Any](cypher_statement("MERGE (n:Kept {id: 1}) RETURN n.id")))

    # The transaction refuses what follows a failure inside it, caught or not, before the session's own refusal would.
    with pytest.raises(DrivineError, match=f"because of an earlier failure|{ROLLED_BACK}"):
        caught()
    assert pm.query(QuerySpecification[Any]("SELECT COUNT(*) AS n FROM t")) == [{"n": 0}]
    assert pm.query(QuerySpecification[Any](cypher_statement("MATCH (n:Kept) RETURN count(n)"))) == [0]


def test_a_failed_commit_released_at_once_is_rolled_back_and_its_connection_pooled_outside_a_transaction(
    provider: SqliteConnectionProvider,
):
    connection = provider.connect()
    for statement in (
        "CREATE TABLE parent (id INTEGER PRIMARY KEY)",
        "CREATE TABLE child (parent INTEGER REFERENCES parent (id) DEFERRABLE INITIALLY DEFERRED)",
    ):
        run(connection, statement)
    connection.start_transaction()
    run(connection, "INSERT INTO child (parent) VALUES (1)")
    with pytest.raises(Exception, match="FOREIGN KEY"):
        connection.commit_transaction()
    # SQLite is still in the transaction: the connection says so, and release ends it.
    assert isinstance(connection, SqliteConnection)
    assert connection.session.in_transaction
    connection.release()
    assert not connection.session.in_transaction
    again = provider.connect()
    try:
        assert run(again, "SELECT COUNT(*) AS n FROM child") == [{"n": 0}]
        again.start_transaction()
        again.rollback_transaction()
    finally:
        again.release()


def test_a_connection_whose_cursor_fails_to_close_is_still_rolled_back_as_it_is_released(
    provider: SqliteConnectionProvider, monkeypatch: pytest.MonkeyPatch
):
    connection = provider.connect()
    for statement in ABORTING:
        run(connection, statement)
    connection.start_transaction()
    run(connection, "INSERT INTO t (v) VALUES ('a')")
    cursor = connection.open_cursor(CursorSpecification[Any]("SELECT v FROM t").batch_size(1))

    def failing() -> None:
        raise RuntimeError("close failed")

    monkeypatch.setattr(cursor, "close", failing)
    with pytest.raises(RuntimeError, match="close failed"):
        connection.release()
    again = provider.connect()
    try:
        assert values(again) == []
        again.start_transaction()
        again.rollback_transaction()
    finally:
        again.release()


def test_a_session_sqlite_is_still_in_a_transaction_on_is_closed_rather_than_pooled(
    provider: SqliteConnectionProvider,
):
    connection = provider.connect()
    assert isinstance(connection, SqliteConnection)
    session = connection.session
    run(connection, ABORTING[0])
    connection.start_transaction()
    run(connection, "INSERT INTO t (v) VALUES ('a')")
    # SQLite refuses each ROLLBACK, and so stays in the transaction.
    session.connection.authorizer = lambda action, operation, *_: (
        apsw.SQLITE_DENY if action == apsw.SQLITE_TRANSACTION and operation == "ROLLBACK" else apsw.SQLITE_OK
    )
    with pytest.raises(apsw.AuthError):
        connection.rollback_transaction()
    assert session.in_transaction
    connection.release()
    again = provider.connect()
    try:
        assert isinstance(again, SqliteConnection)
        assert again.session is not session
        assert values(again) == []
        again.start_transaction()
        again.rollback_transaction()
    finally:
        again.release()


def test_a_statement_of_a_search_that_has_sqlite_roll_the_callers_transaction_back_refuses_what_follows(
    connection,
):
    assert isinstance(connection, SqliteConnection)
    connection.start_transaction()
    # The search's check is run past `_guarded`, as its savepoints are: a write stands in for a read a full disk fails.
    with pytest.raises(apsw.ConstraintError, match="aborted"):
        connection.session.searched(
            "SELECT 1 AS n", {}, "INSERT INTO t (v) VALUES ('abort')", (), lambda: ("SELECT 1 AS n", {})
        )
    with pytest.raises(DrivineError, match=ROLLED_BACK):
        run(connection, "INSERT INTO t (v) VALUES ('after')")
    connection.rollback_transaction()
    assert values(connection) == []


def test_a_rollback_of_a_transaction_ended_unseen_is_raised_and_one_with_nothing_open_is_not(connection):
    assert isinstance(connection, SqliteConnection)
    connection.rollback_transaction()
    connection.start_transaction()
    # Ended where no statement of the session's saw it: the rollback says so rather than pass it over.
    connection.session.connection.execute("ROLLBACK").close()
    with pytest.raises(Exception, match="no transaction is active"):
        connection.rollback_transaction()
    assert not connection.session.in_transaction


def test_a_transaction_begun_and_committed_by_hand_is_taken_as_sqlite_has_it(connection):
    assert isinstance(connection, SqliteConnection)
    run(connection, "BEGIN")
    assert connection.session.in_transaction
    run(connection, "INSERT INTO t (v) VALUES ('a')")
    run(connection, "COMMIT")
    assert not connection.session.in_transaction
    assert values(connection) == ["a"]


def test_after_sqlite_ends_a_transaction_its_reads_cursors_compiled_writes_searches_and_begin_are_refused(
    connection,
):
    assert isinstance(connection, SqliteConnection)
    session = connection.session
    connection.start_transaction()
    run(connection, "INSERT INTO t (v) VALUES ('a')")
    before = connection.open_cursor(CursorSpecification[Any]("SELECT v FROM t").batch_size(1))
    with pytest.raises(Exception, match="aborted"):
        run(connection, "INSERT INTO t (v) VALUES ('abort')")
    with pytest.raises(DrivineError, match=ROLLED_BACK):
        run(connection, "SELECT v FROM t")
    with pytest.raises(DrivineError, match=ROLLED_BACK):
        before.__next__()
    with pytest.raises(DrivineError, match=ROLLED_BACK):
        connection.open_cursor(CursorSpecification[Any]("SELECT v FROM t"))
    with pytest.raises(DrivineError, match=ROLLED_BACK):
        connection.query(QuerySpecification[Any](cypher_statement("CREATE (n:Kept {id: 1}) RETURN n.id")))
    with pytest.raises(DrivineError, match=ROLLED_BACK):
        session.searched("SELECT 1 AS n", {}, "SELECT 1", ("SELECT 1",), lambda: ("SELECT 1 AS n", {}))
    with pytest.raises(DrivineError, match=ROLLED_BACK):
        connection.start_transaction()
    connection.rollback_transaction()
    assert values(connection) == []
    assert connection.query(QuerySpecification[Any](cypher_statement("MATCH (n:Kept) RETURN count(n)"))) == [0]


def test_a_session_released_after_sqlite_ended_its_transaction_is_pooled_free_of_the_refusal(
    provider: SqliteConnectionProvider,
):
    connection = provider.connect()
    assert isinstance(connection, SqliteConnection)
    session = connection.session
    for statement in ABORTING:
        run(connection, statement)
    connection.start_transaction()
    with pytest.raises(Exception, match="aborted"):
        run(connection, "INSERT INTO t (v) VALUES ('abort')")
    # Released with no rollback, as a unit of work whose commit failed leaves a connection.
    connection.release()
    again = provider.connect()
    try:
        assert isinstance(again, SqliteConnection)
        assert again.session is session
        assert values(again) == []
    finally:
        again.release()


def test_a_commit_that_sqlite_turns_into_a_rollback_refuses_what_follows(connection):
    assert isinstance(connection, SqliteConnection)
    connection.start_transaction()
    run(connection, "INSERT INTO t (v) VALUES ('a')")
    # A commit hook that answers true has SQLite roll back in place of committing, as a full disk at the commit does.
    connection.session.connection.set_commit_hook(lambda: True)
    with pytest.raises(apsw.ConstraintError):
        connection.commit_transaction()
    connection.session.connection.set_commit_hook(None)
    with pytest.raises(DrivineError, match=ROLLED_BACK):
        run(connection, "INSERT INTO t (v) VALUES ('after')")
    connection.rollback_transaction()
    assert values(connection) == []


@pytest.mark.parametrize("through_cursor", [False, True])
def test_a_failure_at_a_later_row_that_has_sqlite_roll_the_transaction_back_refuses_what_follows(
    connection, through_cursor: bool
):
    assert isinstance(connection, SqliteConnection)
    raw = connection.session.connection

    def aborting(value: int) -> int:
        # Past the first row, so it fails as the rows are read and not as the statement is run, as an I/O error may.
        if value > 1:
            raw.execute("INSERT INTO t (v) VALUES ('abort')")
        return value

    raw.create_scalar_function("aborting", aborting, 1)
    statement = "SELECT aborting(column1) AS n FROM (VALUES (1), (2))"
    connection.start_transaction()
    run(connection, "INSERT INTO t (v) VALUES ('a')")
    with pytest.raises(apsw.ConstraintError, match="aborted"):
        if through_cursor:
            cursor = connection.open_cursor(CursorSpecification[Any](statement).batch_size(2))
            cursor.__next__()
        else:
            run(connection, statement)
    with pytest.raises(DrivineError, match=ROLLED_BACK):
        run(connection, "INSERT INTO t (v) VALUES ('after')")
    connection.rollback_transaction()
    assert values(connection) == []
