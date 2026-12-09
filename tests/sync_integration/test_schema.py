# Written by scripts/unasync.py from tests/integration/test_schema.py:
# change that, and run the script again.
import logging
import re
import uuid
from typing import Annotated, Any, Literal

import pytest

from drivine.schema.ensure_result import EnsureResult
from drivine.schema.schema_item import SchemaItem
from drivine.sync import (
    DatabaseType,
    DrivineError,
    EngineVectorOptions,
    FullTextIndex,
    NodeFragment,
    NodeId,
    PersistenceManager,
    QuerySpecification,
    RangeIndex,
    SchemaCatalog,
    SchemaManager,
    SchemaOptions,
    StatelessGraphObjectManager,
    Unique,
    VectorIndex,
    full_text_index,
    range_index,
    uniqueness_constraint,
    vector_index,
)
from drivine.sync.manager.graph_object_manager_factory import GraphObjectManagerFactory
from drivine.sync.schema.index_manager import IndexNotBuilt
from drivine.sync.schema.planned_managers import SQL_STORES
from tests.sync_integration.stores import create


@pytest.fixture
def gom(pm: PersistenceManager) -> StatelessGraphObjectManager:
    return StatelessGraphObjectManager(pm)


@pytest.fixture
def label() -> str:
    """A label of the test's own, so schema items, which outlive a test's data, don't meet another test's."""
    return f"T{uuid.uuid4().hex[:10]}"


class TestIndexes:
    def test_range_index_is_made_once_and_dropped(self, gom, label):
        spec = range_index(label, ["a", "b"])
        assert (gom.indexes.ensure(spec)).status == "CREATED"
        assert (gom.indexes.ensure(spec)).status == "ALREADY_MATCHING"
        held = [it for it in gom.indexes.list("RANGE") if it.label == label]
        assert {p for it in held for p in it.properties} == {"a", "b"}
        gom.indexes.drop(spec)
        assert [it for it in gom.indexes.list("RANGE") if it.label == label] == []

    def test_vector_index_drift_and_recreate(self, gom, label):
        spec = vector_index(label, "embedding", 3, "COSINE")
        assert (gom.indexes.ensure(spec)).status == "CREATED"
        assert (gom.indexes.ensure(spec)).status == "ALREADY_MATCHING"
        wider = vector_index(label, "embedding", 4, "COSINE")
        drift = gom.indexes.ensure(wider)
        assert drift.status == "DRIFT" and drift.found is not None and drift.found.dimensions == 3
        assert (gom.indexes.recreate(wider)).status == "RECREATED"
        assert (gom.indexes.ensure(wider)).status == "ALREADY_MATCHING"
        gom.indexes.drop(wider)

    def test_a_pinned_quantization_reads_back_matches_and_drifts_when_pinned_the_other_way(self, gom, pm, label):
        if pm.type is not DatabaseType.NEO4J:
            pytest.skip("Quantization is a Neo4j option.")
        unquantized = vector_index(
            label, "embedding", 4, "COSINE", engine_options=(EngineVectorOptions("Neo4j", quantization_enabled=False),)
        )
        assert (gom.indexes.ensure(unquantized)).status == "CREATED"
        [listed] = [it for it in gom.indexes.list("VECTOR") if it.label == label]
        assert listed.quantization_enabled is False
        assert (gom.indexes.ensure(unquantized)).status == "ALREADY_MATCHING"
        quantized = vector_index(
            label, "embedding", 4, "COSINE", engine_options=(EngineVectorOptions("Neo4j", quantization_enabled=True),)
        )
        drift = gom.indexes.ensure(quantized)
        assert drift.status == "DRIFT" and drift.found is not None and drift.found.quantization_enabled is False
        assert (gom.indexes.recreate(quantized)).status == "RECREATED"
        [listed] = [it for it in gom.indexes.list("VECTOR") if it.label == label]
        assert listed.quantization_enabled is True
        gom.indexes.drop(quantized)

    def test_full_text_index(self, gom, label):
        spec = full_text_index(label, ["title", "body"])
        assert (gom.indexes.ensure(spec)).status == "CREATED"
        assert (gom.indexes.ensure(spec)).status == "ALREADY_MATCHING"
        gom.indexes.drop(spec)
        assert (gom.indexes.ensure(spec)).status == "CREATED"
        gom.indexes.drop(spec)


class TestConstraints:
    def test_made_once_and_dropped(self, gom, label):
        spec = uniqueness_constraint(label, "code")
        assert (gom.constraints.ensure(spec)).status == "CREATED"
        assert (gom.constraints.ensure(spec)).status == "ALREADY_MATCHING"
        create(gom.persistence_manager, label, {"code": "x"})
        with pytest.raises(DrivineError):
            create(gom.persistence_manager, label, {"code": "x"})
        gom.constraints.drop(spec)
        assert not [it for it in gom.constraints.list() if it.label == label]

    def test_reports_data_that_breaks_it(self, gom, label):
        create(gom.persistence_manager, label, {"code": "dup"}, {"code": "dup"}, {"code": "u"})
        result = gom.constraints.ensure(uniqueness_constraint(label, "code"))
        assert result.status == "VIOLATION" and result.sample is not None
        [held] = result.sample
        assert held["properties"] == {"code": "dup"} and held["count"] == 2 and len(held["nodes"]) == 2
        assert not [it for it in gom.constraints.list() if it.label == label]

    def test_with_no_sample_asked_the_engine_refuses_data_that_breaks_it(self, gom, pm, label):
        if pm.type is DatabaseType.FALKORDB:
            pytest.skip("FalkorDB doesn't refuse the constraint: it fails to build it, which is a VIOLATION")
        create(gom.persistence_manager, label, {"code": "dup"}, {"code": "dup"})
        if pm.type in SQL_STORES:
            # The shared module's plan reads the data to confirm a VIOLATION, reporting no key, as drivine4j does.
            result = gom.constraints.ensure(uniqueness_constraint(label, "code"), 0)
            assert result.status == "VIOLATION" and result.sample == ()
            return
        with pytest.raises(Exception, match=None):  # each engine words its refusal its own way
            gom.constraints.ensure(uniqueness_constraint(label, "code"), 0)

    def test_on_falkordb_a_failed_build_is_dropped_and_a_violation_then_made_once_the_data_is_clean(
        self, gom, pm, label
    ):
        if pm.type is not DatabaseType.FALKORDB:
            pytest.skip("only FalkorDB builds a constraint in the background")
        spec = uniqueness_constraint(label, "code")
        create(gom.persistence_manager, label, {"code": "dup"}, {"code": "dup"})

        # With no sample asked, the data is read once the build has failed, to confirm the violation, as drivine4j does.
        assert gom.constraints.ensure(spec, 0) == EnsureResult("VIOLATION", spec, sample=())
        listed = QuerySpecification[Any](f"CALL db.constraints() YIELD label WHERE label = '{label}' RETURN label")
        assert pm.query(listed) == [], "the failed constraint was dropped"

        pm.execute(QuerySpecification[Any](f"MATCH (n:{label}) DELETE n"))
        assert (gom.constraints.ensure(spec)).status == "CREATED"
        gom.constraints.drop(spec)

    def test_a_violations_sample_names_the_conflicting_nodes(self, gom, label):
        create(gom.persistence_manager, label, {"code": "dup", "name": "a"}, {"code": "dup", "name": "b"})
        create(gom.persistence_manager, label, {"code": "u", "name": "c"})

        result = gom.constraints.ensure(uniqueness_constraint(label, "code", node_id_property="name"))

        assert result.status == "VIOLATION" and result.sample is not None
        [held] = result.sample
        assert held["properties"] == {"code": "dup"} and held["count"] == 2
        assert len({it["elementId"] for it in held["nodes"]}) == 2, "two distinct ids"
        assert sorted(it["name"] for it in held["nodes"]) == ["a", "b"]

    def test_a_violations_sample_names_as_many_keys_and_as_many_of_each_ones_nodes_as_its_size(self, gom, label):
        codes = ["a", "a", "a", "b", "b", "b", "c", "c", "c"]
        create(gom.persistence_manager, label, *({"code": it, "name": f"k{i}"} for i, it in enumerate(codes)))

        result = gom.constraints.ensure(uniqueness_constraint(label, "code", node_id_property="name"), 2)

        assert result.status == "VIOLATION" and result.sample is not None
        assert len(result.sample) == 2
        for held in result.sample:
            assert held["count"] == 3 and len(held["nodes"]) == 2
            holders = {f"k{i}" for i, it in enumerate(codes) if it == held["properties"]["code"]}
            assert {it["name"] for it in held["nodes"]} <= holders

    def test_a_violations_sample_names_many_nodes_of_a_key_when_its_size_asks_for_them(self, gom, label):
        # 150 nodes of one key, each named by an id of 13 characters, pass the 4000 bytes Oracle aggregates text into.
        names = [f"node-key-{i:04d}" for i in range(150)]
        create(gom.persistence_manager, label, *({"code": "a", "name": it} for it in names))

        result = gom.constraints.ensure(uniqueness_constraint(label, "code", node_id_property="name"), 200)

        assert result.status == "VIOLATION" and result.sample is not None
        assert [(it["count"], len(it["nodes"])) for it in result.sample] == [(150, 150)]
        assert sorted(it["name"] for it in result.sample[0]["nodes"]) == names


SEEDED = 20_000
"""Nodes enough that Neo4j and FalkorDB take a measurable while to build an index over them."""

OUTLASTING = (SEEDED, SEEDED * 4, SEEDED * 16)
"""
The nodes seeded, more each time, until an index's build outlasts the one second Neo4j waits at least: 20,000 alone
was built within it now and then on a fast runner, where the test then saw no build left to log or raise (#631).
"""

BUILT = {DatabaseType.NEO4J: "ONLINE", DatabaseType.FALKORDB: "OPERATIONAL"}
"""What each engine that builds an index in the background calls one built."""


def builds_in_background(pm: PersistenceManager) -> None:
    if pm.type not in BUILT:
        pytest.skip("Only Neo4j and FalkorDB build an index in the background once the statement making it returns")


def on_neo4j(pm: PersistenceManager) -> None:
    if pm.type is not DatabaseType.NEO4J:
        pytest.skip("Neo4j's own")


def seed(pm: PersistenceManager, label: str, count: int = SEEDED) -> None:
    pm.execute(
        QuerySpecification[Any](
            f"UNWIND range(1, {count}) AS k CREATE (:{label} {{code: 'code-' + toString(k), "
            "email: 'Someone' + toString(k) + '@Example.com', text: 'some words ' + toString(k), "
            "embedding: [toFloat(k % 7), toFloat(k % 11), 1.0]})"
        )
    )


def states(pm: PersistenceManager, label: str) -> list[str]:
    """
    The state each index over the label's nodes is in, a constraint's own among them: SHOW INDEXES on Neo4j, and on
    FalkorDB the one status `db.indexes()` gives all of a label's.
    """
    if pm.type is DatabaseType.FALKORDB:
        statement = "CALL db.indexes() YIELD label, status WHERE label = $label RETURN status"
    else:
        statement = "SHOW INDEXES YIELD labelsOrTypes, state WHERE $label IN labelsOrTypes RETURN state"
    return sorted(pm.query(QuerySpecification[Any](statement).bind({"label": label})))


def schema_manager(factory: Any, mode: Literal["FAIL_FAST", "WARN"], timeout: float = 60.0) -> SchemaManager:
    options = SchemaOptions(mode=mode, index_build_timeout=timeout)
    return SchemaManager(factory.registry, GraphObjectManagerFactory(factory), options)


def catalog_of(pm: PersistenceManager, label: str, *specs: Any) -> SchemaCatalog:
    return SchemaCatalog.of(*specs).named(label).for_database(pm.database)


def recorded(pm: PersistenceManager, owner: str) -> str | None:
    """The items the owner's marker records; None where it has none."""
    backend = StatelessGraphObjectManager(pm).backend
    return pm.maybe_get_one(backend.schema_marker("items").spec({"scope": owner}))


TOO_LONG = "x" * 40_000
"""A text too large for a Neo4j range index: an index made over it after it is saved fails to build."""


class TestAnEnsureReturnsOnceTheIndexIsBuilt:
    """
    Neo4j's CREATE INDEX returns while the index is POPULATING, and Neo4j checks a write's index entries only against
    an index that is ONLINE: a write too large for it, made as it comes online, is refused once it is in the log, and
    Neo4j 2026.10 then panics. FalkorDB's returns while it builds the index, and a query answers from the half-built
    index. So `ensure` and `recreate` return only once the index is built. drivine4j's EnsureAwaitsIndexesTest.
    """

    @pytest.mark.parametrize(
        "spec",
        [
            lambda label: range_index(label, "code"),
            lambda label: range_index(label, "email", ignore_case=True),
            lambda label: full_text_index(label, "text"),
            lambda label: vector_index(label, "embedding", 3, "COSINE"),
        ],
        ids=["range", "range-ignoring-case", "full-text", "vector"],
    )
    def test_ensure(self, gom, pm, label, spec):
        builds_in_background(pm)
        seed(pm, label)

        assert (gom.indexes.ensure(spec(label))).status == "CREATED"

        assert states(pm, label) == [BUILT[pm.type]]
        gom.indexes.drop(spec(label))

    def test_recreate(self, gom, pm, label):
        builds_in_background(pm)
        seed(pm, label)
        spec = range_index(label, "code")
        gom.indexes.ensure(spec)

        assert (gom.indexes.recreate(spec)).status == "RECREATED"

        assert states(pm, label) == [BUILT[pm.type]]
        gom.indexes.drop(spec)

    def test_through_the_schema_manager(self, factory, pm, label):
        builds_in_background(pm)
        seed(pm, label)
        manager = schema_manager(factory, "FAIL_FAST")
        catalog = catalog_of(
            pm,
            label,
            range_index(label, "email", ignore_case=True),
            full_text_index(label, "text"),
            vector_index(label, "embedding", 3, "COSINE"),
        )

        results = (manager.ensure_catalog(catalog))[pm.database]

        assert [it.status for it in results] == ["CREATED"] * 3
        assert set(states(pm, label)) == {BUILT[pm.type]}
        manager.remove_catalog(catalog)

    def test_on_neo4j_a_constraints_own_index_is_online_as_neo4j_builds_it_within_the_statement(self, gom, pm, label):
        on_neo4j(pm)
        seed(pm, label)
        spec = uniqueness_constraint(label, "code")

        assert (gom.constraints.ensure(spec)).status == "CREATED"

        assert states(pm, label) == ["ONLINE"]
        gom.constraints.drop(spec)

    def test_on_neo4j_a_failed_build_raises_naming_the_index_and_neo4js_reason_on_every_ensure(self, gom, pm, label):
        on_neo4j(pm)
        # There before the index is, so the build fails and the index stays FAILED: this can't panic Neo4j.
        create(pm, label, {"code": TOO_LONG})
        spec = range_index(label, "code")
        try:
            with pytest.raises(IndexNotBuilt) as raised:
                gom.indexes.ensure(spec)
            assert raised.value.failed
            assert f"{label}_code_range" in str(raised.value) and "too large" in str(raised.value).lower()
            assert states(pm, label) == ["FAILED"]

            # Found again, it is not taken for an index that serves.
            with pytest.raises(IndexNotBuilt, match=f"{label}_code_range"):
                gom.indexes.ensure(spec)
        finally:
            gom.indexes.drop(spec)

    def test_on_neo4j_a_failed_build_is_logged_under_warn_and_the_run_goes_on(self, factory, pm, label, caplog):
        on_neo4j(pm)
        create(pm, label, {"code": TOO_LONG})
        failed = range_index(label, "code")
        after = range_index(label, "email")
        catalog = catalog_of(pm, label, failed, after)
        manager = schema_manager(factory, "WARN")
        try:
            with caplog.at_level(logging.WARNING):
                results = (manager.ensure_catalog(catalog))[pm.database]

            assert [it.status for it in results] == ["CREATED", "CREATED"], "reported as what was done"
            [warned] = [it.getMessage() for it in caplog.records if "failed to build" in it.getMessage()]
            assert "BUILD FAILED" in warned
            assert f"{label}_code_range" in warned and "too large" in warned.lower()
            assert states(pm, label) == ["FAILED", "ONLINE"], "the index after it was made"
            assert recorded(pm, label) is not None, "the owner is recorded"

            # Found again, the failed index is not taken for one that serves: it is logged again.
            caplog.clear()
            with caplog.at_level(logging.WARNING):
                again = (manager.ensure_catalog(catalog))[pm.database]
            assert [it.status for it in again] == ["ALREADY_MATCHING", "ALREADY_MATCHING"]
            assert len([it for it in caplog.records if "BUILD FAILED" in it.getMessage()]) == 1
        finally:
            manager.remove_catalog(catalog)

    def test_on_neo4j_a_failed_build_raises_under_fail_fast_once_the_owners_other_items_are_applied(
        self, factory, pm, label
    ):
        on_neo4j(pm)
        create(pm, label, {"code": TOO_LONG})
        catalog = catalog_of(pm, label, range_index(label, "code"), range_index(label, "email"))
        manager = schema_manager(factory, "FAIL_FAST")
        gom = StatelessGraphObjectManager(pm)
        try:
            with pytest.raises(
                DrivineError, match=f"BUILD FAILED: .*{label}_code_range.* failed to build: .*too large"
            ):
                manager.ensure_catalog(catalog)
            # As with a drift, the owner's other items are applied before it fails, and its marker is not written.
            assert states(pm, label) == ["FAILED", "ONLINE"], "the index after it was made"
            assert recorded(pm, label) is None, "the owner's marker is not written"
        finally:
            gom.indexes.drop(range_index(label, "code"))
            gom.indexes.drop(range_index(label, "email"))

    def test_a_build_not_ended_in_time_is_logged_under_warn_and_the_run_goes_on(self, factory, pm, label, caplog):
        builds_in_background(pm)
        catalog = catalog_of(pm, label, range_index(label, "code"))
        # Zero: Neo4j checks once, as it rounds a timeout under a second up to a whole one.
        manager = schema_manager(factory, "WARN", 0)
        warned: list[str] = []
        # A build that ended within the wait is logged as none: seeded more, the index is made again (OUTLASTING).
        for count in OUTLASTING:
            seed(pm, label, count)
            caplog.clear()
            try:
                with caplog.at_level(logging.WARNING):
                    results = (manager.ensure_catalog(catalog))[pm.database]
            finally:
                manager.remove_catalog(catalog)
            assert [it.status for it in results] == ["CREATED"]
            warned = [it.getMessage() for it in caplog.records if "still being built" in it.getMessage()]
            if warned:
                break

        [logged] = warned
        assert "STILL BUILDING" in logged
        assert "RANGE index" in logged and f"on {label}(code)" in logged and "at most 0 s" in logged

    def test_a_build_not_ended_in_time_raises_under_fail_fast(self, factory, pm, label):
        builds_in_background(pm)
        catalog = catalog_of(pm, label, range_index(label, "code"))
        manager = schema_manager(factory, "FAIL_FAST", 0)
        raised: DrivineError | None = None
        # A build that ended within the wait raises nothing: seeded more, the index is made again (OUTLASTING).
        for count in OUTLASTING:
            seed(pm, label, count)
            try:
                manager.ensure_catalog(catalog)
            except DrivineError as e:
                raised = e
            finally:
                StatelessGraphObjectManager(pm).indexes.drop(range_index(label, "code"))
            if raised is not None:
                break

        assert raised is not None, "the index was built within the wait, however many nodes were seeded"
        assert re.search(rf"STILL BUILDING: .*on {label}\(code\) is still being built", str(raised))
        assert "index_build_timeout" in str(raised)
        assert isinstance(raised.__cause__, IndexNotBuilt) and not raised.__cause__.failed

    def test_on_falkordb_a_constraints_range_index_is_waited_for_within_the_timeout_set(self, factory, pm, label):
        if pm.type is not DatabaseType.FALKORDB:
            pytest.skip("Only FalkorDB makes a range index before a constraint, and waits for it")
        seed(pm, label)
        catalog = catalog_of(pm, label, uniqueness_constraint(label, "code"))
        manager = schema_manager(factory, "FAIL_FAST", 0)
        gom = StatelessGraphObjectManager(pm)
        try:
            with pytest.raises(
                DrivineError, match=rf"STILL BUILDING: .*RANGE index on {label}\(code\) .*waited at most 0 s"
            ):
                manager.ensure_catalog(catalog)
        finally:
            gom.constraints.drop(uniqueness_constraint(label, "code"))
            gom.indexes.drop(range_index(label, "code"))


class TestSchemaManager:
    def test_enforces_what_fragments_declare(self, factory, pm, label):
        fragment = type(
            "Chunk",
            (NodeFragment,),
            {
                "__annotations__": {
                    "uuid": Annotated[str, NodeId(), Unique()],
                    "section_id": Annotated[str, RangeIndex()],
                    "text": Annotated[str, FullTextIndex()],
                    "embedding": Annotated[list[float] | None, VectorIndex()],
                },
                "embedding": None,
                "__module__": __name__,
            },
            labels=[label],
        )
        catalog = SchemaCatalog.from_fragments(fragment, dimensions=lambda _label, _prop: 3).named(label)
        assert {(it.kind, it.properties) for it in catalog.items} == {
            ("UNIQUE", ("uuid",)),
            ("RANGE", ("sectionId",)),
            ("FULLTEXT", ("text",)),
            ("VECTOR", ("embedding",)),
        }
        manager = SchemaManager(
            factory.registry, GraphObjectManagerFactory(factory), SchemaOptions([catalog.for_database(pm.database)])
        )
        first = manager.enforce()
        assert sorted(it.status for it in first[pm.database]) == ["CREATED"] * 4
        again = manager.enforce()
        assert [it.status for it in again[pm.database]] == ["ALREADY_MATCHING"] * 4
        gom = StatelessGraphObjectManager(pm)
        for it in catalog.items:
            if it.kind == "UNIQUE":
                gom.constraints.drop(it)
            else:
                gom.indexes.drop(it)

    def test_a_new_version_recreates_and_orphans_are_reported(self, factory, pm, label, caplog):
        first = SchemaCatalog.of(range_index(label, "a"), range_index(label, "b")).named(label).with_version("1")
        managers = GraphObjectManagerFactory(factory)

        def manager(catalog: SchemaCatalog) -> SchemaManager:
            return SchemaManager(factory.registry, managers, SchemaOptions([catalog.for_database(pm.database)]))

        assert [it.status for it in (manager(first).enforce())[pm.database]] == ["CREATED", "CREATED"]
        second = SchemaCatalog.of(range_index(label, "a")).named(label).with_version("2")
        with caplog.at_level(logging.WARNING):
            results = (manager(second).enforce())[pm.database]
        assert [it.status for it in results] == ["RECREATED"]
        # The SQL stores' plan is the shared module's, which words it as drivine4j does.
        orphans = "it no longer declares (orphans): [" if pm.type in SQL_STORES else "it no longer declares: "
        assert f"applied 1 item(s) {orphans}RANGE_INDEX:{label}:b:{label}_b_range" in caplog.text
        gom = StatelessGraphObjectManager(pm)
        for prop in ("a", "b"):
            gom.indexes.drop(range_index(label, prop))

    def test_a_violation_fails_fast_or_warns(self, factory, pm, label, caplog):
        create(pm, label, {"code": "dup"}, {"code": "dup"})
        catalog = SchemaCatalog.of(uniqueness_constraint(label, "code")).named(label).for_database(pm.database)
        managers = GraphObjectManagerFactory(factory)
        refused = "VIOLATION: UNIQUENESS_CONSTRAINT on" if pm.type in SQL_STORES else "VIOLATION for the UNIQUE"
        with pytest.raises(DrivineError, match=refused):
            SchemaManager(factory.registry, managers, SchemaOptions([catalog])).enforce()
        with caplog.at_level(logging.WARNING):
            SchemaManager(factory.registry, managers, SchemaOptions([catalog], mode="WARN")).enforce()
        # The shared module writes the sample as drivine4j logs it: `{properties={code=dup}, …}`.
        assert ("code=dup" if pm.type in SQL_STORES else '"dup"') in caplog.text
        # With no sample asked, the engine refuses the constraint, and its refusal is raised. FalkorDB fails to build
        # it instead: the failed constraint is dropped, and the data read to confirm a VIOLATION, as in drivine4j.
        violation = f"VIOLATION for the UNIQUE on {label}(code)"
        unsampled = SchemaOptions([catalog], violation_sample_size=0)
        with pytest.raises(Exception, match=re.escape(violation) if pm.type is DatabaseType.FALKORDB else None):
            SchemaManager(factory.registry, managers, unsampled).enforce()
        if pm.type is DatabaseType.FALKORDB:
            caplog.clear()
            with caplog.at_level(logging.WARNING):
                SchemaManager(
                    factory.registry, managers, SchemaOptions([catalog], mode="WARN", violation_sample_size=0)
                ).enforce()
            assert violation in caplog.text

    def test_a_constraint_one_owner_reads_from_a_fragment_and_another_declares_by_hand_is_one(self, factory, pm, label):
        fragment = type(
            "Member",
            (NodeFragment,),
            {
                "__annotations__": {"uuid": Annotated[str, NodeId()], "email": Annotated[str, Unique()]},
                "__module__": __name__,
            },
            labels=[label],
            # The constraint alone: the NodeId's default range index is no part of what this pins.
            node_id_index=False,
        )
        scanned = SchemaCatalog.from_fragments(fragment).named(f"{label}-lib").for_database(pm.database)
        by_hand = (
            SchemaCatalog.of(uniqueness_constraint(label, "email")).named(f"{label}-app").for_database(pm.database)
        )
        assert scanned.items == (uniqueness_constraint(label, "email", node_id_property="uuid"),)

        results = SchemaManager(
            factory.registry, GraphObjectManagerFactory(factory), SchemaOptions([scanned, by_hand])
        ).enforce()

        assert [it.status for it in results[pm.database]] == ["CREATED", "ALREADY_MATCHING"]
        StatelessGraphObjectManager(pm).constraints.drop(uniqueness_constraint(label, "email"))


def test_store_identity_is_stable(factory, pm):
    one = StatelessGraphObjectManager(pm).store_identity()
    two = StatelessGraphObjectManager(factory.get(pm.database)).store_identity()
    assert one.id == two.id and one.engine == pm.type


RACE_ROUNDS = {DatabaseType.ORACLE: 2, DatabaseType.POSTGRES: 3, DatabaseType.SQLITE: 3}
"""How many rounds of managers racing to make the store key's constraint a store runs: fewer on the SQL stores."""


def wipe_store_stamps(pm: PersistenceManager) -> None:
    if pm.type in (DatabaseType.ORACLE, DatabaseType.POSTGRES, DatabaseType.SQLITE):
        pm.execute(QuerySpecification("DELETE FROM drivine_node"))
    else:
        pm.execute(QuerySpecification("MATCH (s:DrivineStore) DETACH DELETE s"))


def neo4j_only(pm: PersistenceManager) -> None:
    if pm.type is not DatabaseType.NEO4J:
        pytest.skip("Only Neo4j's constraint brings its own index, so only there is a plain one in the way of it.")


def ranges(gom: StatelessGraphObjectManager, label: str) -> list[SchemaItem]:
    return [it for it in gom.indexes.list("RANGE") if it.label == label]


def uniques(gom: StatelessGraphObjectManager, label: str) -> list[SchemaItem]:
    return [it for it in gom.constraints.list() if it.label == label]


class TestAnIndexInTheWayOfAConstraint:
    def test_is_reported_by_name_and_left_then_replaced_when_asked(self, gom, pm, label):
        neo4j_only(pm)
        pm.execute(QuerySpecification(f"CREATE INDEX hand_{label} FOR (n:{label}) ON (n.e)"))
        spec = uniqueness_constraint(label, "e")

        blocked = gom.constraints.ensure(spec)

        assert blocked.status == "BLOCKED_BY_INDEX" and blocked.index is not None
        assert blocked.index.name == f"hand_{label}"
        assert [it.name for it in ranges(gom, label)] == [f"hand_{label}"], "nothing changed"
        assert uniques(gom, label) == []

        assert (gom.constraints.ensure(spec, replace_blocking_index=True)).status == "CREATED"
        assert ranges(gom, label) == [], "the constraint's own index takes its place"
        assert [it.properties for it in uniques(gom, label)] == [("e",)]
        gom.constraints.drop(spec)

    def test_is_kept_when_a_value_repeats_though_no_sample_is_asked_for(self, gom, pm, label):
        neo4j_only(pm)
        gom.indexes.ensure(range_index(label, "e"))
        create(pm, label, {"e": "x"}, {"e": "x"})

        result = gom.constraints.ensure(uniqueness_constraint(label, "e"), 0, replace_blocking_index=True)

        assert result.status == "VIOLATION"
        assert len(ranges(gom, label)) == 1
        gom.indexes.drop(range_index(label, "e"))

    def test_with_the_opt_in_the_constraint_is_made_and_a_range_index_kept_where_it_is_not_in_the_way(
        self, gom, pm, label
    ):
        gom.indexes.ensure(range_index(label, "e"))

        result = gom.constraints.ensure(uniqueness_constraint(label, "e"), replace_blocking_index=True)

        assert result.status == "CREATED"
        assert [it.properties for it in uniques(gom, label)] == [("e",)]
        if pm.type is DatabaseType.NEO4J:
            assert ranges(gom, label) == []
        else:
            assert ranges(gom, label) != [], "made beside the constraint, or needed by it: kept"
        gom.constraints.drop(uniqueness_constraint(label, "e"))
        gom.indexes.drop(range_index(label, "e"))

    def test_a_catalog_of_both_fails_fast_naming_the_index_warns_or_replaces_it_by_the_options(
        self, factory, pm, gom, label, caplog
    ):
        catalog = SchemaCatalog.of(range_index(label, "e"), uniqueness_constraint(label, "e")).named(label)
        managers = GraphObjectManagerFactory(factory)

        def manager(**options: Any) -> SchemaManager:
            return SchemaManager(
                factory.registry, managers, SchemaOptions([catalog.for_database(pm.database)], **options)
            )

        if pm.type is DatabaseType.NEO4J:
            with pytest.raises(DrivineError, match=f"the index {label}_e_range is in the way of it"):
                manager().enforce()
            with caplog.at_level(logging.WARNING):
                warned = (manager(mode="WARN").enforce())[pm.database]
            assert [it.status for it in warned] == ["ALREADY_MATCHING", "BLOCKED_BY_INDEX"]
            assert f"{label}_e_range is in the way" in caplog.text
            assert len(ranges(gom, label)) == 1, "WARN leaves it"
        replaced = (manager(replace_blocking_index=True).enforce())[pm.database]
        assert replaced[-1].status == "CREATED"
        assert [it.properties for it in uniques(gom, label)] == [("e",)]
        again = (manager(replace_blocking_index=True).enforce())[pm.database]
        assert [it.status for it in again][-1] == "ALREADY_MATCHING"
        gom.constraints.drop(uniqueness_constraint(label, "e"))
        gom.indexes.drop(range_index(label, "e"))

    def test_a_constraint_ensured_at_runtime_fails_fast_naming_the_index_warns_or_replaces_it_by_the_options(
        self, factory, pm, gom, label, caplog
    ):
        neo4j_only(pm)
        pm.execute(QuerySpecification(f"CREATE INDEX hand_{label} FOR (n:{label}) ON (n.e)"))
        spec = uniqueness_constraint(label, "e")
        # On this database alone: ensure targets every graph database the registry holds.
        given = SchemaCatalog.of(spec).named(label).for_database(pm.database)
        managers = GraphObjectManagerFactory(factory)

        def manager(**options: Any) -> SchemaManager:
            return SchemaManager(factory.registry, managers, SchemaOptions([], **options))

        with pytest.raises(DrivineError, match=f"the index hand_{label} is in the way of it"):
            manager().ensure_catalog(given)
        with caplog.at_level(logging.WARNING):
            warned = (manager(mode="WARN").ensure_catalog(given))[pm.database]
        assert [it.status for it in warned] == ["BLOCKED_BY_INDEX"]
        assert f"hand_{label} is in the way" in caplog.text
        assert [it.name for it in ranges(gom, label)] == [f"hand_{label}"], "WARN leaves it"
        replaced = (manager(replace_blocking_index=True).ensure_catalog(given))[pm.database]
        assert [it.status for it in replaced] == ["CREATED"]
        assert ranges(gom, label) == [], "the constraint's own index takes its place"
        assert [it.properties for it in uniques(gom, label)] == [("e",)]
        gom.constraints.drop(spec)

    def test_the_markers_key_reclaims_a_plain_index_made_on_it_by_hand(self, factory, pm, gom, label):
        neo4j_only(pm)
        marker = uniqueness_constraint("_DrivineSchema", "scope")
        gom.constraints.drop(marker)
        pm.execute(QuerySpecification("CREATE INDEX hand_marker_scope FOR (n:_DrivineSchema) ON (n.scope)"))
        catalog = SchemaCatalog.of(range_index(label, "a")).named(label).with_version("1").for_database(pm.database)

        SchemaManager(factory.registry, GraphObjectManagerFactory(factory), SchemaOptions([catalog])).enforce()

        assert [it.properties for it in uniques(gom, "_DrivineSchema")] == [("scope",)]
        assert ranges(gom, "_DrivineSchema") == []
        gom.indexes.drop(range_index(label, "a"))

    def test_the_store_keys_constraint_reclaims_a_plain_index_made_on_it_by_hand(self, factory, pm, gom):
        neo4j_only(pm)
        gom.constraints.drop(uniqueness_constraint("DrivineStore", "key"))
        pm.execute(QuerySpecification("CREATE INDEX hand_store_key FOR (n:DrivineStore) ON (n.key)"))

        StatelessGraphObjectManager(factory.get(pm.database)).store_identity()

        assert [it.properties for it in uniques(gom, "DrivineStore")] == [("key",)]
        assert ranges(gom, "DrivineStore") == []
