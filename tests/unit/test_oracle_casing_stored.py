"""
The Oracle graph's functions of casing, `<graph>_lower`, `<graph>_lower_short`, `<graph>_upper` and
`<graph>_upper_short`, which compiled `toLower()` and `toUpper()` call with the compiler's `casingStored`
(drivine-cypher-spec#919, #953). A store made before them, or by a user who may not make a function, has none: a
session is asked by the module's probe, and where it may not call them, a Cypher statement is compiled again with the
casing written out, a fragment of the query DSL is written so rather than refused, a save's block and a fill of the
lowercased copies run the form the module lowers by with the lowering written out, and the schema plan is asked with
`casingStored` false. drivine4j's OracleStoredFunctionsTest, CypherCompileTest and OracleSavePlanTest of
drivine4j#1027.

The module's answers are faked here (`module_casing`, `compiler_casing`), so each path is driven on either answer;
what the real module of 0.71.0 gives is checked at the end.
"""

from __future__ import annotations

import json
import logging
import sys
from collections import OrderedDict
from collections.abc import Callable, Mapping
from typing import Annotated, Any

import pytest

from drivine import (
    CaseInsensitive,
    DatabaseType,
    DrivineError,
    NodeFragment,
    NodeId,
    QuerySpecification,
    cypher_statement,
    sql_statement,
)
from drivine.backend.graph_statement import GraphStatement
from drivine.backend.nearest_search import NearestSearch
from drivine.backend.oracle.oracle_backend import OracleBackend
from drivine.backend.oracle.oracle_graph import OracleGraph
from drivine.backend.oracle.oracle_stored_functions import OracleStoredFunctions
from drivine.backend.store_statements import lowering, store_statements
from drivine.connection.oracle import oracle_connection
from drivine.connection.oracle.oracle_connection import OracleConnection
from drivine.cursor.cursor import Cursor
from drivine.cursor.cursor_specification import CursorSpecification
from drivine.cypher import shared_compiler
from drivine.cypher.sql.compiled_cypher import CompiledCypher
from drivine.dsl.query import Query
from drivine.dsl.ref import refs
from drivine.manager.groups import key
from drivine.manager.persistence_manager import PersistenceManager
from drivine.manager.stateless_graph_object_manager import StatelessGraphObjectManager
from drivine.model.model_registry import ModelRegistry
from drivine.schema.lower_copy_catalog import LowerCopyCatalog
from drivine.schema.planned_managers import SqlPlanHost
from drivine.schema.schema_executor import SchemaExecutor
from drivine.schema.schema_grammar import schema_grammar_for
from drivine.schema.schema_plan_driver import run_plan
from drivine.sync.connection.oracle.oracle_connection import OracleConnection as SyncOracleConnection
from tests.models import ActorStats
from tests.unit.conftest import casing_probe, inline_lowering
from tests.unit.test_oracle_era_functions import Session, a_graph, connection, now  # noqa: F401
from tests.unit.test_oracle_stored_functions import ora

pytestmark = pytest.mark.usefixtures("now", "no_labelled_indexes", "module_casing")
"""Each test lets the time a session found to call no function is remembered pass when it says (see `now`)."""


class Named(NodeFragment, labels=["CasingNamed"]):
    id: Annotated[str, NodeId()]
    name: str | None = None


def labels(it: type) -> list[str]:
    return ModelRegistry().fragment(it).labels


CASED = ("toLower(",)
"""What a request's statement or fragment holds where the fake compiler (`compiler_casing`) has it case a text."""


@pytest.fixture
def compiler_casing(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """
    The compiler as 0.71.0 answers: a statement or a fragment that cases a text, compiled with `casingStored` (true
    where left out), says `"casing": true` in its `storedFunctions`, and calls `<graph>_lower`. Gives each request.
    """
    asked: list[dict[str, Any]] = []
    real = shared_compiler._compiler  # pyright: ignore[reportPrivateUsage]

    def compiler(missing: Callable[[], str]) -> Callable[[str], str]:
        compile_ = real(missing)

        def answered(request: str) -> str:
            given: dict[str, Any] = json.loads(request)
            asked.append(given)
            answer: dict[str, Any] = json.loads(compile_(request))
            graph: dict[str, Any] = given.get("graph") or {}
            text = json.dumps(given.get("fragment") or given.get("cypher"))
            if given.get("store") == "oracle" and graph.get("casingStored", True) and any(it in text for it in CASED):
                answer["storedFunctions"] = {**(answer.get("storedFunctions") or {}), "casing": True}
                if "sql" in answer:
                    answer["sql"] = f"{answer['sql']} /* {graph['name']}_lower( */"
            return json.dumps(answer)

        return answered

    monkeypatch.setattr(shared_compiler, "_compiler", compiler)
    monkeypatch.setattr(shared_compiler, "_fragments_answered", OrderedDict())
    return asked


def casing_flags(asked: list[dict[str, Any]]) -> list[bool | None]:
    """The `casingStored` each Oracle request was given, in turn: None where it gave none."""
    return [it["graph"].get("casingStored") for it in asked if it.get("store") == "oracle" and "graph" in it]


# The probe, and what a session that may not call the functions is told.


async def test_the_functions_are_asked_of_by_the_modules_probe_once_and_a_yes_is_remembered():
    g = a_graph()
    session = Session(casing=("found",))
    assert await connection(session, g).calls_casing()
    assert await connection(session, g).calls_casing()
    assert session.checks == [casing_probe(g)]
    assert OracleStoredFunctions.checked(g, "casing") == casing_probe(g)


@pytest.mark.parametrize("code", [904, 942, 1031, 6575])
async def test_each_error_of_a_function_missing_means_the_session_may_not_call_them_warned_of_once(
    now: list[float],  # noqa: F811
    caplog: pytest.LogCaptureFixture,
    code: int,
):
    g = a_graph()
    session = Session(casing=(code, code))
    with caplog.at_level(logging.WARNING, logger="drivine.oracle"):
        assert not await connection(session, g).calls_casing()
        assert not await connection(session, g).calls_casing()
        now[0] += OracleStoredFunctions.ABSENT_FOR
        assert not await connection(session, g).calls_casing()
    assert len(session.checks) == 2
    (warning,) = [it.getMessage() for it in caplog.records]
    assert f"has no function {g}_lower, {g}_lower_short, {g}_upper or {g}_upper_short" in warning
    assert "toLower() and toUpper() write the casing out where they are read" in warning


async def test_any_other_error_of_the_probe_is_raised_as_it_came():
    g = a_graph()
    with pytest.raises(Exception, match="ORA-00600"):
        await connection(Session(casing=(600,)), g).calls_casing()


# A Cypher statement, compiled again with the casing written out.


@pytest.mark.parametrize("casing", ["found", 904])
async def test_a_statement_that_cases_a_text_is_compiled_again_without_them_where_the_session_may_not_call_them(
    caplog: pytest.LogCaptureFixture, compiler_casing: list[dict[str, Any]], casing: int | str
):
    g = a_graph()
    session = Session(casing=(casing,) * 2)
    read = "MATCH (n:Person) RETURN toLower(n.name) AS lowered"
    with caplog.at_level(logging.WARNING, logger="drivine.oracle"):
        await connection(session, g).query(QuerySpecification[Any](cypher_statement(read)))
        await connection(session, g).query(QuerySpecification[Any](cypher_statement(read)))
    stored = casing == "found"
    # Compiled with the flag on first, then, where the session may not call them, again with it off.
    assert casing_flags(compiler_casing) == ([True] * 2 if stored else [True, False] * 2)
    first, second = session.statements
    assert (f"{g}_lower(" in first) == stored and (f"{g}_lower(" in second) == stored
    # Asked once, warned of once: the session is remembered as one that may not call them.
    assert session.checks == [casing_probe(g)]
    assert len([it for it in caplog.records if "write the casing out" in it.getMessage()]) == (0 if stored else 1)


async def test_the_recompile_keeps_every_other_flag_as_the_session_may_call_it(monkeypatch: pytest.MonkeyPatch):
    g = a_graph()
    compiled: list[dict[str, Any]] = []

    def fake(spec: QuerySpecification[Any], store: str, graph: str, **flags: Any) -> tuple[Any, CompiledCypher]:
        compiled.append(flags)
        sql = QuerySpecification[Any](sql_statement("SELECT 1 FROM dual"))
        return sql, CompiledCypher("SELECT 1 FROM dual", {}, calls_stored_casing=flags.get("casing_stored", True))

    monkeypatch.setattr(oracle_connection, "cypher_compiled", fake)
    session = Session(casing=(904,))
    await connection(session, g).query(QuerySpecification[Any](cypher_statement("RETURN toUpper('a')")))
    assert "casing_stored" not in compiled[0]
    assert compiled[1]["casing_stored"] is False
    assert compiled[1]["nulls_equal_stored"] and compiled[1]["era_stored"] and compiled[1]["temporal_arithmetic_stored"]


# The query DSL's fragments: written with the casing written out, never refused.


def manager(session: Session, graph: str) -> tuple[StatelessGraphObjectManager, Recording]:
    recording = Recording(session, graph)
    return StatelessGraphObjectManager(recording), recording


class Provider:
    """An Oracle provider whose every connection is a session of `session`."""

    type = DatabaseType.ORACLE

    def __init__(self, session: Session, graph: str) -> None:
        self.session = session
        self.graph_name = graph

    async def connect(self) -> OracleConnection:
        async def release(_: Any) -> None:
            pass

        return OracleConnection(self.session, release, "s", self.graph_name, "db|me")


class Recording(PersistenceManager):
    """Runs each statement on a session of `session`, and keeps it."""

    def __init__(self, session: Session, graph: str) -> None:
        self.provider = Provider(session, graph)
        self.database = "casing"
        self.type = DatabaseType.ORACLE
        self.specs: list[QuerySpecification[Any]] = []

    async def query(self, spec: QuerySpecification[Any]) -> list[Any]:
        self.specs.append(spec)
        return []

    async def open_cursor(self, spec: CursorSpecification[Any]) -> Cursor[Any]:
        raise NotImplementedError


@pytest.mark.parametrize("casing", ["found", 904])
async def test_a_filter_that_ignores_case_is_written_with_the_casing_out_where_the_session_may_not_call_them(
    compiler_casing: list[dict[str, Any]], casing: int | str
):
    g = a_graph()
    session = Session(casing=(casing,))
    gom, _ = manager(session, g)
    model = ModelRegistry().fragment(Named)
    where = refs(Named).name.eq_ignore_case("Ada")
    written, values = await gom._condition(model, where, None)  # pyright: ignore[reportPrivateUsage]
    rendered = await gom._rendered(model, where, None, Query())  # pyright: ignore[reportPrivateUsage]
    stored = casing == "found"
    assert written is not None and ("/*drivine:calls casing*/" in written) == stored
    assert rendered.where is not None and ("/*drivine:calls casing*/" in rendered.where) == stored
    assert '"Ada"' in values.values()
    # Written with the functions, and again without them where the session may not call them: the second filter's
    # fragments are the module's answers kept from the first.
    assert casing_flags(compiler_casing) == ([True] if stored else [True, False])
    # A session found to call them is remembered by the manager; one that may not is asked again by the connection,
    # which remembers it for ABSENT_FOR.
    assert session.checks == [casing_probe(g)]


async def test_a_filter_is_written_to_call_them_where_the_manager_has_no_connection_of_its_own_to_ask_on(
    compiler_casing: list[dict[str, Any]],
):
    # A persistence manager that names no provider has no schema connection: nothing is asked, and the filter calls the
    # functions, as drivine4j writes it, rather than fail.
    g = a_graph()
    session = Session()
    recording = Recording(session, g)
    del recording.provider
    gom = StatelessGraphObjectManager(recording)
    model = ModelRegistry().fragment(Named)
    written, _ = await gom._condition(model, refs(Named).name.eq_ignore_case("Ada"), None)  # pyright: ignore[reportPrivateUsage]
    assert written is not None and "/*drivine:calls casing*/" in written
    assert casing_flags(compiler_casing) == [True]
    assert session.run == []


async def test_a_grouped_read_that_ignores_case_is_written_with_the_casing_out_where_the_session_may_not_call_them(
    compiler_casing: list[dict[str, Any]],
):
    g = a_graph()
    gom, recording = manager(Session(casing=(904,)), g)
    await gom.groups.load(Named, keys={"name": key(refs(Named).name)}, where=refs(Named).name.eq_ignore_case("Ada"))
    assert casing_flags(compiler_casing)[-1] is False
    (spec,) = recording.specs
    assert spec.stored_functions is None or not spec.stored_functions.casing


async def test_a_backend_without_casing_compiles_its_fragments_with_the_flag_off(
    compiler_casing: list[dict[str, Any]],
):
    model = ModelRegistry().fragment(Named)
    where = refs(Named).name.contains_ignore_case("da")
    OracleBackend(OracleGraph("g")).render_where(where, model, labels)
    written, _ = OracleBackend(OracleGraph("g")).without_casing().render_where(where, model, labels)
    assert casing_flags(compiler_casing) == [True, False]
    assert "/*drivine:calls casing*/" not in written


@pytest.mark.parametrize("casing", ["found", 904])
async def test_a_views_own_fragments_are_written_with_the_casing_out_where_the_session_may_not_call_them(
    monkeypatch: pytest.MonkeyPatch, compiler_casing: list[dict[str, Any]], casing: int | str
):
    # A view's path ordered by a hop's property is a fragment of the view's own (SqlViews), compiled with the session's
    # flag as the DSL's are: here the fake module has every order fragment case its key, as one by a lowered key would.
    monkeypatch.setattr(sys.modules[__name__], "CASED", ('"order"',))
    g = a_graph()
    session = Session(casing=(casing,))
    gom, recording = manager(session, g)
    await gom.load(ActorStats, "a1")
    stored = casing == "found"
    # Written with the flag on, and, where the session may not call the functions, written again with it off.
    flags = casing_flags(compiler_casing)
    if stored:
        assert flags and all(flags)
    else:
        assert True in flags and flags[flags.index(False) :] == [False] * (len(flags) - flags.index(False))
    (spec,) = recording.specs
    assert (spec.stored_functions is not None and spec.stored_functions.casing) == stored
    assert session.checks == [casing_probe(g)]


def test_a_backend_without_casing_writes_a_views_own_fragments_with_the_flag_off_on_a_load_and_a_search(
    monkeypatch: pytest.MonkeyPatch, compiler_casing: list[dict[str, Any]]
):
    monkeypatch.setattr(sys.modules[__name__], "CASED", ('"order"',))
    model = ModelRegistry().view(ActorStats)
    backend = OracleBackend(OracleGraph("g")).without_casing()
    search = NearestSearch("Person", "embedding", "COSINE", 3, dimensions=3)
    for statement in (backend.load_all_views(model), backend.load_view(model), backend.nearest(model, search)):
        assert statement.calls is None or not statement.calls.casing
    flags = casing_flags(compiler_casing)
    assert flags and not any(flags)


# The save's block and the fill of the lowercased copies: both forms, the session runs the one it may.


class Ci(NodeFragment, labels=["CasingCi"]):
    id: Annotated[str, NodeId()]
    email: Annotated[str | None, CaseInsensitive()] = None


def test_a_block_that_lowers_a_copy_is_written_twice_by_the_modules_lowering(module_casing: list[dict[str, Any]]):
    registry = ModelRegistry()
    backend = OracleBackend(OracleGraph("g"))
    model = registry.fragment(Ci)
    saved = backend.save(model, Ci(id="c1", email="A@X.com"), None, False, registry)
    assert "v := g_lower(t);" in saved.text
    assert saved.casing_inline is not None
    assert f"SELECT {inline_lowering('t')} INTO v FROM DUAL;" in saved.casing_inline
    assert "g_lower(" not in saved.casing_inline
    # Only the lowering differs: the module writes it, the library never rewrites its text.
    assert saved.casing_inline.replace(f"SELECT {inline_lowering('t')} INTO v FROM DUAL;", "") == saved.text.replace(
        "v := g_lower(t);", ""
    )
    for statement in (backend.patch_one(model), backend.patch_many(model)):
        assert "v := g_lower(t);" in statement.text
        assert statement.casing_inline is not None and "INTO v FROM DUAL;" in statement.casing_inline
        assert statement.spec({"id": "c1", "set": {}, "rows": []}).casing_inline == statement.casing_inline
    assert {it["lowering"]["casingStored"] for it in module_casing} == {True, False}


def test_a_block_that_lowers_no_copy_has_one_form():
    statement = OracleBackend(OracleGraph("g")).patch_one(ModelRegistry().fragment(Named))
    assert statement.casing_inline is None


def test_the_fill_is_written_twice_by_the_modules_lowering(module_casing: list[dict[str, Any]]):
    copies = schema_grammar_for(DatabaseType.ORACLE).lower_copies
    value = "JSON_VALUE(n.props, '$.email' RETURNING CLOB)"
    assert copies.fill_casing_inline is not None
    stored = copies.fill("CiAccount", "email", 100)
    inline = copies.fill_casing_inline("CiAccount", "email", 100)
    assert f"= drivine_lower({value}) REMOVE ON NULL" in stored
    assert f"|| ' ', drivine_lower({value}) || ' ') <> 0" in stored
    assert f"= {inline_lowering(value)} REMOVE ON NULL" in inline
    assert f"|| ' ', {inline_lowering(value)} || ' ') <> 0" in inline
    assert "drivine_lower(" not in inline
    assert {"store": "oracle", "graph": "drivine", "lowering": {"value": value, "casingStored": False}} in module_casing
    # Postgres's fill stays its own, calling <graph>_lower, which it always makes.
    assert schema_grammar_for(DatabaseType.POSTGRES).lower_copies.fill_casing_inline is None


@pytest.mark.parametrize("casing", ["found", 904])
async def test_the_session_runs_the_form_it_may(casing: int | str):
    g = a_graph()
    session = Session(casing=(casing,))
    statement = GraphStatement("BEGIN stored; END;", casing_inline="BEGIN inline; END;")
    await connection(session, g).query(statement.spec())
    assert session.statements == ["BEGIN stored; END;" if casing == "found" else "BEGIN inline; END;"]
    # One with no second form asks nothing.
    await connection(session, g).query(GraphStatement("BEGIN other; END;").spec())
    assert len(session.checks) == 1


def test_the_sync_session_runs_the_form_it_may_too():
    g = a_graph()

    class SyncSession(Session):
        def cursor(self) -> Any:
            session = self

            class SyncCursor:
                description: Any = None

                def prepare(self, *_: Any, **__: Any) -> None:
                    pass

                def execute(self, statement: str, parameters: Any = None, **_: Any) -> None:
                    session.run.append(statement)
                    if statement == casing_probe(g):
                        raise ora(904)

                def fetchall(self) -> list[Any]:
                    return []

                def getimplicitresults(self) -> list[Any]:
                    return []

                def close(self) -> None:
                    pass

            return SyncCursor()

    session = SyncSession()
    statement = GraphStatement("BEGIN stored; END;", casing_inline="BEGIN inline; END;")
    SyncOracleConnection(session, None, "s", g, "db|me").query(statement.spec())
    assert session.run == [casing_probe(g), "BEGIN inline; END;"]


async def test_a_fill_hands_its_second_form_to_the_schema_connection():
    ran: list[tuple[str, Any]] = []

    async def run(statement: str, bindings: Mapping[str, Any] | None, casing_inline: str | None = None) -> list[Any]:
        ran.append((statement, casing_inline))
        return []

    copies = schema_grammar_for(DatabaseType.ORACLE).lower_copies

    async def resolve() -> None:
        pass

    await LowerCopyCatalog(run, copies, resolve).fill_in("CiAccount", ["email"], True)
    (fill, inline), _record = ran
    assert inline == copies.fill_casing_inline("CiAccount", "email", 10_000)  # type: ignore[misc]
    assert fill == copies.fill("CiAccount", "email", 10_000)


@pytest.mark.parametrize("casing", ["found", 904])
async def test_the_schema_executor_runs_the_form_the_session_may(casing: int | str):
    g = a_graph()
    session = Session(casing=(casing,))
    executor = SchemaExecutor(Provider(session, g))  # pyright: ignore[reportArgumentType]
    await executor.run("BEGIN stored; END;", None, casing_inline="BEGIN inline; END;")
    assert session.statements == ["BEGIN stored; END;" if casing == "found" else "BEGIN inline; END;"]
    assert await executor.casing_stored() == (casing == "found")


async def test_a_schema_connection_the_probe_fails_on_is_released_and_the_error_wrapped():
    released: list[Any] = []

    class Releasing(Provider):
        async def connect(self) -> OracleConnection:
            async def release(session: Any) -> None:
                released.append(session)

            return OracleConnection(self.session, release, "s", self.graph_name, "db|me")

    session = Session(casing=(600,))
    executor = SchemaExecutor(Releasing(session, a_graph()))  # pyright: ignore[reportArgumentType]
    with pytest.raises(DrivineError, match="ORA-00600"):
        await executor.casing_stored()
    assert released == [session]


def test_a_module_that_writes_no_lowering_is_refused_as_older_than_this_drivine(
    monkeypatch: pytest.MonkeyPatch,
):
    from drivine.backend import store_statements as statements

    monkeypatch.setattr(statements, "_answer", lambda *_: {})
    with pytest.raises(DrivineError, match="drivine-cypher-compiler is older"):
        lowering("g", "t", True)


# The schema plan: asked with casingStored as the probe finds it, on the start and every resume.


class Plan:
    """A plan of two rounds of no actions, which keeps each question it is asked."""

    def __init__(self) -> None:
        self.asked: list[dict[str, Any]] = []

    def ask(self, question: Mapping[str, Any]) -> dict[str, Any]:
        self.asked.append(dict(question))
        if len(self.asked) < 3:
            return {"run": [], "state": f"s{len(self.asked)}"}
        return {"done": {}}


class Host:
    def __init__(self, casing: bool | None) -> None:
        self.casing = casing
        self.asked = 0

    async def casing_stored(self) -> bool | None:
        self.asked += 1
        return self.casing


@pytest.mark.parametrize("casing", [True, False])
async def test_the_plan_is_asked_with_the_flag_on_its_start_and_every_resume(casing: bool):
    plan, host = Plan(), Host(casing)
    await run_plan(plan, {"type": "item"}, host)  # pyright: ignore[reportArgumentType]
    assert [it["casingStored"] for it in plan.asked] == [casing] * 3
    assert "start" in plan.asked[0] and all("resume" in it for it in plan.asked[1:])
    # Asked of once, so a plan never samples by one lowering and goes on by the other.
    assert host.asked == 1


async def test_a_plan_of_another_store_is_asked_without_it():
    plan = Plan()
    await run_plan(plan, {"type": "item"}, Host(None))  # pyright: ignore[reportArgumentType]
    assert all("casingStored" not in it for it in plan.asked)


@pytest.mark.parametrize("oracle", [True, False])
async def test_the_sql_hosts_asks_a_schema_session_only_on_oracle(oracle: bool):
    class Executor:
        async def casing_stored(self) -> bool:
            return False

    host = SqlPlanHost(Executor(), None, None, lambda: None, oracle)  # pyright: ignore[reportArgumentType]
    assert await host.casing_stored() == (False if oracle else None)


async def test_the_plans_request_carries_the_flag_beside_the_store(monkeypatch: pytest.MonkeyPatch):
    from drivine.schema.schema_plan import SchemaPlan

    asked: list[dict[str, Any]] = []

    def answered(request: Mapping[str, Any], store: str) -> dict[str, Any]:
        asked.append(dict(request))
        return {"done": {}}

    monkeypatch.setattr(shared_compiler, "module_answer", answered)
    await run_plan(SchemaPlan("oracle", "g"), {"type": "item"}, Host(False))  # pyright: ignore[reportArgumentType]
    (request,) = asked
    assert request["schemaPlan"]["store"] == "oracle" and request["schemaPlan"]["graph"] == "g"
    assert request["schemaPlan"]["casingStored"] is False and "start" in request["schemaPlan"]


# What only the real module of 0.71.0 gives.


def test_the_real_module_writes_the_probe_and_both_lowerings(monkeypatch: pytest.MonkeyPatch):
    from drivine.backend import store_statements as statements

    monkeypatch.undo()
    monkeypatch.setattr(statements, "_asked", {})
    monkeypatch.setattr(statements, "_lowerings", {})
    probes: dict[str, str] = (store_statements("oracle", "g").stored_functions or {}).get("probes", {})
    assert probes["casingStored"] == casing_probe("g")
    assert lowering("g", "t", True, into="v") == "v := g_lower(t);"
    inline = lowering("g", "t", False, into="v")
    assert inline.startswith("SELECT ") and inline.endswith(" INTO v FROM DUAL;") and "g_lower(" not in inline
    assert lowering("g", "x", True) == "g_lower(x)"


def test_the_real_compiler_says_a_statement_calls_the_functions_and_writes_them_out_without_them(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(shared_compiler, "_fragments_answered", OrderedDict())
    stored = shared_compiler.compile_cypher("RETURN toLower($p) AS l", {"p": "A"}, "ORACLE", "g")
    inline = shared_compiler.compile_cypher("RETURN toLower($p) AS l", {"p": "A"}, "ORACLE", "g", casing_stored=False)
    assert stored.calls_stored_casing and "g_lower" in stored.sql
    assert not inline.calls_stored_casing and "g_lower" not in inline.sql
    fragment = shared_compiler.compile_fragment(
        "ORACLE",
        "g",
        "condition",
        "toLower(n.name) = toLower($p)",
        {"n": shared_compiler.FragmentVariable("n_")},
        {"p": "A"},
    )
    assert fragment.calls_stored_casing
