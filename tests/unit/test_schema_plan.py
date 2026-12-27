"""
drivine-python's side of the shared module's schema plan (schema_plan, schema_plan_driver, planned_managers): its specs,
items and results as the module reads and writes them, each driver's error as the module's rules read it, the options a
failure names, and how a plan's actions are run and its failures raised. plans.yaml pins the plan's decisions, which the
module's own tests check on every target. Drivine for TypeScript's SchemaPlan.spec, ported.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

import pytest

from drivine import DatabaseType, ReusedIdsError
from drivine.drivine_error import DrivineError
from drivine.schema.engine_vector_options import EngineVectorOptions
from drivine.schema.full_text_index_spec import FullTextIndexSpec
from drivine.schema.planned_managers import PlannedConstraintManager, PlannedIndexManager, SchemaPlanning
from drivine.schema.range_index_spec import RangeIndexSpec
from drivine.schema.schema_grammar import schema_grammar_for
from drivine.schema.schema_plan import (
    DRIVINE4J_SETTINGS,
    SCHEMA_OPTIONS,
    SchemaPlan,
    causes,
    ensure_result,
    module_spec,
    plain,
    plan_spec,
    with_option_names,
)
from drivine.schema.schema_plan_driver import plan_item
from drivine.schema.schema_specs import full_text_index, range_index, uniqueness_constraint, vector_index
from drivine.schema.vector_index_spec import VectorIndexSpec
from drivine.sync.schema.planned_managers import PlannedConstraintManager as SyncPlannedConstraintManager
from drivine.sync.schema.planned_managers import SchemaPlanning as SyncSchemaPlanning

Api = Literal["async", "sync"]
APIS: list[Api] = ["async", "sync"]


class Host:
    """
    A plan's host whose statements `answer` answers, each recorded in `ran`. Where `answer` gives no row for an ensure's
    take of its turn to build an item on Postgres (drivine-cypher-spec#382), the host grants it with one, as drivine4j's
    RecordingStore does: with none, the ensure would poll for its turn as long as a build is waited for.
    """

    def __init__(self, answer: Callable[[str], list[Any]] = lambda _: []) -> None:
        self.answer = answer
        self.ran: list[str] = []
        self.once: list[str] = []
        """The statements run `once`, as the planner marks an `execute` of `retry` ONCE."""
        self.executor: Any = None
        self.copies: Any = None
        self.told = 0
        self.casing: bool | None = None
        """What the host says of whether a session may call the Oracle graph's functions of casing: None, unasked."""

    async def run(
        self, statement: str | Mapping[str, Any], parameters: Mapping[str, Any], once: bool = False
    ) -> list[Any]:
        return self.answered(statement, once)

    def answered(self, statement: str | Mapping[str, Any], once: bool) -> list[Any]:
        """Records `statement`, as run `once` or not, and gives its rows."""
        self.ran.append(str(statement))
        if once:
            self.once.append(str(statement))
        rows = self.answer(str(statement))
        return rows or (["recording"] if claims(str(statement)) else [])

    async def marker(self, statement: str, parameters: Mapping[str, Any], compiled: bool, rows: bool) -> list[Any]:
        self.ran.append(statement)
        return []

    async def read_lower_copies(self) -> list[list[str]] | None:
        return None

    async def fill_lower_copies(self, label: str, properties: Sequence[str]) -> bool:
        return False

    def changed(self) -> None:
        self.told += 1

    async def casing_stored(self) -> bool | None:
        return self.casing


class SyncHost:
    """`host` as the sync API's plan driver calls one: its statements answered and recorded in `host`."""

    def __init__(self, host: Host) -> None:
        self.host = host
        self.executor: Any = None
        self.copies: Any = None

    def run(self, statement: str | Mapping[str, Any], parameters: Mapping[str, Any], once: bool = False) -> list[Any]:
        return self.host.answered(statement, once)

    def marker(self, statement: str, parameters: Mapping[str, Any], compiled: bool, rows: bool) -> list[Any]:
        self.host.ran.append(statement)
        return []

    def read_lower_copies(self) -> list[list[str]] | None:
        return None

    def fill_lower_copies(self, label: str, properties: Sequence[str]) -> bool:
        return False

    def changed(self) -> None:
        self.host.changed()

    def casing_stored(self) -> bool | None:
        return self.host.casing


def claims(statement: str) -> bool:
    """Whether `statement` takes an ensure's turn to build an item on Postgres: an insert of a `CLAIM:<kind>` row."""
    return statement.lstrip().upper().startswith("INSERT INTO") and "'CLAIM:" in statement


def planning(store: Any, host: Host) -> SchemaPlanning:
    return SchemaPlanning(SchemaPlan(store, "drivine"), "db", host)  # pyright: ignore[reportArgumentType]


@pytest.mark.parametrize(
    "spec",
    [
        range_index("Person", "name"),
        RangeIndexSpec("Person", ("name", "born"), ignore_case=True, name="by_name"),
        uniqueness_constraint("Person", "email", node_id_property="id"),
        full_text_index("Note", ["title", "body"]),
        FullTextIndexSpec("Note", ("body",), analyzer="english"),
        VectorIndexSpec(
            "Doc",
            ("embedding",),
            3,
            "EUCLIDEAN",
            hnsw_m=16,
            engine_options=(EngineVectorOptions("Neo4j", quantization_enabled=True),),
        ),
    ],
)
def test_writes_each_kind_of_spec_as_the_module_reads_one_and_reads_it_back_as_it_was_declared(spec: Any):
    assert plan_spec(module_spec(spec)) == spec


def test_reads_a_result_as_the_module_writes_it_a_drifts_item_and_a_violations_sample_kept():
    spec = vector_index("Doc", "embedding", 4)
    drift = ensure_result({"drift": {"existing": {"label": "Doc", "properties": ["embedding"], "dimensions": 3}}}, spec)
    assert drift.status == "DRIFT" and drift.found is not None and drift.found.dimensions == 3
    sample = [{"properties": {"code": "dup"}, "count": 2, "nodes": []}]
    violation = ensure_result({"violation": {"sample": sample}}, spec)
    assert violation.status == "VIOLATION" and violation.sample == tuple(sample)
    assert ensure_result({"created": {}}, spec).status == "CREATED"
    with pytest.raises(DrivineError, match="doesn't know: sideways"):
        ensure_result({"sideways": {}}, spec)


class PostgresError(Exception):
    sqlstate = "23505"


class OracleError:
    full_code = "ORA-00955"
    code = 955


class Neo4jError(Exception):
    code = "Neo.ClientError.Schema.EquivalentSchemaRuleAlreadyExists"
    gql_status = "22N71"


class SqliteError(Exception):
    result = 19


def test_gives_each_drivers_error_to_the_modules_rules_by_its_state_number_or_code_and_any_other_by_its_message():
    assert causes(PostgresError("dup"))[0] == {
        "sqlState": "23505", "vendorCode": 0, "code": None, "gqlStatus": None, "message": "dup",
    }  # fmt: skip
    assert causes(Exception(OracleError()))[0]["vendorCode"] == 955
    neo4j = causes(Neo4jError("there"))[0]
    assert (neo4j["code"], neo4j["gqlStatus"]) == (Neo4jError.code, "22N71")
    assert causes(SqliteError("constraint"))[0]["vendorCode"] == 19
    assert causes(RuntimeError("plain"))[0] == {
        "sqlState": None, "vendorCode": None, "code": None, "gqlStatus": None, "message": "plain",
    }  # fmt: skip


def test_gives_a_listings_values_as_plain_json_keeping_what_each_is():
    row = {
        "n": 2**70, "whole": Decimal("3"), "part": Decimal("1.5"), "at": datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC),
        "raw": b"ok", "names": frozenset({"a"}),
    }  # fmt: skip
    assert plain(row) == (
        f'{{"n":{2**70},"whole":3,"part":1.5,"at":"2024-01-02T03:04:05+00:00","raw":"ok","names":["a"]}}'
    )
    with pytest.raises(TypeError, match="object"):
        plain({"x": object()})


def test_gives_a_failures_chain_outermost_first():
    try:
        try:
            raise PostgresError("inner")
        except PostgresError as inner:
            raise DrivineError("outer") from inner
    except DrivineError as outer:
        chain = causes(outer)
    assert [it["message"] for it in chain] == ["outer", "inner"]


def test_names_schema_options_where_a_plans_failure_names_drivine4js_settings():
    named = with_option_names(f"3 problem(s). {DRIVINE4J_SETTINGS}")
    assert named == f"3 problem(s). {SCHEMA_OPTIONS}"
    assert "drivine.schema" not in named and "recreate_on_drift" in named


async def test_raises_the_error_an_action_got_as_it_got_it_where_its_failure_ends_the_plan():
    reset = ConnectionResetError("connection reset")

    def answer(statement: str) -> list[Any]:
        if statement.startswith("CREATE"):
            raise reset
        return []

    host = Host(answer)
    with pytest.raises(ConnectionResetError) as raised:
        await plan_item(SchemaPlan("sqlite", "drivine"), "db", host, "ENSURE", range_index("Person", "name"))  # pyright: ignore[reportArgumentType]
    assert raised.value is reset


async def test_raises_a_graph_refused_for_every_owner_out_of_its_round_unanswered_planning_nothing_more(
    monkeypatch: pytest.MonkeyPatch,
):
    asked: list[Mapping[str, Any]] = []
    ask = SchemaPlan.ask

    def recorded(self: SchemaPlan, question: Mapping[str, Any]) -> dict[str, Any]:
        asked.append(question)
        return ask(self, question)

    monkeypatch.setattr(SchemaPlan, "ask", recorded)
    refused = ReusedIdsError("drivine", "/data/graph.db")

    def answer(_: str) -> list[Any]:
        raise refused

    with pytest.raises(ReusedIdsError) as raised:
        await plan_item(SchemaPlan("sqlite", "drivine"), "db", Host(answer), "ENSURE", range_index("Person", "name"))  # pyright: ignore[reportArgumentType]
    assert raised.value is refused
    assert not any("resume" in it for it in asked)


async def test_recreate_raises_where_a_table_stands_under_the_indexs_name_dropping_nothing_as_drivine4j(
    caplog: pytest.LogCaptureFixture,
):
    def answer(statement: str) -> list[Any]:
        # Postgres's listing, which names a table that stands under the range index's name.
        if "SELECT listed" in statement:
            return [
                {
                    "type": "r",
                    "table": None,
                    "where": None,
                    "method": "heap",
                    "object": "drivine_ix2_personname_44ce5436",
                }
            ]
        return []

    host = Host(answer)
    manager = PlannedIndexManager(planning("postgres", host), schema_grammar_for(DatabaseType.POSTGRES))
    with caplog.at_level(logging.CRITICAL), pytest.raises(DrivineError) as raised:
        await manager.recreate(range_index("Person", "name"))
    assert str(raised.value).startswith(
        "Could not recreate RANGE_INDEX on Person[name]: drivine_ix2_personname_44ce5436, an object Drivine didn't "
        "make, stands under its name. Drop or rename it"
    )
    # The listing names pg_stat_progress_create_index, to tell a build under way from one left invalid
    # (liberation-data/drivine-cypher-spec#381): a SELECT makes and drops nothing.
    made = [it for it in host.ran if not it.lstrip().upper().startswith("SELECT")]
    assert not [it for it in made if "DROP" in it.upper() or "CREATE" in it.upper()]


async def test_reads_the_data_once_the_store_refuses_a_constraint_a_sample_size_of_0_giving_a_violation_with_none(
    caplog: pytest.LogCaptureFixture,
):
    def answer(statement: str) -> list[Any]:
        if "CREATE UNIQUE INDEX" in statement:
            raise PostgresError("could not create unique index")
        # The sample of the keys held more than once.
        return [{"properties": {"email": "a"}, "count": 2, "nodes": []}] if "'count', COUNT(*)" in statement else []

    host = Host(answer)
    manager = PlannedConstraintManager(planning("postgres", host), schema_grammar_for(DatabaseType.POSTGRES))
    with caplog.at_level(logging.CRITICAL):
        result = await manager.ensure(uniqueness_constraint("Person", "email"), 0)
    assert result.status == "VIOLATION" and result.sample == ()
    created = next(i for i, it in enumerate(host.ran) if "CREATE UNIQUE INDEX" in it)
    assert any("'count', COUNT(*)" in it for it in host.ran[created + 1 :])


@pytest.mark.parametrize("api", APIS)
async def test_gives_a_postgres_builds_deadlock_to_the_planner_which_reads_the_online_builds_before_building_again(
    caplog: pytest.LogCaptureFixture, api: Api
):
    # A build Postgres cancels as a deadlock with another online build (40P01) is the planner's to read
    # (liberation-data/drivine-cypher-spec#382): the driver runs it once, as its `retry` says, and the planner waits
    # until no online build is under way on the node table before it builds again (drivine-python#572).
    class Deadlocked(Exception):
        sqlstate = "40P01"

    builds = 0

    def answer(statement: str) -> list[Any]:
        nonlocal builds
        if "CREATE UNIQUE INDEX CONCURRENTLY" in statement:
            builds += 1
            if builds == 1:
                raise Deadlocked("deadlock detected")
        return []

    host = Host(answer)
    spec = uniqueness_constraint("Person", "email")
    with caplog.at_level(logging.CRITICAL), pytest.raises(DrivineError):
        # The host never lists the constraint it made, so the ensure ends failed: what it ran is what is read here.
        if api == "async":
            await PlannedConstraintManager(
                planning("postgres", host), schema_grammar_for(DatabaseType.POSTGRES)
            ).ensure(spec, 0)
        else:
            sync = SyncSchemaPlanning(SchemaPlan("postgres", "drivine"), "db", SyncHost(host))  # pyright: ignore[reportArgumentType]
            SyncPlannedConstraintManager(sync, schema_grammar_for(DatabaseType.POSTGRES)).ensure(spec, 0)
    first = next(i for i, it in enumerate(host.ran) if "CREATE UNIQUE INDEX CONCURRENTLY" in it)
    assert host.ran[first] in host.once
    again = next(i for i, it in enumerate(host.ran) if i > first and "CREATE UNIQUE INDEX CONCURRENTLY" in it)
    assert any("pg_stat_progress_create_index" in it for it in host.ran[first + 1 : again])


async def test_a_statement_that_makes_or_drops_an_item_tells_the_host_its_items_changed():
    host = Host()
    await plan_item(SchemaPlan("sqlite", "drivine"), "db", host, "ENSURE", range_index("Person", "name"))  # pyright: ignore[reportArgumentType]
    assert any(it.startswith("CREATE") for it in host.ran)
    assert host.told > 0


class NoCopiesHost(Host):
    """A host whose manager reads the lowercased copies as none recorded, and has no store to fill them in through."""

    async def read_lower_copies(self) -> list[list[str]] | None:
        return []


@pytest.mark.parametrize("host", [Host(), NoCopiesHost()], ids=["unread", "unfilled"])
async def test_an_index_that_ignores_case_is_refused_making_nothing_where_no_lowercased_copies_can_be_kept(host: Host):
    with pytest.raises(DrivineError) as raised:
        await plan_item(
            SchemaPlan("sqlite", "drivine"),  # pyright: ignore[reportArgumentType]
            "db",
            host,
            "ENSURE",
            RangeIndexSpec("Person", ("name",), ignore_case=True),
        )
    assert "The lowercased copies can't be read or filled in" in str(raised.value)
    assert not [it for it in host.ran if "CREATE" in it.upper()]


async def test_a_listing_the_store_refuses_is_read_as_holding_none():
    def answer(_: str) -> list[Any]:
        raise PostgresError("permission denied for table drivine_schema")

    host = Host(answer)
    indexes = PlannedIndexManager(planning("postgres", host), schema_grammar_for(DatabaseType.POSTGRES))
    constraints = PlannedConstraintManager(planning("postgres", host), schema_grammar_for(DatabaseType.POSTGRES))
    assert await indexes.list() == []
    assert await constraints.list() == []
    assert not await constraints.in_force(uniqueness_constraint("Person", "email"))


@pytest.mark.parametrize(
    ("listings", "waited", "expected"),
    [
        ([[{"buildInProgress": True}], [{"buildInProgress": False}]], 60.0, True),
        ([[{"buildInProgress": True}]], 0.0, False),
        ([[{"buildFailed": True}]], 60.0, False),
    ],
    ids=["built-while-waited-on", "still-building-past-the-timeout", "build-failed"],
)
async def test_a_constraint_is_in_force_once_built_and_not_where_its_build_failed_or_outlasts_the_wait(
    monkeypatch: pytest.MonkeyPatch, listings: list[list[dict[str, Any]]], waited: float, expected: bool
):
    from drivine.schema import planned_managers

    looks: list[None] = []

    async def listed(*_: Any) -> list[dict[str, Any]]:
        looks.append(None)
        return listings[min(len(looks), len(listings)) - 1]

    monkeypatch.setattr(planned_managers, "listed", listed)
    monkeypatch.setattr(planned_managers, "BUILD_POLL", 0)
    host = Host()
    constraints = PlannedConstraintManager(
        planning("postgres", host), schema_grammar_for(DatabaseType.POSTGRES), build_timeout=waited
    )
    assert await constraints.in_force(uniqueness_constraint("Person", "email")) is expected
    assert len(looks) == (2 if expected else 1)
