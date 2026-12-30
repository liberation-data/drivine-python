"""
A SQLite connection's account of its transaction is SQLite's own (liberation-data/drivine-python#689, ports of
liberation-data/drivine#1019 and #1020): a transaction SQLite rolled back itself refuses the rest of its unit of
work, and a connection is never pooled inside a transaction.
"""

from typing import Any

import apsw
import pytest

from drivine import DrivineError, PersistenceManager, QuerySpecification, transactional
from drivine.connection.connection import Connection
from drivine.connection.sqlite.sqlite_connection import SqliteConnection
from drivine.connection.sqlite.sqlite_connection_provider import SqliteConnectionProvider
from drivine.cursor.cursor_specification import CursorSpecification
from drivine.query.statement import cypher_statement

ABORTING = (
    "CREATE TABLE t (v TEXT)",
    "CREATE TRIGGER t_abort BEFORE INSERT ON t WHEN NEW.v = 'abort' BEGIN SELECT RAISE(ROLLBACK, 'aborted'); END",
)
"""A table whose trigger has SQLite roll the transaction back itself, as a full disk does, for a value of 'abort'."""

ROLLED_BACK = "rolled back by SQLite when a statement of it failed"


async def run(connection: Connection, statement: str) -> list[Any]:
    return await connection.query(QuerySpecification[Any](statement))


async def values(connection: Connection) -> list[str]:
    return [it["v"] for it in await run(connection, "SELECT v FROM t ORDER BY rowid")]


@pytest.fixture
async def provider(path: str):
    provider = SqliteConnectionProvider("sqlite", path, pool_max=1)
    try:
        yield provider
    finally:
        await provider.end()


@pytest.fixture
async def connection(provider: SqliteConnectionProvider):
    connection = await provider.connect()
    for statement in ABORTING:
        await run(connection, statement)
    try:
        yield connection
    finally:
        await connection.release()


async def test_after_sqlite_rolls_a_transaction_back_itself_its_later_statements_and_its_commit_are_refused(connection):
    await connection.start_transaction()
    await run(connection, "INSERT INTO t (v) VALUES ('a')")
    with pytest.raises(Exception, match="aborted"):
        await run(connection, "INSERT INTO t (v) VALUES ('abort')")
    # Run on, it would be committed at once, in autocommit, and the rollback would undo none of it.
    with pytest.raises(DrivineError, match=ROLLED_BACK) as refused:
        await run(connection, "INSERT INTO t (v) VALUES ('after')")
    assert "aborted" in str(refused.value)
    with pytest.raises(DrivineError, match=ROLLED_BACK):
        await connection.commit_transaction()
    await connection.rollback_transaction()
    assert await values(connection) == []
    await connection.start_transaction()
    await run(connection, "INSERT INTO t (v) VALUES ('ok')")
    await connection.commit_transaction()
    assert await values(connection) == ["ok"]


async def test_a_transaction_sqlite_rolls_back_for_a_full_disk_refuses_its_later_statements_too(connection):
    await run(connection, "CREATE TABLE big (b BLOB)")
    [row] = await run(connection, "PRAGMA page_count")
    await run(connection, f"PRAGMA max_page_count = {row['page_count'] + 2}")
    await connection.start_transaction()
    await run(connection, "INSERT INTO t (v) VALUES ('a')")
    with pytest.raises(Exception, match="full"):
        await run(connection, "INSERT INTO big (b) VALUES (zeroblob(1000000))")
    with pytest.raises(DrivineError, match=ROLLED_BACK):
        await run(connection, "INSERT INTO t (v) VALUES ('after')")
    await connection.rollback_transaction()
    assert await values(connection) == []


async def test_a_transaction_sqlite_rolled_back_keeps_none_of_its_writes_through_the_persistence_manager(
    pm: PersistenceManager,
):
    for statement in ABORTING:
        await pm.execute(QuerySpecification[Any](statement))

    @transactional()
    async def caught() -> None:
        await pm.execute(QuerySpecification[Any]("INSERT INTO t (v) VALUES ('a')"))
        try:
            await pm.execute(QuerySpecification[Any]("INSERT INTO t (v) VALUES ('abort')"))
        except Exception:
            pass
        await pm.execute(QuerySpecification[Any](cypher_statement("MERGE (n:Kept {id: 1}) RETURN n.id")))

    # The transaction refuses what follows a failure inside it, caught or not, before the session's own refusal would.
    with pytest.raises(DrivineError, match=f"because of an earlier failure|{ROLLED_BACK}"):
        await caught()
    assert await pm.query(QuerySpecification[Any]("SELECT COUNT(*) AS n FROM t")) == [{"n": 0}]
    assert await pm.query(QuerySpecification[Any](cypher_statement("MATCH (n:Kept) RETURN count(n)"))) == [0]


async def test_a_failed_commit_released_at_once_is_rolled_back_and_its_connection_pooled_outside_a_transaction(
    provider: SqliteConnectionProvider,
):
    connection = await provider.connect()
    for statement in (
        "CREATE TABLE parent (id INTEGER PRIMARY KEY)",
        "CREATE TABLE child (parent INTEGER REFERENCES parent (id) DEFERRABLE INITIALLY DEFERRED)",
    ):
        await run(connection, statement)
    await connection.start_transaction()
    await run(connection, "INSERT INTO child (parent) VALUES (1)")
    with pytest.raises(Exception, match="FOREIGN KEY"):
        await connection.commit_transaction()
    # SQLite is still in the transaction: the connection says so, and release ends it.
    assert isinstance(connection, SqliteConnection)
    assert connection.session.in_transaction
    await connection.release()
    assert not connection.session.in_transaction
    again = await provider.connect()
    try:
        assert await run(again, "SELECT COUNT(*) AS n FROM child") == [{"n": 0}]
        await again.start_transaction()
        await again.rollback_transaction()
    finally:
        await again.release()


async def test_a_connection_whose_cursor_fails_to_close_is_still_rolled_back_as_it_is_released(
    provider: SqliteConnectionProvider, monkeypatch: pytest.MonkeyPatch
):
    connection = await provider.connect()
    for statement in ABORTING:
        await run(connection, statement)
    await connection.start_transaction()
    await run(connection, "INSERT INTO t (v) VALUES ('a')")
    cursor = await connection.open_cursor(CursorSpecification[Any]("SELECT v FROM t").batch_size(1))

    async def failing() -> None:
        raise RuntimeError("close failed")

    monkeypatch.setattr(cursor, "close", failing)
    with pytest.raises(RuntimeError, match="close failed"):
        await connection.release()
    again = await provider.connect()
    try:
        assert await values(again) == []
        await again.start_transaction()
        await again.rollback_transaction()
    finally:
        await again.release()


async def test_a_session_sqlite_is_still_in_a_transaction_on_is_closed_rather_than_pooled(
    provider: SqliteConnectionProvider,
):
    connection = await provider.connect()
    assert isinstance(connection, SqliteConnection)
    session = connection.session
    await run(connection, ABORTING[0])
    await connection.start_transaction()
    await run(connection, "INSERT INTO t (v) VALUES ('a')")
    # SQLite refuses each ROLLBACK, and so stays in the transaction.
    session.connection.authorizer = lambda action, operation, *_: (
        apsw.SQLITE_DENY if action == apsw.SQLITE_TRANSACTION and operation == "ROLLBACK" else apsw.SQLITE_OK
    )
    with pytest.raises(apsw.AuthError):
        await connection.rollback_transaction()
    assert session.in_transaction
    await connection.release()
    again = await provider.connect()
    try:
        assert isinstance(again, SqliteConnection)
        assert again.session is not session
        assert await values(again) == []
        await again.start_transaction()
        await again.rollback_transaction()
    finally:
        await again.release()


async def test_a_statement_of_a_search_that_has_sqlite_roll_the_callers_transaction_back_refuses_what_follows(
    connection,
):
    assert isinstance(connection, SqliteConnection)
    await connection.start_transaction()
    # The search's check is run past `_guarded`, as its savepoints are: a write stands in for a read a full disk fails.
    with pytest.raises(apsw.ConstraintError, match="aborted"):
        connection.session.searched(
            "SELECT 1 AS n", {}, "INSERT INTO t (v) VALUES ('abort')", (), lambda: ("SELECT 1 AS n", {})
        )
    with pytest.raises(DrivineError, match=ROLLED_BACK):
        await run(connection, "INSERT INTO t (v) VALUES ('after')")
    await connection.rollback_transaction()
    assert await values(connection) == []


async def test_a_rollback_of_a_transaction_ended_unseen_is_raised_and_one_with_nothing_open_is_not(connection):
    assert isinstance(connection, SqliteConnection)
    await connection.rollback_transaction()
    await connection.start_transaction()
    # Ended where no statement of the session's saw it: the rollback says so rather than pass it over.
    connection.session.connection.execute("ROLLBACK").close()
    with pytest.raises(Exception, match="no transaction is active"):
        await connection.rollback_transaction()
    assert not connection.session.in_transaction


async def test_a_transaction_begun_and_committed_by_hand_is_taken_as_sqlite_has_it(connection):
    assert isinstance(connection, SqliteConnection)
    await run(connection, "BEGIN")
    assert connection.session.in_transaction
    await run(connection, "INSERT INTO t (v) VALUES ('a')")
    await run(connection, "COMMIT")
    assert not connection.session.in_transaction
    assert await values(connection) == ["a"]


async def test_after_sqlite_ends_a_transaction_its_reads_cursors_compiled_writes_searches_and_begin_are_refused(
    connection,
):
    assert isinstance(connection, SqliteConnection)
    session = connection.session
    await connection.start_transaction()
    await run(connection, "INSERT INTO t (v) VALUES ('a')")
    before = await connection.open_cursor(CursorSpecification[Any]("SELECT v FROM t").batch_size(1))
    with pytest.raises(Exception, match="aborted"):
        await run(connection, "INSERT INTO t (v) VALUES ('abort')")
    with pytest.raises(DrivineError, match=ROLLED_BACK):
        await run(connection, "SELECT v FROM t")
    with pytest.raises(DrivineError, match=ROLLED_BACK):
        await before.__anext__()
    with pytest.raises(DrivineError, match=ROLLED_BACK):
        await connection.open_cursor(CursorSpecification[Any]("SELECT v FROM t"))
    with pytest.raises(DrivineError, match=ROLLED_BACK):
        await connection.query(QuerySpecification[Any](cypher_statement("CREATE (n:Kept {id: 1}) RETURN n.id")))
    with pytest.raises(DrivineError, match=ROLLED_BACK):
        session.searched("SELECT 1 AS n", {}, "SELECT 1", ("SELECT 1",), lambda: ("SELECT 1 AS n", {}))
    with pytest.raises(DrivineError, match=ROLLED_BACK):
        await connection.start_transaction()
    await connection.rollback_transaction()
    assert await values(connection) == []
    assert await connection.query(QuerySpecification[Any](cypher_statement("MATCH (n:Kept) RETURN count(n)"))) == [0]


async def test_a_session_released_after_sqlite_ended_its_transaction_is_pooled_free_of_the_refusal(
    provider: SqliteConnectionProvider,
):
    connection = await provider.connect()
    assert isinstance(connection, SqliteConnection)
    session = connection.session
    for statement in ABORTING:
        await run(connection, statement)
    await connection.start_transaction()
    with pytest.raises(Exception, match="aborted"):
        await run(connection, "INSERT INTO t (v) VALUES ('abort')")
    # Released with no rollback, as a unit of work whose commit failed leaves a connection.
    await connection.release()
    again = await provider.connect()
    try:
        assert isinstance(again, SqliteConnection)
        assert again.session is session
        assert await values(again) == []
    finally:
        await again.release()


async def test_a_commit_that_sqlite_turns_into_a_rollback_refuses_what_follows(connection):
    assert isinstance(connection, SqliteConnection)
    await connection.start_transaction()
    await run(connection, "INSERT INTO t (v) VALUES ('a')")
    # A commit hook that answers true has SQLite roll back in place of committing, as a full disk at the commit does.
    connection.session.connection.set_commit_hook(lambda: True)
    with pytest.raises(apsw.ConstraintError):
        await connection.commit_transaction()
    connection.session.connection.set_commit_hook(None)
    with pytest.raises(DrivineError, match=ROLLED_BACK):
        await run(connection, "INSERT INTO t (v) VALUES ('after')")
    await connection.rollback_transaction()
    assert await values(connection) == []


@pytest.mark.parametrize("through_cursor", [False, True])
async def test_a_failure_at_a_later_row_that_has_sqlite_roll_the_transaction_back_refuses_what_follows(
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
    await connection.start_transaction()
    await run(connection, "INSERT INTO t (v) VALUES ('a')")
    with pytest.raises(apsw.ConstraintError, match="aborted"):
        if through_cursor:
            cursor = await connection.open_cursor(CursorSpecification[Any](statement).batch_size(2))
            await cursor.__anext__()
        else:
            await run(connection, statement)
    with pytest.raises(DrivineError, match=ROLLED_BACK):
        await run(connection, "INSERT INTO t (v) VALUES ('after')")
    await connection.rollback_transaction()
    assert await values(connection) == []
