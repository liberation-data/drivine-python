# apsw's stubs type a bytes value as collections.abc.Buffer, which Python 3.11 lacks: what they give is partly unknown.
# pyright: reportUnknownMemberType=false, reportUnknownArgumentType=false, reportUnknownVariableType=false
"""
A SQLite store's write floor (drivine-cypher-spec#255): a statement or a save that may write a moment in a time zone by
name raises it just before, in its transaction, with no record kept of a store raised (as drivine4j), so whatever undoes
the floor undoes the write too, and an earlier Drivine, which would write such a moment back at its offset alone, is
refused its updates there and goes on reading. Postgres and Oracle hold no such moment yet, and refuse it by name.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Annotated, Any

import apsw
import pytest

from drivine import (
    CursorSpecification,
    DatabaseRegistry,
    DatabaseType,
    DrivineError,
    NodeFragment,
    NodeId,
    PersistenceManager,
    PersistenceManagerFactory,
    StatelessGraphObjectManager,
    cypher_statement,
)
from drivine.backend.postgres.postgres_write_statement import PostgresWriteStatement
from drivine.backend.sql import value_layout
from drivine.backend.sql.value_layout import Held, TagText, raises_floor, write
from drivine.backend.sql.write_plan import WritePlan
from drivine.backend.sqlite.sqlite_graph import SqliteGraph
from drivine.backend.store_statements import store_statements
from drivine.connection.sqlite.sqlite_session import SqliteSession
from drivine.cypher.shared_compiler import compile_cypher
from drivine.query.query_specification import QuerySpecification

STOCKHOLM = "2020-06-01T12:00:00+02:00[Europe/Stockholm]"
ZONED = TagText(STOCKHOLM, "datetime")
"""A moment in a time zone by name, as a row gives it: a save or a parameter of it keeps its zone."""

OFFSET = TagText("2020-06-01T12:00:00+02:00", "datetime")
"""The same moment at its offset alone, which raises no floor."""

GRAPH = "drivine"
FLOOR = f"{GRAPH}_floor"


class Event(NodeFragment, labels=["Event"]):
    id: Annotated[str, NodeId()]
    at: Any = None


def floor_of(path: str) -> list[Any]:
    """The floor's row, read by a connection of SQLite's own; [] where the store has no floor."""
    connection = apsw.Connection(path)
    try:
        if not connection.execute(f"SELECT 1 FROM sqlite_master WHERE name = '{FLOOR}'").fetchall():
            return []
        return [row[0] for row in connection.execute(f"SELECT writes FROM {FLOOR}").fetchall()]
    finally:
        connection.close()


def session_at(path: str) -> SqliteSession:
    session = SqliteSession(path)
    session.ensure(SqliteGraph(GRAPH))
    return session


def drop_floor(session: SqliteSession) -> None:
    """The floor taken away behind the process's back: a statement that needs it raises it again."""
    for it in (f"DROP TRIGGER {FLOOR}_nu", f"DROP TRIGGER {FLOOR}_eu", f"DROP TABLE {FLOOR}"):
        session.connection.execute(it).close()


@pytest.fixture
async def registry(tmp_path: Path) -> AsyncIterator[DatabaseRegistry]:
    made = DatabaseRegistry()
    made.builder().database_type(DatabaseType.SQLITE).database_name(str(tmp_path / "graph.db")).register("sqlite")
    yield made
    await made.close()


@pytest.fixture
def pm(registry: DatabaseRegistry) -> PersistenceManager:
    return PersistenceManagerFactory(registry).get("sqlite")


class TestTheModulesAnswers:
    def test_sqlite_has_statements_that_raise_the_floor_and_a_gate_told_by_its_message(self):
        statements = store_statements("sqlite", GRAPH)
        assert statements.raise_floor is not None
        assert any(f"CREATE TABLE IF NOT EXISTS {FLOOR}" in it for it in statements.raise_floor)
        assert sum("drivine_writes_1()" in it for it in statements.raise_floor) == 2
        assert statements.gate is not None
        assert statements.gate.declaration == {"writes": 1, "function": "drivine_writes_1"}
        assert statements.gate.sqlite_floor_refusal == "no such function: drivine_writes_"

    @pytest.mark.parametrize("store", ["postgres", "oracle"])
    def test_postgres_and_oracle_have_no_floor_to_raise_and_no_refusal_told_by_its_message(self, store: Any):
        statements = store_statements(store, GRAPH)
        assert statements.raise_floor is None
        assert statements.gate is None or statements.gate.sqlite_floor_refusal is None

    def test_a_statement_that_writes_a_moment_in_a_zone_by_name_raises_the_floor_and_one_that_doesnt_raises_none(
        self,
    ):
        zoned = compile_cypher("CREATE (n:Event {at: $at})", {"at": ZONED}, "SQLITE", GRAPH)
        literal = compile_cypher(
            "CREATE (n:Event {at: datetime('2020-06-01T12:00[Europe/Stockholm]')})", {}, "SQLITE", GRAPH
        )
        plain = compile_cypher("CREATE (n:Event {at: $at})", {"at": OFFSET}, "SQLITE", GRAPH)
        read = compile_cypher("RETURN $at", {"at": ZONED}, "SQLITE", GRAPH)
        assert (zoned.raises_floor, literal.raises_floor, plain.raises_floor, read.raises_floor) == (
            True,
            True,
            False,
            False,
        )

    def test_postgres_and_oracle_compile_no_floor(self):
        for store in ("POSTGRES", "ORACLE"):
            assert not compile_cypher("CREATE (n:Event {at: $at})", {"at": OFFSET}, store, GRAPH).raises_floor


class TestASavesValue:
    def test_a_moment_in_a_zone_by_name_is_held_as_its_tag_with_its_zone_and_not_the_flag_and_raises_the_floor(self):
        held = write(ZONED, "sqlite")
        assert isinstance(held, Held)
        assert held.raises_floor
        assert "raisesFloor" not in held.text
        assert json.loads(held.text)["z"] == "Europe/Stockholm"
        # Within a map or a list too, as a save's properties and a plan's steps hold it.
        assert raises_floor({"set": {"at": held}}) and raises_floor([[held]])

    def test_a_moment_at_its_offset_alone_raises_none(self):
        held = write(OFFSET, "sqlite")
        assert isinstance(held, Held)
        assert not held.raises_floor
        assert not raises_floor({"set": {"at": held, "n": 1}})

    @pytest.mark.parametrize("store", ["postgres", "oracle"])
    def test_postgres_and_oracle_refuse_a_moment_in_a_zone_by_name_by_name(self, store: Any):
        with pytest.raises(DrivineError, match="A value can't be written in the store layout: .*Europe/Stockholm"):
            write(ZONED, store)

    def test_the_answer_is_cut_where_its_flag_begins_and_a_users_own_key_of_that_name_is_kept(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        # A value whose own text holds the key, at the end of its map, with the module's flag after it and without.
        answers = {
            "flagged": '{"value":{"k":1,"raisesFloor":1},"raisesFloor":1}',
            "plain": '{"value":{"k":1,"raisesFloor":1}}',
            "float": '{"value":[1.0,9e999]}',
        }

        def answer(request: dict[str, Any], _store: str) -> str:
            return answers[request["write"]]

        def as_given(value: Any) -> Any:
            return value

        def never_plain(_value: Any) -> bool:
            return False

        monkeypatch.setattr("drivine.cypher.shared_compiler.module_text", answer)
        monkeypatch.setattr("drivine.cypher.shared_compiler.written", as_given)
        monkeypatch.setattr(value_layout, "_plain", never_plain)
        assert write("flagged", "sqlite") == Held('{"k":1,"raisesFloor":1}')
        assert write("flagged", "sqlite").raises_floor
        assert write("plain", "sqlite") == Held('{"k":1,"raisesFloor":1}')
        assert not write("plain", "sqlite").raises_floor
        assert write("float", "sqlite") == Held("[1.0,9e999]")


class TestAPlan:
    @pytest.mark.parametrize("at, floor", [(ZONED, True), (OFFSET, False)])
    def test_a_patch_of_a_moment_in_a_zone_by_name_raises_the_floor_through_its_statement(self, at: Any, floor: bool):
        plan = WritePlan("sqlite")
        plan.patch(plan.shape(["Event"], "id"), "t:e1", "e1", "0", {"at": at}, [])
        statement = PostgresWriteStatement(
            "SELECT 1", planned=lambda _: (plan, None), reshaped=lambda rows, _: list[Any](rows)
        )
        assert (plan.raises_floor, statement.spec().raises_floor) == (floor, floor)


class TestTheSession:
    def test_the_floor_is_raised_before_each_statement_that_needs_it_whatever_took_it_away(self, tmp_path: Path):
        # No record is kept of a store raised, as in drivine4j: each statement that needs the floor raises it, so one
        # taken away behind the process's back is there again, from this session or another.
        path = str(tmp_path / "graph.db")
        session = session_at(path)
        try:
            session.query_writing("SELECT 1 AS one", {}, GRAPH)
            assert floor_of(path) == [1]
            drop_floor(session)
            session.query_writing("SELECT 1 AS one", {}, GRAPH)
            assert floor_of(path) == [1]
            drop_floor(session)
            other = SqliteSession(path)
            try:
                other.query_writing("SELECT 1 AS one", {}, GRAPH)
            finally:
                other.close()
            assert floor_of(path) == [1]
        finally:
            session.close()

    def test_a_module_with_no_statements_that_raise_the_floor_fails_the_write_before_it_runs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        older = replace(store_statements("sqlite", GRAPH), raise_floor=None)
        monkeypatch.setattr("drivine.backend.store_statements.store_statements", lambda *_: older)
        session = session_at(str(tmp_path / "graph.db"))
        try:
            with pytest.raises(DrivineError, match="wrote no statements that raise a SQLite store's write floor"):
                session.query_writing(f"INSERT INTO {GRAPH}_node (labels, props) VALUES ('[]', '{{}}')", {}, GRAPH)
            assert session.query(f"SELECT COUNT(*) AS n FROM {GRAPH}_node", {}) == [{"n": 0}]
        finally:
            session.close()

    def test_a_rolled_back_transaction_leaves_no_floor_and_the_next_statement_raises_it_again(self, tmp_path: Path):
        path = str(tmp_path / "graph.db")
        session = session_at(path)
        try:
            session.begin()
            session.query_writing("SELECT 1 AS one", {}, GRAPH)
            session.rollback()
            assert floor_of(path) == []
            # Within a caller's transaction, raised by its first statement and kept by its commit.
            session.begin()
            session.query_writing("SELECT 1 AS one", {}, GRAPH)
            session.query_writing("SELECT 1 AS one", {}, GRAPH)
            session.commit()
            assert floor_of(path) == [1]
        finally:
            session.close()

    def test_a_floor_a_rollback_to_a_savepoint_undid_is_raised_again_by_the_transactions_next_statement(
        self, tmp_path: Path
    ):
        # A ROLLBACK TO undoes the floor raised since its savepoint: the transaction's next statement that needs the
        # floor raises it again, so its commit holds it.
        path = str(tmp_path / "graph.db")
        session = session_at(path)
        try:
            session.begin()
            session.execute("SAVEPOINT before_floor", {}).close()
            session.query_writing("SELECT 1 AS one", {}, GRAPH)
            session.execute("ROLLBACK TO before_floor", {}).close()
            session.execute("RELEASE before_floor", {}).close()
            session.query_writing("SELECT 1 AS one", {}, GRAPH)
            session.commit()
            assert floor_of(path) == [1]
        finally:
            session.close()

    def test_a_rollback_to_a_savepoint_before_the_floor_undoes_it_with_the_write_and_the_next_write_raises_it(
        self, tmp_path: Path
    ):
        # The floor and the write beside it are one: a ROLLBACK TO a savepoint taken before the floor undoes both, so
        # the commit holds no moment and no floor, and the next statement that needs the floor raises it.
        path = str(tmp_path / "graph.db")
        session = session_at(path)
        try:
            session.begin()
            session.execute("SAVEPOINT before_floor", {}).close()
            session.query_writing("SELECT 1 AS one", {}, GRAPH)
            session.execute("ROLLBACK TO before_floor", {}).close()
            session.execute("RELEASE before_floor", {}).close()
            session.commit()
            assert floor_of(path) == []
            session.query_writing("SELECT 1 AS one", {}, GRAPH)
            assert floor_of(path) == [1]
        finally:
            session.close()

    def test_a_floor_raised_in_a_transaction_the_caller_commits_itself_is_held(self, tmp_path: Path):
        # Nothing runs at the commit, so a COMMIT the caller runs as a statement of its own keeps the floor as well.
        path = str(tmp_path / "graph.db")
        session = session_at(path)
        try:
            session.execute("BEGIN IMMEDIATE", {}).close()
            session.query_writing("SELECT 1 AS one", {}, GRAPH)
            session.execute("COMMIT", {}).close()
            assert not session.in_transaction
            assert floor_of(path) == [1]
        finally:
            session.close()

    def test_each_graph_in_one_file_has_its_own_floor_raised_by_its_own_statements(self, tmp_path: Path):
        path = str(tmp_path / "graph.db")
        session = session_at(path)
        try:
            session.ensure(SqliteGraph("other"))

            def floored_tables() -> set[str]:
                found = session.query(
                    "SELECT tbl_name FROM sqlite_master WHERE name LIKE '%\\_floor\\_%' ESCAPE '\\'", {}
                )
                return {it["tbl_name"] for it in found}

            session.query_writing("SELECT 1 AS one", {}, "other")
            assert floor_of(path) == []
            assert session.query("SELECT writes FROM other_floor", {}) == [{"writes": 1}]
            assert floored_tables() == {"other_node", "other_edge"}
            session.query_writing("SELECT 1 AS one", {}, GRAPH)
            assert floor_of(path) == [1]
            assert floored_tables() == {"other_node", "other_edge", f"{GRAPH}_node", f"{GRAPH}_edge"}
        finally:
            session.close()

    def test_a_transaction_that_raised_the_floor_and_dropped_the_graphs_tables_commits(self, tmp_path: Path):
        # Nothing runs at the commit: a transaction whose statements took the graph away after raising its floor
        # commits as any other.
        path = str(tmp_path / "graph.db")
        session = session_at(path)
        try:
            session.begin()
            session.query_writing("SELECT 1 AS one", {}, GRAPH)
            for table in (f"{GRAPH}_node", f"{GRAPH}_edge"):
                session.execute(f"DROP TABLE IF EXISTS {table}", {}).close()
            session.commit()
            assert not session.in_transaction
        finally:
            session.close()

    def test_a_statement_that_fails_rolls_its_own_transactions_floor_back_with_it(self, tmp_path: Path):
        path = str(tmp_path / "graph.db")
        session = session_at(path)
        try:
            with pytest.raises(apsw.SQLError):
                session.query_writing("SELECT * FROM no_such_table", {}, GRAPH)
            assert floor_of(path) == []
            session.query_writing("SELECT 1 AS one", {}, GRAPH)
            assert floor_of(path) == [1]
        finally:
            session.close()

    def test_an_earlier_client_is_refused_its_updates_of_a_floored_store_and_goes_on_reading_inserting_and_deleting(
        self, tmp_path: Path
    ):
        path = str(tmp_path / "graph.db")
        session = session_at(path)
        try:
            session.query_writing(
                f'INSERT INTO {GRAPH}_node (labels, props) VALUES (\'["Event"]\', \'{{"id": "e1"}}\')', {}, GRAPH
            )
        finally:
            session.close()
        # A connection with none of Drivine's functions, as an earlier Drivine's has no drivine_writes_1.
        earlier = apsw.Connection(path)
        try:
            assert earlier.execute(f"SELECT COUNT(*) FROM {GRAPH}_node").fetchall() == [(1,)]
            with pytest.raises(apsw.SQLError, match="no such function: drivine_writes_1"):
                earlier.execute(f"UPDATE {GRAPH}_node SET props = '{{}}'")
            earlier.execute(f"INSERT INTO {GRAPH}_node (labels, props) VALUES ('[\"Event\"]', '{{}}')")
            earlier.execute(f"DELETE FROM {GRAPH}_node WHERE props = '{{}}'")
            assert earlier.execute(f"SELECT COUNT(*) FROM {GRAPH}_node").fetchall() == [(1,)]
        finally:
            earlier.close()
        # This Drivine registers the function, and updates it.
        session = SqliteSession(path)
        try:
            session.query_writing(f'UPDATE {GRAPH}_node SET props = \'{{"id": "e2"}}\'', {})
        finally:
            session.close()

    def test_a_store_in_memory_has_its_floor_raised_as_a_files(self):
        session = session_at(":memory:")
        try:
            session.query_writing("SELECT 1 AS one", {}, GRAPH)
            assert session.query(f"SELECT writes FROM {FLOOR}", {}) == [{"writes": 1}]
            drop_floor(session)
            session.query_writing("SELECT 1 AS one", {}, GRAPH)
            assert session.query(f"SELECT writes FROM {FLOOR}", {}) == [{"writes": 1}]
        finally:
            session.close()

    def test_a_commit_sqlite_refuses_counts_no_floor_and_its_rollback_leaves_none(self, tmp_path: Path):
        path = str(tmp_path / "graph.db")
        session = session_at(path)
        try:
            session.execute("CREATE TABLE parent (id INTEGER PRIMARY KEY)", {}).close()
            session.execute("CREATE TABLE child (parent REFERENCES parent DEFERRABLE INITIALLY DEFERRED)", {}).close()
            session.begin()
            session.query_writing("INSERT INTO child VALUES (1)", {}, GRAPH)
            with pytest.raises(apsw.ConstraintError):
                session.commit()
            assert session.in_transaction
            session.rollback()
            assert floor_of(path) == []
            session.query_writing("SELECT 1 AS one", {}, GRAPH)
            assert floor_of(path) == [1]
        finally:
            session.close()

    def test_a_missing_function_other_than_a_write_levels_is_sqlites_own_error(self, tmp_path: Path):
        session = session_at(str(tmp_path / "graph.db"))
        try:
            with pytest.raises(apsw.SQLError, match="no such function: no_such_function"):
                session.query("SELECT no_such_function() AS x", {})
        finally:
            session.close()

    def test_an_update_of_a_store_whose_floor_is_above_this_drivines_is_refused_naming_why(self, tmp_path: Path):
        path = str(tmp_path / "graph.db")
        session = session_at(path)
        try:
            # A later Drivine's floor, whose trigger calls a level this one doesn't register.
            session.execute(
                f"CREATE TRIGGER later_floor BEFORE UPDATE ON {GRAPH}_node BEGIN SELECT drivine_writes_2(); END", {}
            ).close()
            with pytest.raises(
                DrivineError, match=r"write floor is above the write level this Drivine writes at \(1\)"
            ):
                session.query_writing(f"UPDATE {GRAPH}_node SET props = '{{}}'", {})
            assert session.query(f"SELECT COUNT(*) AS n FROM {GRAPH}_node", {}) == [{"n": 0}]
        finally:
            session.close()


class TestTheConnection:
    async def test_a_cypher_statement_that_writes_a_moment_in_a_zone_by_name_raises_the_floor_and_keeps_the_zone(
        self, pm: PersistenceManager, tmp_path: Path
    ):
        path = str(tmp_path / "graph.db")
        await pm.execute(QuerySpecification[Any](cypher_statement("CREATE (n:Plain {n: 1})")))
        assert floor_of(path) == []
        created = "CREATE (n:Event {at: $at}) RETURN toString(n.at)"
        assert await pm.query(QuerySpecification[Any](cypher_statement(created)).bind({"at": ZONED})) == [STOCKHOLM]
        assert floor_of(path) == [1]
        read = "MATCH (n:Event) RETURN toString(n.at)"
        assert await pm.query(QuerySpecification[Any](cypher_statement(read))) == [STOCKHOLM]

    async def test_a_save_of_a_moment_in_a_zone_by_name_raises_the_floor_and_holds_the_value_not_the_flag(
        self, pm: PersistenceManager, tmp_path: Path
    ):
        path = str(tmp_path / "graph.db")
        gom = StatelessGraphObjectManager(pm)
        await gom.save(Event(id="plain", at=OFFSET))
        assert floor_of(path) == []
        await gom.save(Event(id="zoned", at=ZONED))
        assert floor_of(path) == [1]
        props = await pm.query(
            QuerySpecification[Any](f"SELECT props FROM {GRAPH}_node WHERE props ->> '$.id' = 'zoned'")
        )
        held = json.loads(props[0]["props"])["at"]
        assert "raisesFloor" not in json.dumps(held)
        assert (held["$t"], held["z"]) == ("datetime", "Europe/Stockholm")
        loaded = await gom.load(Event, "zoned")
        assert loaded is not None and loaded.at == STOCKHOLM

    async def test_a_cursor_over_a_statement_that_writes_a_moment_in_a_zone_by_name_raises_the_floor(
        self, pm: PersistenceManager, tmp_path: Path
    ):
        path = str(tmp_path / "graph.db")
        created = CursorSpecification[Any](cypher_statement("CREATE (n:Event {at: $at}) RETURN toString(n.at)"))
        async with await pm.open_cursor(created.bind({"at": ZONED})) as cursor:
            assert [it async for it in cursor] == [STOCKHOLM]
        assert floor_of(path) == [1]

    async def test_a_save_that_updates_a_store_whose_floor_is_above_this_drivines_is_refused_naming_why(
        self, pm: PersistenceManager, tmp_path: Path
    ):
        gom = StatelessGraphObjectManager(pm)
        await gom.save(Event(id="e1", at=1))
        later = apsw.Connection(str(tmp_path / "graph.db"))
        try:
            # A later Drivine's floor, whose trigger calls a level this one doesn't register.
            later.execute(
                f"CREATE TRIGGER later_floor BEFORE UPDATE ON {GRAPH}_node BEGIN SELECT drivine_writes_2(); END"
            )
        finally:
            later.close()
        with pytest.raises(DrivineError, match="Upgrade Drivine to update it"):
            await gom.save(Event(id="e1", at=2))
        loaded = await gom.load(Event, "e1")
        assert loaded is not None and loaded.at == 1

    async def test_an_error_that_quotes_the_floors_refusal_is_not_taken_for_it(self, pm: PersistenceManager):
        # An error may quote a value a statement read, as a pattern `=~` can't read quotes the pattern: one that holds
        # the floor's refusal is still the error it is, not the floor's (drivine-cypher-spec#1048).
        created = QuerySpecification[Any](cypher_statement("CREATE (n:Quoting {s: $s}) RETURN n.s AS s"))
        await pm.query(created.bind({"s": "(no such function: drivine_writes_1"}))
        with pytest.raises(Exception) as caught:
            await pm.query(QuerySpecification[Any](cypher_statement("MATCH (n:Quoting) RETURN 'x' =~ n.s AS m")))
        assert "no such function: drivine_writes_1" in str(caught.value)
        assert "Upgrade Drivine" not in str(caught.value)

    def test_a_sqlite_error_that_holds_the_floors_refusal_among_other_words_is_left_as_it_is(self, tmp_path: Path):
        # Only SQLite's own error for the missing function, the whole of its message, is the floor's refusal: a host
        # function's error that quotes a value holding it is not.
        session = session_at(str(tmp_path / "graph.db"))
        try:

            def quoting(value: str) -> None:
                raise apsw.SQLError(f"drivine_x: {value} is no JSON value.")

            session.connection.create_scalar_function("quoting", quoting, 1)
            with pytest.raises(apsw.SQLError, match="is no JSON value"):
                session.execute("SELECT quoting(?)", ["no such function: drivine_writes_1"]).close()
        finally:
            session.close()

    def test_a_functions_error_whose_whole_message_is_a_value_like_the_floors_refusal_is_left_as_it_is(
        self, tmp_path: Path
    ):
        # A host function's error, the user's value alone as its whole message, reads just as SQLite's own for the
        # missing function: it is told apart as apsw raises it as the function raised it, with no SQLite result code.
        session = session_at(str(tmp_path / "graph.db"))
        try:

            def quoting(value: str) -> None:
                raise apsw.SQLError(value)

            session.connection.create_scalar_function("quoting", quoting, 1)
            with pytest.raises(apsw.SQLError, match="^no such function: drivine_writes_1$"):
                session.execute("SELECT quoting(?)", ["no such function: drivine_writes_1"]).close()
        finally:
            session.close()
