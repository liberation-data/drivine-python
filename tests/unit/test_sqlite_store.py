"""
The SQL a SQLite store is written in, and the functions Drivine registers on each connection: drivine4j's
SqliteGraphTest, SqliteSqlTest, SqliteSchemaGrammarTest and SqliteBackendTest, ported.
"""

import json
import threading
from datetime import time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, cast

import apsw
import pytest

from drivine import (
    CascadeType,
    DatabaseRegistry,
    DatabaseType,
    DrivineError,
    ModelRegistry,
    NodeFragment,
    NodeId,
    VectorIndex,
)
from drivine.backend.backends import backend_for
from drivine.backend.nearest_search import NearestSearch
from drivine.backend.sqlite import exact_json
from drivine.backend.sqlite.sqlite_backend import SqliteBackend
from drivine.backend.sqlite.sqlite_functions import (
    _delete,
    _Patterns,
    register,
)
from drivine.backend.sqlite.sqlite_graph import (
    DELETE,
    SqliteGraph,
    has_label,
    has_labels,
    node_document,
    number_of,
    path,
    text_of,
)
from drivine.connection.sqlite.sqlite_session import SqliteSession, bindable
from drivine.model import stamps
from drivine.schema.schema_grammar import schema_grammar_for
from drivine.schema.schema_specs import full_text_index, range_index, uniqueness_constraint, vector_index
from tests.models import PersonCareer


class TestTheGraph:
    def test_names_its_tables_after_itself_as_oracles_and_postgress_do(self):
        graph = SqliteGraph("Contracts")
        assert (graph.nodes, graph.edges, graph.catalog) == ("Contracts_node", "Contracts_edge", "Contracts_schema")
        assert isinstance(backend_for(DatabaseType.SQLITE, "g"), SqliteBackend)

    def test_refuses_a_name_no_table_can_be_named_after(self):
        for name in ("1st", "has space", "x" * 60, "semi;colon"):
            with pytest.raises(DrivineError, match="SQLite"):
                SqliteGraph(name)

    def test_is_the_tables_postgres_keeps_with_json_as_text_each_statement_safe_to_run_again(self):
        connection = apsw.Connection(":memory:")
        graph = SqliteGraph()
        for _ in range(2):
            for it in graph.ddl:
                # The lock table's row, inserted only where it isn't there, makes nothing of its own.
                assert "IF NOT EXISTS" in it or it.startswith("INSERT OR IGNORE INTO drivine_lock2")
                connection.execute(it)
        columns = {
            table: [(it[1], it[2]) for it in connection.execute(f"PRAGMA table_info({table})")]
            for table in (graph.nodes, graph.edges)
        }
        assert columns == {
            "drivine_node": [
                ("nid", "INTEGER"),
                ("labels", "TEXT"),
                ("props", "TEXT"),
                ("stamp", "TEXT"),
                ("words", "TEXT"),
            ],
            "drivine_edge": [
                ("eid", "INTEGER"),
                ("src", "INTEGER"),
                ("dst", "INTEGER"),
                ("type", "TEXT"),
                ("props", "TEXT"),
            ],
        }
        assert connection.execute(graph.made).fetchone() == (len(graph.ddl),)
        # Keys that never give a deleted row's id again (drivine4j#713).
        assert "    nid    INTEGER PRIMARY KEY AUTOINCREMENT,\n" in graph.ddl[0]
        assert "    eid   INTEGER PRIMARY KEY AUTOINCREMENT,\n" in graph.ddl[1]


class TestTheSql:
    def test_a_label_is_a_test_of_the_labels_text_for_the_label_as_json_writes_it_escaped_for_json_and_sql(self):
        assert has_label("n", "Person") == "instr(n.labels, '\"Person\"') > 0"
        assert has_label("n", 'It\'s "x"') == "instr(n.labels, '\"It''s \\\"x\\\"\"') > 0"
        assert has_labels("n", []) == "1 = 1"
        assert has_label("", "L") == "instr(labels, '\"L\"') > 0"

    def test_a_property_is_read_by_a_quoted_path_so_a_dotted_name_is_one_property(self):
        assert path("meta.source") == "'$.\"meta.source\"'"
        with pytest.raises(DrivineError, match="empty"):
            path("")

    def test_a_property_is_read_as_the_text_postgres_gives_a_number_only_where_one_is_stored(self):
        connection = apsw.Connection(":memory:")
        props = '{"s":"7","i":7,"r":1.50,"t":true,"z":null,"a":[1,"x"]}'
        read = {
            key: connection.execute(
                f"SELECT {text_of('n', key)}, {number_of('n', key)} FROM (SELECT ? AS props) n", (props,)
            ).fetchone()
            for key in ("s", "i", "r", "t", "z", "a", "missing")
        }
        assert read == {
            "s": ("7", None),
            "i": ("7", 7),
            "r": ("1.50", 1.5),
            "t": ("true", None),
            "z": (None, None),
            "a": ('[1,"x"]', None),
            "missing": (None, None),
        }
        assert text_of("n", stamps.PROPERTY) == "n.stamp"

    def test_a_nodes_document_is_its_properties_with_its_stamp_and_its_labels_apart(self):
        connection = apsw.Connection(":memory:")
        select = f"SELECT {node_document('n')} FROM (SELECT ? AS labels, ? AS props, ? AS stamp) n"
        stamped = connection.execute(select, ('["A"]', '{"x":1}', "s:t")).fetchone()[0]
        assert exact_json.loads(stamped) == {"props": {"x": 1, stamps.PROPERTY: "s:t"}, "labels": ["A"]}
        unstamped = connection.execute(select, ('["A"]', '{"x":1}', None)).fetchone()[0]
        assert exact_json.loads(unstamped) == {"props": {"x": 1}, "labels": ["A"]}

    def test_a_named_value_is_bound_as_sqlite_reads_it_and_a_positional_one_as_its_number(self):
        assert bindable("SELECT $a", {"a": {"x": [1]}}) == ("SELECT $a", {"a": '{"x":[1]}'})
        assert bindable("SELECT $1, $10", [1, 2]) == ("SELECT ?1, ?10", (1, 2))

    def test_a_time_at_an_offset_with_seconds_is_bound_to_a_statement_of_sql_as_its_iso_text(self):
        # Only the query DSL refuses one (#523), as it compares it with a stored value; this statement is the user's.
        at = time(10, tzinfo=timezone(timedelta(hours=1, seconds=1)))
        assert bindable("SELECT $a", {"a": at}) == ("SELECT $a", {"a": "10:00:00+01:00:01"})


class Doc(NodeFragment, labels=["Doc"]):
    id: Annotated[str, NodeId()]
    embedding: Annotated[list[float], VectorIndex(dimensions=2)] = []


class TestTheStatementsOnAStore:
    """The backend's statements, run on a store in memory with the functions Drivine registers."""

    @staticmethod
    def store(nodes: list[tuple[int, str, str]], edges: list[tuple[int, int]]) -> apsw.Connection:
        connection = apsw.Connection(":memory:")
        for it in SqliteGraph().ddl:
            connection.execute(it)
        connection.execute("PRAGMA foreign_keys = ON")
        register(connection)
        for nid, label, props in nodes:
            connection.execute(
                "INSERT INTO drivine_node (nid, labels, props) VALUES (?, ?, ?)", (nid, f'["{label}"]', props)
            )
        for src, dst in edges:
            connection.execute(
                "INSERT INTO drivine_edge (src, dst, type, props) VALUES (?, ?, 'WORKS_FOR', '{}')", (src, dst)
            )
        return connection

    @pytest.mark.parametrize("cascade", [CascadeType.NONE, CascadeType.DELETE_ALL, CascadeType.DELETE_ORPHAN])
    def test_a_delete_counts_every_node_it_deletes_and_deletes_once_after_reading_what_it_keeps(
        self, cascade: CascadeType
    ):
        # Two roots share the id, each employed by an organization of its own; p2 is employed by o2 too, so o2 is no
        # orphan. The count is every node deleted, the roots and what the cascade took, as drivine4j counts it (#375).
        connection = self.store(
            [
                (1, "Person", '{"uuid":"p1","name":"a"}'),
                (2, "Person", '{"uuid":"p1","name":"b"}'),
                (3, "Organization", '{"uuid":"o1","name":"c"}'),
                (4, "Organization", '{"uuid":"o2","name":"d"}'),
                (5, "Person", '{"uuid":"p2","name":"e"}'),
            ],
            [(1, 3), (2, 4), (5, 4)],
        )
        calls: list[object] = []
        connection.create_scalar_function(DELETE, lambda *it: calls.append(it) or _delete(connection, *it), 2)
        statement = SqliteBackend(SqliteGraph()).delete(ModelRegistry().model_of(PersonCareer), None, cascade)

        counted = {CascadeType.NONE: 2, CascadeType.DELETE_ALL: 4, CascadeType.DELETE_ORPHAN: 3}
        # The id bound as the JSON the node holds it as, as the backend binds it.
        assert connection.execute(statement.text, statement.spec({"id": "p1"}).parameters).fetchall() == [
            (counted[cascade],)
        ]
        assert len(calls) == 1
        left = {CascadeType.NONE: [3, 4, 5], CascadeType.DELETE_ALL: [5], CascadeType.DELETE_ORPHAN: [4, 5]}
        assert [it[0] for it in connection.execute("SELECT nid FROM drivine_node ORDER BY nid")] == left[cascade]

    def test_a_vector_search_leaves_out_what_has_no_score_or_another_size(self):
        # The module's search (liberation-data/drivine-cypher-spec#834), the vector bound as its JSON under the name
        # the plan gives it: an embedding of another size, of no length, or not a list is no candidate.
        embeddings = ["[1,0]", "[0,1]", "[1,0,0]", "[0,0]", '"x"']
        connection = self.store(
            [(i, "Doc", f'{{"id":"d{i}","embedding":{it}}}') for i, it in enumerate(embeddings, 1)], []
        )
        search = NearestSearch("Doc", "embedding", "COSINE", 2, dimensions=2)
        statement = SqliteBackend(SqliteGraph()).nearest(ModelRegistry().model_of(Doc), search)
        bound = {**statement.bindings, statement.vector_parameter: "[1,0]", "_threshold": None}
        found = [json.loads(it[0]) for it in connection.execute(statement.text, bound)]
        assert [(it["value"]["props"]["id"], it["score"]) for it in found] == [("d1", 1.0), ("d2", 0.5)]


class TestTheSchemaGrammar:
    grammar = schema_grammar_for(DatabaseType.SQLITE)

    def test_a_range_index_is_a_partial_index_over_the_property_as_a_statement_reads_it_for_its_label(self):
        [made, recorded] = self.grammar.create_range(range_index("Person", "name"))
        assert made.startswith("CREATE INDEX IF NOT EXISTS drivine_ix2_Personname_")
        assert made.endswith(f"ON drivine_node ({text_of('', 'name')}) WHERE {has_label('', 'Person')}")
        assert "INSERT INTO drivine_schema" in recorded and "'RANGE_INDEX'" in recorded and "'[\"name\"]'" in recorded

    def test_a_uniqueness_constraint_is_that_index_made_unique(self):
        [made, _] = self.grammar.create_unique(uniqueness_constraint("Person", "email"))
        assert made.startswith("CREATE UNIQUE INDEX IF NOT EXISTS drivine_uq2_Personemail_")

    def test_a_vector_and_a_full_text_index_are_recorded_and_nothing_is_made_for_them(self):
        [vector] = self.grammar.create_vector(vector_index("Doc", "embedding", 3))
        [text] = self.grammar.create_full_text(full_text_index("Doc", ["body"]))
        assert vector.startswith("INSERT INTO drivine_schema") and '"dimensions": 3' in vector
        assert text.startswith("INSERT INTO drivine_schema") and "NULL" in text

    def test_an_index_is_dropped_by_the_name_its_kind_gives_it_and_one_never_made_is_only_forgotten(self):
        [dropped, forgotten] = self.grammar.drop_range(range_index("Person", "name"))
        assert dropped.startswith("DROP INDEX IF EXISTS drivine_ix2_Personname_")
        assert forgotten.startswith("DELETE FROM drivine_schema WHERE kind = 'RANGE_INDEX'")
        [only] = self.grammar.drop_vector(vector_index("Doc", "embedding", 3))
        assert only.startswith("DELETE FROM drivine_schema")


class TestTheFunctions:
    def test_lower_is_the_modules_and_lowers_as_javas_root_locale_does(self):
        # The shared module's drivine_lower (liberation-data/drivine-cypher-spec#916), which nothing here registers
        # over. It lowers by the Unicode tables of Neo4j's JVM (drivine-cypher-spec#939), Unicode 16: U+A7CB to U+0264,
        # which Python 3.11 to 3.13's str.lower() leaves as it is.
        connection = apsw.Connection(":memory:")
        register(connection)

        def lower(text: str | None) -> object:
            return connection.execute("SELECT drivine_lower(?)", (text,)).fetchall()[0][0]

        assert lower("\u0130") == "i\u0307"
        assert lower("\u1e9e") == "\u00df"
        assert lower("\u03a3\u0391\u03a3") == "\u03c3\u03b1\u03c2"
        assert lower("\u0391\u03a3.") == "\u03b1\u03c2."
        assert lower("\ua7cb") == "\u0264"
        assert lower(None) is None
        connection.close()

    def test_upper_is_the_modules_and_uppers_as_javas_root_locale_does(self):
        # The shared module's drivine_upper (liberation-data/drivine-cypher-spec#919, #666), which nothing here
        # registers over: it uppers as Java's toUpperCase(Locale.ROOT) and Neo4j's toUpper() do, by the Unicode tables
        # of Neo4j's JVM, Unicode 16. Python 3.14's str.upper() gives the same of each code point, so the registrations
        # are checked as well as the answers: U+0264, U+1C8A and U+019B are uppered by Unicode 16, which Python 3.11 to
        # 3.13's str.upper() leaves as they are.
        registered: list[str] = []

        class Recording(apsw.Connection):
            def create_scalar_function(self, name: str, *rest: Any, **named: Any) -> None:
                registered.append(name)
                super().create_scalar_function(name, *rest, **named)

        connection = Recording(":memory:")
        register(connection)
        assert "drivine_split" in registered
        assert "drivine_upper" not in registered and "drivine_lower" not in registered

        def upper(text: str | None) -> object:
            return connection.execute("SELECT drivine_upper(?)", (text,)).fetchall()[0][0]

        assert upper("stra\u00dfe") == "STRASSE"
        assert upper("\ufb00\ufb01\ufb03\ufb05") == "FFFIFFIST"
        assert upper("\u0149\u01f0") == "\u02bcNJ\u030c"
        assert upper("\u0390") == "\u0399\u0308\u0301"
        assert upper("\u1fb3\u1f80") == "\u0391\u0399\u1f08\u0399"
        assert upper("i\u0131") == "II"
        assert upper("\u0264\u1c8a\u019b") == "\ua7cb\u1c89\ua7dc"
        assert upper(None) is None
        connection.close()

    def test_similarity_is_the_modules_and_scores_packed_and_json_embeddings_alike(self):
        # The shared module's drivine_similarity and drivine_vector_pack (host version 14,
        # liberation-data/drivine-cypher-spec#834), which nothing here registers over: a vector index's side table
        # holds packed embeddings, and a node not packed yet is measured by its JSON, so each scores alike.
        connection = apsw.Connection(":memory:")
        register(connection)

        def score(embedding: str | None, vector: str, similarity: str, packed: bool = False) -> float | None:
            measured = "drivine_vector_pack(?, json_array_length(?))" if packed else "?"
            arguments = (embedding, embedding) if packed else (embedding,)
            row = connection.execute(f"SELECT drivine_similarity({measured}, ?, ?)", (*arguments, vector, similarity))
            return cast(float | None, next(row)[0])

        for packed in (False, True):
            assert score("[1, 0]", "[0, 1]", "COSINE", packed) == pytest.approx(0.5)
            assert score("[1, 0]", "[1, 0]", "EUCLIDEAN", packed) == pytest.approx(1.0)
            assert score("[3, 4]", "[0, 0]", "EUCLIDEAN", packed) == pytest.approx(1 / 26)
        for embedding, vector in (("[1]", "[1, 0]"), ('["a", 1]', "[1, 0]"), ("[0, 0]", "[1, 0]"), (None, "[1]")):
            assert score(embedding, vector, "COSINE") is None
        connection.close()

    def test_a_regular_expression_reads_postgress_posix_classes_and_counts_each_match(self):
        patterns = _Patterns()
        word = "(^|[^[:alnum:]_])école($|[^[:alnum:]_])"
        assert patterns.count("l'école, école", word) == 2

    def test_regexp_is_the_shared_modules_registered_with_the_rest(self):
        connection = apsw.Connection(":memory:")
        register(connection)
        found = connection.execute("SELECT 'abc' REGEXP '^a', 'abc' REGEXP '^b', NULL REGEXP 'a'").fetchall()
        assert found == [(1, 0, None)]

    def test_a_failure_in_a_function_is_raised_as_itself(self):
        connection = apsw.Connection(":memory:")
        register(connection)
        with pytest.raises(ValueError, match="drivine_write names a graph"):
            connection.execute("SELECT drivine_write('drivine', NULL, NULL, NULL, 'COUNT', NULL)")


class TestContention:
    def test_a_locked_file_or_table_is_contention_by_its_code_or_by_its_message_and_no_other_failure_is(self):
        backend = SqliteBackend()
        busy = apsw.BusyError("database is locked")
        said = apsw.SQLError("database table is locked")
        coded = apsw.SQLError("whatever")
        coded.extendedresult = 517  # SQLITE_BUSY_SNAPSHOT
        wrapped = DrivineError("save failed")
        wrapped.__cause__ = busy
        assert all(backend.contended(it) for it in (busy, said, coded, wrapped, apsw.LockedError("x")))
        assert not backend.contended(apsw.ConstraintError("UNIQUE constraint failed"))
        assert not backend.contended(ValueError("database is locked"))

    def test_a_file_opened_read_only_will_not_make_the_tables_by_its_code_alone_or_under_another_failure(
        self, tmp_path: Path
    ):
        from drivine.connection.graph_tables import will_not_make

        path = str(tmp_path / "graph.db")
        apsw.Connection(path).close()
        connection = apsw.Connection(path, flags=apsw.SQLITE_OPEN_READONLY)
        try:
            with pytest.raises(apsw.ReadOnlyError) as raised:
                connection.execute("CREATE TABLE t (x)")
        finally:
            connection.close()
        wrapped = DrivineError("could not make the tables")
        wrapped.__cause__ = raised.value
        assert will_not_make(raised.value) and will_not_make(wrapped)
        assert not will_not_make(apsw.ConstraintError("UNIQUE constraint failed"))


class TestExactJson:
    def test_keeps_a_numbers_text_and_compares_numbers_by_value_and_a_boolean_only_with_a_boolean(self):
        text = '{"a":1.50,"b":1e3,"c":"ü","d":[true,null],"e":-0,"f":1E+2,"g":0.10e-2}'
        assert exact_json.dumps(exact_json.loads(text)) == text
        assert exact_json.same({"a": Decimal("1.5")}, {"a": Decimal("1.50")})
        assert exact_json.same([1], [Decimal("1.0")])
        assert not exact_json.same(True, 1) and not exact_json.same([0], [False])
        assert not exact_json.same({"a": 1}, {"a": 1, "b": 2})


class TestTheSession:
    def test_a_file_that_cannot_be_opened_is_named_in_the_failure(self, tmp_path: Path):
        missing = str(tmp_path / "no such folder" / "graph.db")
        with pytest.raises(DrivineError, match="no such folder"):
            SqliteSession(missing)

    def test_a_path_that_names_no_file_is_refused_as_each_pooled_connection_would_open_a_database_of_its_own(self):
        for name in (":memory:", "file:graph?mode=memory"):
            with pytest.raises(DrivineError, match="names no file"):
                DatabaseRegistry().builder().database_type(DatabaseType.SQLITE).database_name(name).register("s")

    def test_a_deep_regular_expression_is_answered_on_the_sessions_thread_whatever_the_processs_stack(
        self, tmp_path: Path
    ):
        # A group repeated about 20,000 times, which the shared module's regexp refuses on 8 MB of stack
        # (drivine-cypher-spec#353): answered on the session's own thread, which is started with more.
        before = threading.stack_size()
        session = SqliteSession(str(tmp_path / "graph.db"))
        try:
            assert threading.stack_size() == before, "the process's stack size is set back"
            text = " " + "aB" * 19_999 + " "
            found = session.thread.submit(
                lambda: session.query("SELECT regexp($p, $t) AS m", {"p": "^(?: (aB)+ )\\z", "t": text})
            ).result()
            assert found == [{"m": 1}]
        finally:
            session.close()

    @pytest.mark.parametrize("refusal", [ValueError, RuntimeError])
    def test_a_platform_that_refuses_the_stack_size_starts_the_sessions_thread_with_its_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: type[Exception]
    ):
        asked: list[int] = []

        def stack_size(size: int = 0) -> int:
            asked.append(size)
            raise refusal("size not valid")

        monkeypatch.setattr(threading, "stack_size", stack_size)
        session = SqliteSession(str(tmp_path / "graph.db"))
        try:
            assert asked == [64 * 1024 * 1024], "nothing to set back"
            assert session.thread.submit(lambda: session.query("SELECT 1 AS n", {})).result() == [{"n": 1}]
        finally:
            session.close()

    def test_a_session_that_fails_to_open_leaves_no_thread_of_its_own_running(self, tmp_path: Path):
        # Its thread is started only once the connection is set up, so a file it can't open as a database leaves none.
        path = tmp_path / "graph.db"
        path.write_text("not a database, but long enough for SQLite to read its header as one")
        before = {thread for thread in threading.enumerate() if thread.name.startswith("drivine-sqlite")}
        with pytest.raises(apsw.NotADBError):
            SqliteSession(str(path))
        assert {thread for thread in threading.enumerate() if thread.name.startswith("drivine-sqlite")} == before

    def test_a_function_that_fails_at_a_later_row_is_raised_as_itself(self, tmp_path: Path):
        session = SqliteSession(str(tmp_path / "graph.db"))
        try:
            session.query("CREATE TABLE t (x TEXT)", {})
            session.query("INSERT INTO t VALUES ('a'), ('b'), ('c')", {})
            # drivine_fail is drivine-python's own function: the shared module's extension fails as SQLite errors do.
            with pytest.raises(Exception, match="at b") as raised:
                session.query("SELECT CASE WHEN x = 'b' THEN drivine_fail('at ' || x) END AS r FROM t ORDER BY x", {})
            assert not isinstance(raised.value, apsw.Error)
        finally:
            session.close()

    def test_floats_are_written_to_17_digits_and_a_column_named_where_a_statement_gives_no_row(self, tmp_path: Path):
        # apsw bundles SQLite 3.53.2 or later, which writes a float as text to 17 significant digits (#376).
        session = SqliteSession(str(tmp_path / "graph.db"))
        try:
            assert session.query("SELECT json_quote(0.1 + 0.2) AS f, json_array(1.0 / 3) AS t", {}) == [
                {"f": "0.30000000000000004", "t": "[0.33333333333333332]"}
            ]
            assert session.query("SELECT 1 AS n WHERE 0", {}) == []
            rows = session.execute("SELECT 1 AS n UNION ALL SELECT 2", ())
            try:
                assert session.fetch("", rows, 1) == [{"n": 1}]
                assert session.fetch("", rows, 5) == [{"n": 2}]
                assert session.fetch("", rows, 5) == []
            finally:
                rows.close()
        finally:
            session.close()

    @pytest.mark.parametrize("version", ["3.49.1", "3.53.0", "3.53.1"])
    def test_a_sqlite_older_than_3_53_2_is_refused(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str):
        # apsw's 3.53.0 and 3.53.1 write a float as text to 15 significant digits, as SQLite before 3.53 does.
        monkeypatch.setattr(apsw, "sqlite_lib_version", lambda: version)
        with pytest.raises(DrivineError, match=f"SQLite 3.53.2 or later, and apsw runs SQLite {version}"):
            SqliteSession(str(tmp_path / "graph.db"))

    @pytest.mark.parametrize("version", ["3.53.2", "3.53.10", "3.54.0"])
    def test_a_sqlite_of_3_53_2_or_later_is_kept(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str):
        monkeypatch.setattr(apsw, "sqlite_lib_version", lambda: version)
        SqliteSession(str(tmp_path / "graph.db")).close()

    def test_a_text_of_more_than_one_statement_is_refused_before_any_runs_and_one_ending_in_comments_runs(
        self, tmp_path: Path
    ):
        # apsw runs each statement of a text in turn, where sqlite3 refused it: a value bound to the first can't run a
        # second, nor can a second hide in a text given as one.
        session = SqliteSession(str(tmp_path / "graph.db"))
        try:
            session.query("CREATE TABLE t (x)", {})
            for text in (
                "INSERT INTO t VALUES (1); DROP TABLE t",
                "INSERT INTO t VALUES ($x);\n-- c\nSELECT 1",
                "INSERT INTO t VALUES ($x); /* c */ DROP TABLE t",
                "INSERT INTO t VALUES ($x);" + " " * 64 + "DROP TABLE t",
            ):
                with pytest.raises(DrivineError, match="one statement at a time"):
                    session.query(text, {"x": 1})
                with pytest.raises(DrivineError, match="one statement at a time"):
                    session.execute(text, {"x": 1})
            assert session.query("SELECT count(*) AS n FROM t", {}) == [{"n": 0}]
            ended = "INSERT INTO t VALUES ($x) ; ; -- the end\n/* a note; SELECT 2 */ /* unclosed"
            assert session.query(ended, {"x": 2}) == []
            assert session.query("SELECT x FROM t; ", ()) == [{"x": 2}]
        finally:
            session.close()

    def test_a_named_parameter_not_given_is_refused_by_its_name(self, tmp_path: Path):
        session = SqliteSession(str(tmp_path / "graph.db"))
        try:
            with pytest.raises(DrivineError, match=r"parameter \$b, and no value is bound to it"):
                session.query("SELECT $a AS a, $b AS b", {"a": 1})
            assert session.query("SELECT $a AS a", {"a": 1, "unused": 2}) == [{"a": 1}]
        finally:
            session.close()
