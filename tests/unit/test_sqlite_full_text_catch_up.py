"""
A SQLite full-text index is an FTS5 table of its label's nodes' words, which the node table's triggers, SQL alone, only
queue a node's words for: a search that reads it catches it up first, as the shared module's plan says
(liberation-data/drivine-cypher-spec#834). The plan's `behind` is read first, a plain read; only where it gives 1 are
its `catchUp` statements run, then the search, all three in one snapshot: a transaction of the search's own, begun
deferred before `behind`, or a savepoint of its own in a caller's. Where the catch-up can't write, on a file the
connection may only read, one another keeps locked, or one another wrote after the snapshot began, the search planned
with no FTS5 table runs in its place, in the same snapshot.

These run the host side over tables of their own, so they pass with a module before #834 as with one after: what the
module writes is pinned there, and search.yaml's `writes` run it on a store.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated, Any

import apsw
import pytest

from drivine import ModelRegistry, NodeFragment, NodeId
from drivine.annotation.full_text_index import FullTextIndex
from drivine.backend.graph_statement import FullTextCatchUp, GraphStatement
from drivine.backend.matching_search import MatchingSearch
from drivine.backend.sqlite import sqlite_extension
from drivine.backend.sqlite.sqlite_backend import SqliteBackend
from drivine.backend.sqlite.sqlite_graph import SqliteGraph
from drivine.connection.sqlite import sqlite_session
from drivine.connection.sqlite.sqlite_connection import SqliteConnection
from drivine.connection.sqlite.sqlite_connection_provider import SqliteConnectionProvider
from drivine.connection.sqlite.sqlite_session import SqliteSession
from drivine.cursor.cursor_specification import CursorSpecification
from drivine.cypher import shared_compiler
from drivine.cypher.shared_compiler import SearchIndex, SearchPlan, full_text_search
from drivine.drivine_error import DrivineError
from drivine.query.query_specification import QuerySpecification

SETUP = [
    "CREATE TABLE side (nid INTEGER PRIMARY KEY, w TEXT)",
    "CREATE TABLE side_q (nid INTEGER PRIMARY KEY)",
    "INSERT INTO side_q (nid) VALUES (1)",
]
"""A stand-in for an index's side table and its queue, the node table's triggers having queued node 1."""

BEHIND = "SELECT EXISTS (SELECT 1 FROM side_q)"
CATCH_UP = (
    "DELETE FROM side WHERE nid IN (SELECT nid FROM side_q)",
    "INSERT INTO side (nid, w) SELECT nid, 'caught up' FROM side_q",
    "DELETE FROM side_q",
)
SEARCH = "SELECT 'indexed' AS read, (SELECT COUNT(*) FROM side) AS held"
WITHOUT = "SELECT 'unindexed' AS read, (SELECT COUNT(*) FROM side) AS held"


def replanned() -> tuple[str, Any]:
    return WITHOUT, {}


@pytest.fixture
def path(tmp_path: Path) -> str:
    file = str(tmp_path / "graph.db")
    connection = apsw.Connection(file)
    try:
        connection.execute("PRAGMA journal_mode = WAL").close()
        for statement in SETUP:
            connection.execute(statement).close()
    finally:
        connection.close()
    return file


@pytest.fixture
def session(path: str) -> Iterator[SqliteSession]:
    opened = SqliteSession(path)
    yield opened
    opened.close()


def queued(session: SqliteSession) -> int:
    return session.query("SELECT COUNT(*) AS n FROM side_q", {})[0]["n"]


class TestThePlan:
    def test_a_plan_that_reads_the_fts5_table_carries_its_check_and_its_catch_up_and_one_that_does_not_neither(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        answers = [
            {"sql": "SELECT 1", "parameters": {}, "warnings": [], "catchUp": list(CATCH_UP), "behind": BEHIND},
            {"sql": "SELECT 2", "parameters": {}, "warnings": []},
        ]
        asked: list[dict[str, Any]] = []

        def compile_(request: str) -> str:
            asked.append(json.loads(request))
            return json.dumps(answers[len(asked) - 1])

        monkeypatch.setattr(shared_compiler, "_compile", compile_)
        indexed = full_text_search("SQLITE", "g", ["Doc"], ["body"], "kiwi", SearchIndex(fts5="drivine_ft_Doc_body"))
        assert indexed == SearchPlan("SELECT 1", {}, BEHIND, CATCH_UP)
        assert asked[0]["search"]["index"] == {"fts5": "drivine_ft_Doc_body"}
        assert full_text_search("SQLITE", "g", ["Doc"], ["body"], "kiwi") == SearchPlan("SELECT 2", {})
        assert "index" not in asked[1]["search"]

    @pytest.mark.parametrize(
        "answer", [{"behind": BEHIND}, {"catchUp": list(CATCH_UP)}], ids=["a check alone", "a catch-up alone"]
    )
    def test_a_plan_with_a_check_and_no_catch_up_or_the_other_way_round_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any]
    ):
        monkeypatch.setattr(shared_compiler, "_compile", lambda _: json.dumps({"sql": "SELECT 1", **answer}))
        with pytest.raises(DrivineError, match="catch-up without its check, or one alone"):
            full_text_search("SQLITE", "g", ["Doc"], ["body"], "kiwi", SearchIndex(fts5="t"))


class Doc(NodeFragment, labels=["Doc"]):
    id: Annotated[str, NodeId()]
    body: Annotated[str, FullTextIndex()]


class TestTheBackend:
    @staticmethod
    def planned(monkeypatch: pytest.MonkeyPatch) -> list[SearchIndex | None]:
        """Plans with a catch-up where the index names an FTS5 table, and without one where it doesn't."""
        indexes: list[SearchIndex | None] = []

        def plan(*args: Any) -> SearchPlan:
            index: SearchIndex | None = args[5] if len(args) > 5 else None
            indexes.append(index)
            if index is not None and index.fts5 is not None:
                return SearchPlan("SELECT 1 AS nid, 1.0 AS score", {"_cy_ft0": "a"}, BEHIND, CATCH_UP)
            return SearchPlan("SELECT 2 AS nid, 1.0 AS score", {"_cy_ft0": "b"})

        monkeypatch.setattr("drivine.backend.sqlite.sqlite_search.full_text_search", plan)
        return indexes

    def test_a_search_that_reads_the_fts5_table_carries_its_catch_up_and_the_search_planned_without_it(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        indexes = self.planned(monkeypatch)
        target = ModelRegistry().fragment(Doc)
        search = MatchingSearch("Doc", ("body",), 5, text="kiwi", index=SearchIndex(fts5="drivine_ft_Doc_body"))
        statement = SqliteBackend(SqliteGraph()).matching(target, search)
        assert statement.catch_up is not None
        assert (statement.catch_up.behind, statement.catch_up.statements) == (BEHIND, CATCH_UP)
        assert "SELECT 1 AS nid" in statement.text and statement.bindings["_cy_ft0"] == "a"
        assert indexes == [SearchIndex(fts5="drivine_ft_Doc_body")]
        # Planned again only when it is asked for, with no FTS5 table.
        without = statement.catch_up.without()
        assert indexes[1:] == [None]
        assert without.catch_up is None
        assert "SELECT 2 AS nid" in without.text and without.bindings["_cy_ft0"] == "b"
        # The spec carries it to the connection.
        assert statement.spec().full_text_catch_up is statement.catch_up

    def test_a_search_that_reads_no_fts5_table_carries_no_catch_up(self, monkeypatch: pytest.MonkeyPatch):
        self.planned(monkeypatch)
        target = ModelRegistry().fragment(Doc)
        statement = SqliteBackend(SqliteGraph()).matching(target, MatchingSearch("Doc", ("body",), 5, text="kiwi"))
        assert statement.catch_up is None
        assert statement.spec().full_text_catch_up is None

    def test_an_fts5_table_is_found_where_the_module_looks_it_up_and_none_where_it_looks_up_none(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        backend = SqliteBackend(SqliteGraph())
        monkeypatch.setattr(
            "drivine.backend.sqlite.sqlite_backend.full_text_index_lookup",
            lambda *_: SearchPlan("SELECT object_name FROM drivine_catalog WHERE label = $_cy_ft0", {"_cy_ft0": "Doc"}),
        )
        lookup = backend.full_text_index("Doc", ["body"])
        assert lookup is not None
        assert lookup.statement.bindings == {"_cy_ft0": "Doc"}
        assert lookup.found(["drivine_ft_Doc_body"]) == SearchIndex(fts5="drivine_ft_Doc_body")
        assert lookup.found([]) == SearchIndex()
        monkeypatch.setattr("drivine.backend.sqlite.sqlite_backend.full_text_index_lookup", lambda *_: None)
        assert backend.full_text_index("Doc", ["body"]) is None


class TestTheSession:
    def test_a_table_that_is_not_behind_is_searched_with_no_catch_up_and_no_write_lock(
        self, path: str, session: SqliteSession
    ):
        session.execute("DELETE FROM side_q", {}).close()
        writer = apsw.Connection(path)
        writer.execute("BEGIN IMMEDIATE").close()
        try:
            # Another connection holds the write lock: a search that only reads isn't kept waiting for it.
            found = session.searched(SEARCH, {}, BEHIND, CATCH_UP, replanned)
        finally:
            writer.execute("ROLLBACK").close()
            writer.close()
        assert found == [{"read": "indexed", "held": 0}]
        assert not session.in_transaction

    def test_a_table_that_is_behind_is_caught_up_and_then_searched_in_one_transaction(
        self, session: SqliteSession, monkeypatch: pytest.MonkeyPatch
    ):
        statements: list[str] = []
        execute = session.execute

        def traced(statement: str, parameters: Any) -> Any:
            statements.append(statement)
            return execute(statement, parameters)

        # The session's own statements, and those it runs on the connection itself: the check, BEGIN and COMMIT.
        monkeypatch.setattr(session, "execute", traced)
        session.connection.exec_trace = lambda _cursor, sql, _bindings: statements.append(sql.strip()) or True
        found = session.searched(SEARCH, {}, BEHIND, CATCH_UP, replanned)
        session.connection.exec_trace = None
        assert statements == [
            "BEGIN DEFERRED",
            BEHIND,
            f"SAVEPOINT {sqlite_session.CATCH_UP_SAVEPOINT}",
            *CATCH_UP,
            f"RELEASE {sqlite_session.CATCH_UP_SAVEPOINT}",
            SEARCH,
            "COMMIT",
        ]
        assert found == [{"read": "indexed", "held": 1}]
        assert queued(session) == 0
        assert not session.in_transaction

    def test_a_catch_up_on_a_file_the_connection_may_only_read_is_given_up_for_the_search_without_the_table(
        self, session: SqliteSession
    ):
        session.execute("PRAGMA query_only = 1", {}).close()
        found = session.searched(SEARCH, {}, BEHIND, CATCH_UP, replanned)
        assert found == [{"read": "unindexed", "held": 0}]
        assert queued(session) == 1
        assert not session.in_transaction

    def test_a_catch_up_on_a_file_opened_read_only_is_given_up_for_the_search_without_the_table(
        self, path: str, session: SqliteSession, monkeypatch: pytest.MonkeyPatch
    ):
        # A file the user may only read is opened so by SQLite itself; here it is asked for.
        opened = apsw.Connection(path, flags=apsw.SQLITE_OPEN_READONLY)
        monkeypatch.setattr(session, "connection", opened)
        try:
            assert session.searched(SEARCH, {}, BEHIND, CATCH_UP, replanned) == [{"read": "unindexed", "held": 0}]
        finally:
            opened.close()

    def test_a_catch_up_on_a_file_another_connection_keeps_locked_is_given_up_at_once_for_the_search_without_the_table(
        self, path: str, monkeypatch: pytest.MonkeyPatch
    ):
        session = SqliteSession(path, busy_timeout=5_000)
        timeouts: list[int] = []
        query = session.query

        def timed(statement: str, parameters: Any) -> Any:
            timeouts.append(session._first_value("PRAGMA busy_timeout"))  # pyright: ignore[reportPrivateUsage]
            return query(statement, parameters)

        monkeypatch.setattr(session, "query", timed)
        writer = apsw.Connection(path)
        writer.execute("BEGIN IMMEDIATE").close()
        try:
            started = time.monotonic()
            found = session.searched(SEARCH, {}, BEHIND, CATCH_UP, replanned)
            took = time.monotonic() - started
        finally:
            writer.execute("ROLLBACK").close()
            writer.close()
        try:
            assert found == [{"read": "unindexed", "held": 0}]
            # The catch-up doesn't wait the busy timeout out; the search planned again reads with it.
            assert took < 1.0
            assert timeouts == [5_000]
            assert session._first_value("PRAGMA busy_timeout") == 5_000  # pyright: ignore[reportPrivateUsage]
            assert queued(session) == 1
            assert not session.in_transaction
        finally:
            session.close()

    def test_the_busy_timeout_is_the_connections_own_again_after_a_catch_up_that_writes_and_one_that_fails(
        self, path: str
    ):
        session = SqliteSession(path, busy_timeout=4_000)
        try:
            with pytest.raises(apsw.SQLError, match="no such function"):
                session.searched(SEARCH, {}, BEHIND, ("SELECT drivine_no_such(1)",), replanned)
            assert session._first_value("PRAGMA busy_timeout") == 4_000  # pyright: ignore[reportPrivateUsage]
            assert session.searched(SEARCH, {}, BEHIND, CATCH_UP, replanned) == [{"read": "indexed", "held": 1}]
            assert session._first_value("PRAGMA busy_timeout") == 4_000  # pyright: ignore[reportPrivateUsage]
        finally:
            session.close()

    @pytest.mark.parametrize(
        "error",
        [apsw.BusyError("database is locked"), apsw.LockedError("database table is locked")],
        ids=["SQLITE_BUSY", "SQLITE_LOCKED"],
    )
    def test_a_catch_up_turned_away_for_a_lock_of_either_kind_is_given_up_for_the_search_without_the_table(
        self, session: SqliteSession, monkeypatch: pytest.MonkeyPatch, error: apsw.Error
    ):
        execute = session.execute

        def refused(statement: str, parameters: Any) -> Any:
            if statement == CATCH_UP[1]:
                raise error
            return execute(statement, parameters)

        monkeypatch.setattr(session, "execute", refused)
        assert session.searched(SEARCH, {}, BEHIND, CATCH_UP, replanned) == [{"read": "unindexed", "held": 0}]
        assert queued(session) == 1
        assert not session.in_transaction

    def test_within_a_transaction_a_catch_up_that_fails_is_undone_and_leaves_the_transaction_as_it_was(
        self, session: SqliteSession
    ):
        session.begin()
        session.execute("INSERT INTO side (nid, w) VALUES (7, 'written before')", {}).close()
        refused = "CREATE TEMP TRIGGER no8 BEFORE INSERT ON side WHEN new.nid = 8 BEGIN SELECT RAISE(ABORT, 'no'); END"
        session.execute(refused, {}).close()
        # Its second statement fails: the first, which emptied the side table of the queued node, is undone with it.
        with pytest.raises(apsw.ConstraintError):
            session.searched(SEARCH, {}, BEHIND, (CATCH_UP[0], "INSERT INTO side (nid, w) VALUES (8, 'x')"), replanned)
        assert session.in_transaction
        # And one turned away as the file may only be read leaves it as it was too, for the search without the table.
        session.execute("PRAGMA query_only = 1", {}).close()
        found = session.searched(SEARCH, {}, BEHIND, CATCH_UP, replanned)
        session.execute("PRAGMA query_only = 0", {}).close()
        assert found == [{"read": "unindexed", "held": 1}]
        assert queued(session) == 1
        session.commit()
        assert session.query("SELECT nid, w FROM side", {}) == [{"nid": 7, "w": "written before"}]

    def test_within_a_transaction_a_catch_up_that_fails_as_sqlite_rolls_the_transaction_back_is_raised_as_itself(
        self, session: SqliteSession
    ):
        session.begin()
        # As SQLite rolls a transaction back on a full disk: no savepoint is left to roll back to.
        with pytest.raises(apsw.SQLError, match="no such function: drivine_no_such"):
            session.searched(SEARCH, {}, BEHIND, ("ROLLBACK", "SELECT drivine_no_such(1)"), replanned)
        session.rollback()
        assert not session.in_transaction

    def test_within_a_transaction_a_catch_up_is_run_under_a_savepoint_and_the_search_reads_what_it_wrote(
        self, session: SqliteSession
    ):
        session.begin()
        found = session.searched(SEARCH, {}, BEHIND, CATCH_UP, replanned)
        assert found == [{"read": "indexed", "held": 1}]
        session.rollback()
        # Rolled back with the transaction it ran in.
        assert queued(session) == 1

    def test_a_write_that_changes_nothing_between_the_check_and_the_search_never_drops_an_unchanged_node(
        self, path: str, session: SqliteSession, monkeypatch: pytest.MonkeyPatch
    ):
        # As the node table's triggers do: a write to a node of the label takes it out of the side table and queues it,
        # though it changes none of the node's text.
        setup = apsw.Connection(path)
        for statement in (
            "DELETE FROM side_q",
            "INSERT INTO side (nid, w) VALUES (1, 'kiwi')",
            "CREATE TABLE node (nid INTEGER PRIMARY KEY, extra TEXT)",
            "INSERT INTO node (nid) VALUES (1)",
            "CREATE TRIGGER node_u AFTER UPDATE ON node BEGIN DELETE FROM side WHERE nid = old.nid; "
            "INSERT OR IGNORE INTO side_q (nid) VALUES (old.nid); END",
        ):
            setup.execute(statement).close()
        first_value = session._first_value  # pyright: ignore[reportPrivateUsage]

        def checked_then_written(statement: str) -> Any:
            found = first_value(statement)
            if statement == BEHIND:
                # Another connection's write lands after the check gave 0, before the search reads.
                setup.execute("UPDATE node SET extra = 'x' WHERE nid = 1").close()
            return found

        monkeypatch.setattr(session, "_first_value", checked_then_written)
        try:
            found = session.searched("SELECT nid FROM side", {}, BEHIND, CATCH_UP, replanned)
        finally:
            setup.close()
        # Read in the check's snapshot, the node the write never changed is found; the next search catches it up.
        assert found == [{"nid": 1}]
        assert not session.in_transaction
        monkeypatch.undo()
        assert session.searched("SELECT nid FROM side", {}, BEHIND, CATCH_UP, replanned) == [{"nid": 1}]
        assert queued(session) == 0

    def test_a_catch_up_turned_away_as_another_connection_wrote_after_the_check_falls_back_in_the_same_snapshot(
        self, path: str, session: SqliteSession, monkeypatch: pytest.MonkeyPatch
    ):
        writer = apsw.Connection(path)
        first_value = session._first_value  # pyright: ignore[reportPrivateUsage]
        failures: list[apsw.Error] = []

        def checked_then_written(statement: str) -> Any:
            found = first_value(statement)
            if statement == BEHIND:
                # Committed after the check read: the snapshot it began is no longer the file's latest.
                writer.execute("INSERT INTO side (nid, w) VALUES (9, 'written after')").close()
            return found

        execute = session.execute

        def kept(statement: str, parameters: Any) -> Any:
            try:
                return execute(statement, parameters)
            except apsw.Error as error:
                failures.append(error)
                raise

        monkeypatch.setattr(session, "_first_value", checked_then_written)
        monkeypatch.setattr(session, "execute", kept)
        try:
            found = session.searched(SEARCH, {}, BEHIND, CATCH_UP, replanned)
        finally:
            writer.close()
        # SQLITE_BUSY_SNAPSHOT, at once; the search without the table reads the snapshot the check read.
        assert [type(it) for it in failures] == [apsw.BusyError]
        assert found == [{"read": "unindexed", "held": 0}]
        assert not session.in_transaction
        assert queued(session) == 1
        assert session.query("SELECT COUNT(*) AS n FROM side", {}) == [{"n": 1}]

    def test_a_callers_transaction_goes_on_after_a_search_falls_back_within_it(
        self, session: SqliteSession, monkeypatch: pytest.MonkeyPatch
    ):
        execute = session.execute

        def locked_out(statement: str, parameters: Any) -> Any:
            if statement == CATCH_UP[1]:
                raise apsw.LockedError("database table is locked")
            return execute(statement, parameters)

        session.begin()
        session.execute("INSERT INTO side (nid, w) VALUES (7, 'before')", {}).close()
        monkeypatch.setattr(session, "execute", locked_out)
        assert session.searched(SEARCH, {}, BEHIND, CATCH_UP, replanned) == [{"read": "unindexed", "held": 1}]
        monkeypatch.undo()
        assert session.in_transaction
        # The search's savepoints are ended, and what the caller wrote, before and after, commits.
        for savepoint in (sqlite_session.SEARCH_SAVEPOINT, sqlite_session.CATCH_UP_SAVEPOINT):
            with pytest.raises(apsw.SQLError, match="no such savepoint"):
                session.execute(f"RELEASE {savepoint}", {}).close()
        session.execute("INSERT INTO side (nid, w) VALUES (8, 'after')", {}).close()
        session.commit()
        assert session.query("SELECT nid FROM side ORDER BY nid", {}) == [{"nid": 7}, {"nid": 8}]
        assert queued(session) == 1

    def test_a_catch_up_that_fails_otherwise_is_raised_not_given_up(self, session: SqliteSession):
        with pytest.raises(apsw.SQLError, match="no such function: drivine_no_such"):
            session.searched(SEARCH, {}, BEHIND, ("SELECT drivine_no_such(1)",), replanned)
        assert queued(session) == 1
        assert not session.in_transaction

    @staticmethod
    def ended_by_sqlite(session: SqliteSession, monkeypatch: pytest.MonkeyPatch) -> None:
        """
        The catch-up turned away as busy, SQLite having ended the transaction it ran in as it failed: seen by the
        session as a statement of its own that fails so is, and kept as what ended it.
        """
        execute = session.execute

        def ended() -> Any:
            session.connection.execute("ROLLBACK").close()
            raise apsw.BusyError("database is locked")

        def busy_and_ended(statement: str, parameters: Any) -> Any:
            if statement == CATCH_UP[1]:
                return session._guarded(ended)  # pyright: ignore[reportPrivateUsage]
            return execute(statement, parameters)

        monkeypatch.setattr(session, "execute", busy_and_ended)

    def test_a_search_whose_own_transaction_sqlite_ended_as_the_catch_up_couldnt_write_falls_back_in_a_new_one(
        self, session: SqliteSession, monkeypatch: pytest.MonkeyPatch
    ):
        self.ended_by_sqlite(session, monkeypatch)
        statements: list[str] = []
        session.connection.exec_trace = lambda _cursor, sql, _bindings: statements.append(sql.strip()) or True
        found = session.searched(SEARCH, {}, BEHIND, CATCH_UP, replanned)
        session.connection.exec_trace = None
        assert found == [{"read": "unindexed", "held": 0}]
        # The index-less plan reads in a new transaction of its own, where SQLite ended the first, then commits.
        assert statements[-3:] == ["ROLLBACK", "BEGIN DEFERRED", "COMMIT"]
        assert not session.connection.in_transaction
        assert not session.in_transaction
        assert queued(session) == 1

    def test_a_fallback_that_fails_in_the_new_transaction_rolls_it_back_and_leaves_the_session_usable(
        self, session: SqliteSession, monkeypatch: pytest.MonkeyPatch
    ):
        self.ended_by_sqlite(session, monkeypatch)
        with pytest.raises(DrivineError, match="the fallback failed"):
            session.searched(SEARCH, {}, BEHIND, CATCH_UP, lambda: ("SELECT drivine_fail('the fallback failed')", {}))
        monkeypatch.undo()
        assert not session.connection.in_transaction
        assert not session.in_transaction
        assert session.searched(SEARCH, {}, BEHIND, CATCH_UP, replanned) == [{"read": "indexed", "held": 1}]

    def test_a_callers_transaction_sqlite_ended_as_the_catch_up_couldnt_write_is_raised_not_hidden(
        self, session: SqliteSession, monkeypatch: pytest.MonkeyPatch
    ):
        session.begin()
        session.execute("INSERT INTO side (nid, w) VALUES (7, 'before')", {}).close()
        self.ended_by_sqlite(session, monkeypatch)
        with pytest.raises(apsw.BusyError):
            session.searched(SEARCH, {}, BEHIND, CATCH_UP, replanned)
        monkeypatch.undo()
        assert not session.connection.in_transaction
        session.rollback()
        assert not session.in_transaction
        # What the caller wrote went with its transaction.
        assert session.query("SELECT COUNT(*) AS n FROM side", {}) == [{"n": 0}]
        assert queued(session) == 1

    def test_a_search_whose_own_transaction_sqlite_refuses_to_commit_is_rolled_back_not_left_open(
        self, session: SqliteSession
    ):
        session.execute(
            "CREATE TABLE owned (nid INTEGER REFERENCES side (nid) DEFERRABLE INITIALLY DEFERRED)", {}
        ).close()
        # A deferred foreign key the catch-up breaks is refused at COMMIT, which leaves the transaction open.
        with pytest.raises(apsw.ConstraintError, match="FOREIGN KEY"):
            session.searched(SEARCH, {}, BEHIND, (*CATCH_UP, "INSERT INTO owned (nid) VALUES (99)"), replanned)
        assert not session.connection.in_transaction
        assert not session.in_transaction
        assert queued(session) == 1


class TestTheConnection:
    async def test_a_search_the_catch_up_cant_write_for_runs_planned_again_with_its_values_and_its_page(
        self, tmp_path: Path
    ):
        provider = SqliteConnectionProvider("catch-up", str(tmp_path / "graph.db"))
        connection = await provider.connect()
        assert isinstance(connection, SqliteConnection)
        try:
            for statement in SETUP:
                await connection.query(QuerySpecification(statement))
            planned_again = GraphStatement(
                "SELECT x.value AS v FROM json_each($_cy_ft0) x WHERE x.value <> $user ORDER BY x.value",
                {"_cy_ft0": "[1, 2, 3, 4]"},
            )
            statement = GraphStatement(
                "SELECT 'indexed' AS v WHERE $user = 0",
                {"_cy_ft0": "not this", "user": 2},
                catch_up=FullTextCatchUp(BEHIND, CATCH_UP, lambda: planned_again),
            )
            await connection.start_transaction()
            connection.session.execute("PRAGMA query_only = 1", {}).close()
            rows = await connection.query(statement.spec().limit(2))
            connection.session.execute("PRAGMA query_only = 0", {}).close()
            # The caller's value, the search planned again's own, and the page asked for.
            assert rows == [{"v": 1}, {"v": 3}]
            caught_up = await connection.query(statement.spec({"user": 0}))
            assert caught_up == [{"v": "indexed"}]
            await connection.commit_transaction()
            assert await connection.query(QuerySpecification("SELECT COUNT(*) AS n FROM side_q")) == [{"n": 0}]
        finally:
            await connection.release()
            await provider.end()

    async def test_the_statement_logged_on_a_catch_up_that_cant_write_is_the_search_planned_again(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ):
        provider = SqliteConnectionProvider("catch-up", str(tmp_path / "graph.db"))
        connection = await provider.connect()
        assert isinstance(connection, SqliteConnection)
        try:
            for statement in SETUP:
                await connection.query(QuerySpecification(statement))
            statement = GraphStatement(
                SEARCH, catch_up=FullTextCatchUp(BEHIND, CATCH_UP, lambda: GraphStatement(WITHOUT, {"_cy_ft0": 1}))
            )
            connection.session.execute("PRAGMA query_only = 1", {}).close()
            with caplog.at_level(logging.DEBUG, logger="drivine.statements"):
                assert await connection.query(statement.spec()) == [{"read": "unindexed", "held": 0}]
            logged = [it.getMessage() for it in caplog.records if it.name == "drivine.statements"]
            assert len(logged) == 1
            assert WITHOUT in logged[0]
            assert "'_cy_ft0': 1" in logged[0]
            assert SEARCH not in logged[0]
        finally:
            await connection.release()
            await provider.end()

    async def test_a_cursor_over_a_search_that_reads_the_fts5_table_is_refused_as_it_wouldnt_catch_the_table_up(
        self, tmp_path: Path
    ):
        provider = SqliteConnectionProvider("catch-up", str(tmp_path / "graph.db"))
        connection = await provider.connect()
        assert isinstance(connection, SqliteConnection)
        try:
            for statement in SETUP:
                await connection.query(QuerySpecification(statement))
            cursor = CursorSpecification[Any](SEARCH)
            cursor.full_text_catch_up = FullTextCatchUp(BEHIND, CATCH_UP, lambda: GraphStatement(WITHOUT))
            with pytest.raises(DrivineError, match="catches the table up before it runs, which a cursor doesn't"):
                await connection.open_cursor(cursor)
            assert await connection.query(QuerySpecification("SELECT COUNT(*) AS n FROM side_q")) == [{"n": 1}]
        finally:
            await connection.release()
            await provider.end()


class TestTheHost:
    def test_the_floor_drivine_keeps_sqlite_at_is_past_the_one_an_fts5_table_needs_and_apsws_sqlite_has_fts5(self):
        # contentless_delete, which the side table is made with, came in SQLite 3.43: an older one fails as the index
        # is made, loudly (the module's Bm25.countsByIndex). Drivine refuses an older SQLite than 3.53.2 as it opens.
        assert sqlite_session.MINIMUM_VERSION >= (3, 43, 0)
        assert "ENABLE_FTS5" in apsw.compile_options

    def test_drivine_fail_is_registered_as_not_deterministic_as_a_failure_is_no_value_to_work_out_ahead(
        self, session: SqliteSession
    ):
        # An FTS5 search fails by drivine_fail('…') of constant text where the label's figures are gone. SQLite doesn't
        # work it out ahead in the shape the module writes, so this is a guard: a failure is no value to work out ahead
        # of the row that needs it, so the function is registered as not deterministic.
        [flags] = session.query("SELECT flags FROM pragma_function_list WHERE name = 'drivine_fail' AND narg = 1", {})
        assert flags["flags"] & apsw.SQLITE_DETERMINISTIC == 0

    def test_the_modules_extension_gives_a_texts_words_as_an_fts5_table_holds_them(self):
        connection = apsw.Connection(":memory:")
        try:
            sqlite_extension.load(connection)
            found = connection.execute(
                "SELECT drivine_fts_words('Graph DATABASES'), drivine_fts_words(NULL), drivine_fts_words(' -- ')"
            ).fetchall()
            assert found == [("6772617068 646174616261736573", "", "")]
        finally:
            connection.close()
