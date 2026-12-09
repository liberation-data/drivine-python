import asyncio
import logging
import re
import uuid
from typing import Annotated, Any, Literal

import pytest

from drivine import (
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
from drivine.manager.graph_object_manager_factory import GraphObjectManagerFactory
from drivine.schema.ensure_result import EnsureResult
from drivine.schema.index_manager import IndexNotBuilt
from drivine.schema.planned_managers import SQL_STORES
from drivine.schema.schema_item import SchemaItem
from tests.integration.stores import create


@pytest.fixture
def gom(pm: PersistenceManager) -> StatelessGraphObjectManager:
    return StatelessGraphObjectManager(pm)


@pytest.fixture
def label() -> str:
    """A label of the test's own, so schema items, which outlive a test's data, don't meet another test's."""
    return f"T{uuid.uuid4().hex[:10]}"


class TestIndexes:
    async def test_range_index_is_made_once_and_dropped(self, gom, label):
        spec = range_index(label, ["a", "b"])
        assert (await gom.indexes.ensure(spec)).status == "CREATED"
        assert (await gom.indexes.ensure(spec)).status == "ALREADY_MATCHING"
        held = [it for it in await gom.indexes.list("RANGE") if it.label == label]
        assert {p for it in held for p in it.properties} == {"a", "b"}
        await gom.indexes.drop(spec)
        assert [it for it in await gom.indexes.list("RANGE") if it.label == label] == []

    async def test_vector_index_drift_and_recreate(self, gom, label):
        spec = vector_index(label, "embedding", 3, "COSINE")
        assert (await gom.indexes.ensure(spec)).status == "CREATED"
        assert (await gom.indexes.ensure(spec)).status == "ALREADY_MATCHING"
        wider = vector_index(label, "embedding", 4, "COSINE")
        drift = await gom.indexes.ensure(wider)
        assert drift.status == "DRIFT" and drift.found is not None and drift.found.dimensions == 3
        assert (await gom.indexes.recreate(wider)).status == "RECREATED"
        assert (await gom.indexes.ensure(wider)).status == "ALREADY_MATCHING"
        await gom.indexes.drop(wider)

    async def test_a_pinned_quantization_reads_back_matches_and_drifts_when_pinned_the_other_way(self, gom, pm, label):
        if pm.type is not DatabaseType.NEO4J:
            pytest.skip("Quantization is a Neo4j option.")
        unquantized = vector_index(
            label, "embedding", 4, "COSINE", engine_options=(EngineVectorOptions("Neo4j", quantization_enabled=False),)
        )
        assert (await gom.indexes.ensure(unquantized)).status == "CREATED"
        [listed] = [it for it in await gom.indexes.list("VECTOR") if it.label == label]
        assert listed.quantization_enabled is False
        assert (await gom.indexes.ensure(unquantized)).status == "ALREADY_MATCHING"
        quantized = vector_index(
            label, "embedding", 4, "COSINE", engine_options=(EngineVectorOptions("Neo4j", quantization_enabled=True),)
        )
        drift = await gom.indexes.ensure(quantized)
        assert drift.status == "DRIFT" and drift.found is not None and drift.found.quantization_enabled is False
        assert (await gom.indexes.recreate(quantized)).status == "RECREATED"
        [listed] = [it for it in await gom.indexes.list("VECTOR") if it.label == label]
        assert listed.quantization_enabled is True
        await gom.indexes.drop(quantized)

    async def test_full_text_index(self, gom, label):
        spec = full_text_index(label, ["title", "body"])
        assert (await gom.indexes.ensure(spec)).status == "CREATED"
        assert (await gom.indexes.ensure(spec)).status == "ALREADY_MATCHING"
        await gom.indexes.drop(spec)
        assert (await gom.indexes.ensure(spec)).status == "CREATED"
        await gom.indexes.drop(spec)


class TestConstraints:
    async def test_made_once_and_dropped(self, gom, label):
        spec = uniqueness_constraint(label, "code")
        assert (await gom.constraints.ensure(spec)).status == "CREATED"
        assert (await gom.constraints.ensure(spec)).status == "ALREADY_MATCHING"
        await create(gom.persistence_manager, label, {"code": "x"})
        with pytest.raises(DrivineError):
            await create(gom.persistence_manager, label, {"code": "x"})
        await gom.constraints.drop(spec)
        assert not [it for it in await gom.constraints.list() if it.label == label]

    async def test_reports_data_that_breaks_it(self, gom, label):
        await create(gom.persistence_manager, label, {"code": "dup"}, {"code": "dup"}, {"code": "u"})
        result = await gom.constraints.ensure(uniqueness_constraint(label, "code"))
        assert result.status == "VIOLATION" and result.sample is not None
        [held] = result.sample
        assert held["properties"] == {"code": "dup"} and held["count"] == 2 and len(held["nodes"]) == 2
        assert not [it for it in await gom.constraints.list() if it.label == label]

    async def test_with_no_sample_asked_the_engine_refuses_data_that_breaks_it(self, gom, pm, label):
        if pm.type is DatabaseType.FALKORDB:
            pytest.skip("FalkorDB doesn't refuse the constraint: it fails to build it, which is a VIOLATION")
        await create(gom.persistence_manager, label, {"code": "dup"}, {"code": "dup"})
        if pm.type in SQL_STORES:
            # The shared module's plan reads the data to confirm a VIOLATION, reporting no key, as drivine4j does.
            result = await gom.constraints.ensure(uniqueness_constraint(label, "code"), 0)
            assert result.status == "VIOLATION" and result.sample == ()
            return
        with pytest.raises(Exception, match=None):  # each engine words its refusal its own way
            await gom.constraints.ensure(uniqueness_constraint(label, "code"), 0)

    async def test_on_falkordb_a_failed_build_is_dropped_and_a_violation_then_made_once_the_data_is_clean(
        self, gom, pm, label
    ):
        if pm.type is not DatabaseType.FALKORDB:
            pytest.skip("only FalkorDB builds a constraint in the background")
        spec = uniqueness_constraint(label, "code")
        await create(gom.persistence_manager, label, {"code": "dup"}, {"code": "dup"})

        # With no sample asked, the data is read once the build has failed, to confirm the violation, as drivine4j does.
        assert await gom.constraints.ensure(spec, 0) == EnsureResult("VIOLATION", spec, sample=())
        listed = QuerySpecification[Any](f"CALL db.constraints() YIELD label WHERE label = '{label}' RETURN label")
        assert await pm.query(listed) == [], "the failed constraint was dropped"

        await pm.execute(QuerySpecification[Any](f"MATCH (n:{label}) DELETE n"))
        assert (await gom.constraints.ensure(spec)).status == "CREATED"
        await gom.constraints.drop(spec)

    async def test_a_violations_sample_names_the_conflicting_nodes(self, gom, label):
        await create(gom.persistence_manager, label, {"code": "dup", "name": "a"}, {"code": "dup", "name": "b"})
        await create(gom.persistence_manager, label, {"code": "u", "name": "c"})

        result = await gom.constraints.ensure(uniqueness_constraint(label, "code", node_id_property="name"))

        assert result.status == "VIOLATION" and result.sample is not None
        [held] = result.sample
        assert held["properties"] == {"code": "dup"} and held["count"] == 2
        assert len({it["elementId"] for it in held["nodes"]}) == 2, "two distinct ids"
        assert sorted(it["name"] for it in held["nodes"]) == ["a", "b"]

    async def test_a_violations_sample_names_as_many_keys_and_as_many_of_each_ones_nodes_as_its_size(self, gom, label):
        codes = ["a", "a", "a", "b", "b", "b", "c", "c", "c"]
        await create(gom.persistence_manager, label, *({"code": it, "name": f"k{i}"} for i, it in enumerate(codes)))

        result = await gom.constraints.ensure(uniqueness_constraint(label, "code", node_id_property="name"), 2)

        assert result.status == "VIOLATION" and result.sample is not None
        assert len(result.sample) == 2
        for held in result.sample:
            assert held["count"] == 3 and len(held["nodes"]) == 2
            holders = {f"k{i}" for i, it in enumerate(codes) if it == held["properties"]["code"]}
            assert {it["name"] for it in held["nodes"]} <= holders

    async def test_a_violations_sample_names_many_nodes_of_a_key_when_its_size_asks_for_them(self, gom, label):
        # 150 nodes of one key, each named by an id of 13 characters, pass the 4000 bytes Oracle aggregates text into.
        names = [f"node-key-{i:04d}" for i in range(150)]
        await create(gom.persistence_manager, label, *({"code": "a", "name": it} for it in names))

        result = await gom.constraints.ensure(uniqueness_constraint(label, "code", node_id_property="name"), 200)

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


async def seed(pm: PersistenceManager, label: str, count: int = SEEDED) -> None:
    await pm.execute(
        QuerySpecification[Any](
            f"UNWIND range(1, {count}) AS k CREATE (:{label} {{code: 'code-' + toString(k), "
            "email: 'Someone' + toString(k) + '@Example.com', text: 'some words ' + toString(k), "
            "embedding: [toFloat(k % 7), toFloat(k % 11), 1.0]})"
        )
    )


async def states(pm: PersistenceManager, label: str) -> list[str]:
    """
    The state each index over the label's nodes is in, a constraint's own among them: SHOW INDEXES on Neo4j, and on
    FalkorDB the one status `db.indexes()` gives all of a label's.
    """
    if pm.type is DatabaseType.FALKORDB:
        statement = "CALL db.indexes() YIELD label, status WHERE label = $label RETURN status"
    else:
        statement = "SHOW INDEXES YIELD labelsOrTypes, state WHERE $label IN labelsOrTypes RETURN state"
    return sorted(await pm.query(QuerySpecification[Any](statement).bind({"label": label})))


def schema_manager(factory: Any, mode: Literal["FAIL_FAST", "WARN"], timeout: float = 60.0) -> SchemaManager:
    options = SchemaOptions(mode=mode, index_build_timeout=timeout)
    return SchemaManager(factory.registry, GraphObjectManagerFactory(factory), options)


def catalog_of(pm: PersistenceManager, label: str, *specs: Any) -> SchemaCatalog:
    return SchemaCatalog.of(*specs).named(label).for_database(pm.database)


async def recorded(pm: PersistenceManager, owner: str) -> str | None:
    """The items the owner's marker records; None where it has none."""
    backend = StatelessGraphObjectManager(pm).backend
    return await pm.maybe_get_one(backend.schema_marker("items").spec({"scope": owner}))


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
    async def test_ensure(self, gom, pm, label, spec):
        builds_in_background(pm)
        await seed(pm, label)

        assert (await gom.indexes.ensure(spec(label))).status == "CREATED"

        assert await states(pm, label) == [BUILT[pm.type]]
        await gom.indexes.drop(spec(label))

    async def test_recreate(self, gom, pm, label):
        builds_in_background(pm)
        await seed(pm, label)
        spec = range_index(label, "code")
        await gom.indexes.ensure(spec)

        assert (await gom.indexes.recreate(spec)).status == "RECREATED"

        assert await states(pm, label) == [BUILT[pm.type]]
        await gom.indexes.drop(spec)

    async def test_through_the_schema_manager(self, factory, pm, label):
        builds_in_background(pm)
        await seed(pm, label)
        manager = schema_manager(factory, "FAIL_FAST")
        catalog = catalog_of(
            pm,
            label,
            range_index(label, "email", ignore_case=True),
            full_text_index(label, "text"),
            vector_index(label, "embedding", 3, "COSINE"),
        )

        results = (await manager.ensure_catalog(catalog))[pm.database]

        assert [it.status for it in results] == ["CREATED"] * 3
        assert set(await states(pm, label)) == {BUILT[pm.type]}
        await manager.remove_catalog(catalog)

    async def test_on_neo4j_a_constraints_own_index_is_online_as_neo4j_builds_it_within_the_statement(
        self, gom, pm, label
    ):
        on_neo4j(pm)
        await seed(pm, label)
        spec = uniqueness_constraint(label, "code")

        assert (await gom.constraints.ensure(spec)).status == "CREATED"

        assert await states(pm, label) == ["ONLINE"]
        await gom.constraints.drop(spec)

    async def test_on_neo4j_a_failed_build_raises_naming_the_index_and_neo4js_reason_on_every_ensure(
        self, gom, pm, label
    ):
        on_neo4j(pm)
        # There before the index is, so the build fails and the index stays FAILED: this can't panic Neo4j.
        await create(pm, label, {"code": TOO_LONG})
        spec = range_index(label, "code")
        try:
            with pytest.raises(IndexNotBuilt) as raised:
                await gom.indexes.ensure(spec)
            assert raised.value.failed
            assert f"{label}_code_range" in str(raised.value) and "too large" in str(raised.value).lower()
            assert await states(pm, label) == ["FAILED"]

            # Found again, it is not taken for an index that serves.
            with pytest.raises(IndexNotBuilt, match=f"{label}_code_range"):
                await gom.indexes.ensure(spec)
        finally:
            await gom.indexes.drop(spec)

    async def test_on_neo4j_a_failed_build_is_logged_under_warn_and_the_run_goes_on(self, factory, pm, label, caplog):
        on_neo4j(pm)
        await create(pm, label, {"code": TOO_LONG})
        failed = range_index(label, "code")
        after = range_index(label, "email")
        catalog = catalog_of(pm, label, failed, after)
        manager = schema_manager(factory, "WARN")
        try:
            with caplog.at_level(logging.WARNING):
                results = (await manager.ensure_catalog(catalog))[pm.database]

            assert [it.status for it in results] == ["CREATED", "CREATED"], "reported as what was done"
            [warned] = [it.getMessage() for it in caplog.records if "failed to build" in it.getMessage()]
            assert "BUILD FAILED" in warned
            assert f"{label}_code_range" in warned and "too large" in warned.lower()
            assert await states(pm, label) == ["FAILED", "ONLINE"], "the index after it was made"
            assert await recorded(pm, label) is not None, "the owner is recorded"

            # Found again, the failed index is not taken for one that serves: it is logged again.
            caplog.clear()
            with caplog.at_level(logging.WARNING):
                again = (await manager.ensure_catalog(catalog))[pm.database]
            assert [it.status for it in again] == ["ALREADY_MATCHING", "ALREADY_MATCHING"]
            assert len([it for it in caplog.records if "BUILD FAILED" in it.getMessage()]) == 1
        finally:
            await manager.remove_catalog(catalog)

    async def test_on_neo4j_a_failed_build_raises_under_fail_fast_once_the_owners_other_items_are_applied(
        self, factory, pm, label
    ):
        on_neo4j(pm)
        await create(pm, label, {"code": TOO_LONG})
        catalog = catalog_of(pm, label, range_index(label, "code"), range_index(label, "email"))
        manager = schema_manager(factory, "FAIL_FAST")
        gom = StatelessGraphObjectManager(pm)
        try:
            with pytest.raises(
                DrivineError, match=f"BUILD FAILED: .*{label}_code_range.* failed to build: .*too large"
            ):
                await manager.ensure_catalog(catalog)
            # As with a drift, the owner's other items are applied before it fails, and its marker is not written.
            assert await states(pm, label) == ["FAILED", "ONLINE"], "the index after it was made"
            assert await recorded(pm, label) is None, "the owner's marker is not written"
        finally:
            await gom.indexes.drop(range_index(label, "code"))
            await gom.indexes.drop(range_index(label, "email"))

    async def test_a_build_not_ended_in_time_is_logged_under_warn_and_the_run_goes_on(self, factory, pm, label, caplog):
        builds_in_background(pm)
        catalog = catalog_of(pm, label, range_index(label, "code"))
        # Zero: Neo4j checks once, as it rounds a timeout under a second up to a whole one.
        manager = schema_manager(factory, "WARN", 0)
        warned: list[str] = []
        # A build that ended within the wait is logged as none: seeded more, the index is made again (OUTLASTING).
        for count in OUTLASTING:
            await seed(pm, label, count)
            caplog.clear()
            try:
                with caplog.at_level(logging.WARNING):
                    results = (await manager.ensure_catalog(catalog))[pm.database]
            finally:
                await manager.remove_catalog(catalog)
            assert [it.status for it in results] == ["CREATED"]
            warned = [it.getMessage() for it in caplog.records if "still being built" in it.getMessage()]
            if warned:
                break

        [logged] = warned
        assert "STILL BUILDING" in logged
        assert "RANGE index" in logged and f"on {label}(code)" in logged and "at most 0 s" in logged

    async def test_a_build_not_ended_in_time_raises_under_fail_fast(self, factory, pm, label):
        builds_in_background(pm)
        catalog = catalog_of(pm, label, range_index(label, "code"))
        manager = schema_manager(factory, "FAIL_FAST", 0)
        raised: DrivineError | None = None
        # A build that ended within the wait raises nothing: seeded more, the index is made again (OUTLASTING).
        for count in OUTLASTING:
            await seed(pm, label, count)
            try:
                await manager.ensure_catalog(catalog)
            except DrivineError as e:
                raised = e
            finally:
                await StatelessGraphObjectManager(pm).indexes.drop(range_index(label, "code"))
            if raised is not None:
                break

        assert raised is not None, "the index was built within the wait, however many nodes were seeded"
        assert re.search(rf"STILL BUILDING: .*on {label}\(code\) is still being built", str(raised))
        assert "index_build_timeout" in str(raised)
        assert isinstance(raised.__cause__, IndexNotBuilt) and not raised.__cause__.failed

    async def test_on_falkordb_a_constraints_range_index_is_waited_for_within_the_timeout_set(self, factory, pm, label):
        if pm.type is not DatabaseType.FALKORDB:
            pytest.skip("Only FalkorDB makes a range index before a constraint, and waits for it")
        await seed(pm, label)
        catalog = catalog_of(pm, label, uniqueness_constraint(label, "code"))
        manager = schema_manager(factory, "FAIL_FAST", 0)
        gom = StatelessGraphObjectManager(pm)
        try:
            with pytest.raises(
                DrivineError, match=rf"STILL BUILDING: .*RANGE index on {label}\(code\) .*waited at most 0 s"
            ):
                await manager.ensure_catalog(catalog)
        finally:
            await gom.constraints.drop(uniqueness_constraint(label, "code"))
            await gom.indexes.drop(range_index(label, "code"))


class TestSchemaManager:
    async def test_enforces_what_fragments_declare(self, factory, pm, label):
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
        first = await manager.enforce()
        assert sorted(it.status for it in first[pm.database]) == ["CREATED"] * 4
        again = await manager.enforce()
        assert [it.status for it in again[pm.database]] == ["ALREADY_MATCHING"] * 4
        gom = StatelessGraphObjectManager(pm)
        for it in catalog.items:
            if it.kind == "UNIQUE":
                await gom.constraints.drop(it)
            else:
                await gom.indexes.drop(it)

    async def test_a_new_version_recreates_and_orphans_are_reported(self, factory, pm, label, caplog):
        first = SchemaCatalog.of(range_index(label, "a"), range_index(label, "b")).named(label).with_version("1")
        managers = GraphObjectManagerFactory(factory)

        def manager(catalog: SchemaCatalog) -> SchemaManager:
            return SchemaManager(factory.registry, managers, SchemaOptions([catalog.for_database(pm.database)]))

        assert [it.status for it in (await manager(first).enforce())[pm.database]] == ["CREATED", "CREATED"]
        second = SchemaCatalog.of(range_index(label, "a")).named(label).with_version("2")
        with caplog.at_level(logging.WARNING):
            results = (await manager(second).enforce())[pm.database]
        assert [it.status for it in results] == ["RECREATED"]
        # The SQL stores' plan is the shared module's, which words it as drivine4j does.
        orphans = "it no longer declares (orphans): [" if pm.type in SQL_STORES else "it no longer declares: "
        assert f"applied 1 item(s) {orphans}RANGE_INDEX:{label}:b:{label}_b_range" in caplog.text
        gom = StatelessGraphObjectManager(pm)
        for prop in ("a", "b"):
            await gom.indexes.drop(range_index(label, prop))

    async def test_a_violation_fails_fast_or_warns(self, factory, pm, label, caplog):
        await create(pm, label, {"code": "dup"}, {"code": "dup"})
        catalog = SchemaCatalog.of(uniqueness_constraint(label, "code")).named(label).for_database(pm.database)
        managers = GraphObjectManagerFactory(factory)
        refused = "VIOLATION: UNIQUENESS_CONSTRAINT on" if pm.type in SQL_STORES else "VIOLATION for the UNIQUE"
        with pytest.raises(DrivineError, match=refused):
            await SchemaManager(factory.registry, managers, SchemaOptions([catalog])).enforce()
        with caplog.at_level(logging.WARNING):
            await SchemaManager(factory.registry, managers, SchemaOptions([catalog], mode="WARN")).enforce()
        # The shared module writes the sample as drivine4j logs it: `{properties={code=dup}, …}`.
        assert ("code=dup" if pm.type in SQL_STORES else '"dup"') in caplog.text
        # With no sample asked, the engine refuses the constraint, and its refusal is raised. FalkorDB fails to build
        # it instead: the failed constraint is dropped, and the data read to confirm a VIOLATION, as in drivine4j.
        violation = f"VIOLATION for the UNIQUE on {label}(code)"
        unsampled = SchemaOptions([catalog], violation_sample_size=0)
        with pytest.raises(Exception, match=re.escape(violation) if pm.type is DatabaseType.FALKORDB else None):
            await SchemaManager(factory.registry, managers, unsampled).enforce()
        if pm.type is DatabaseType.FALKORDB:
            caplog.clear()
            with caplog.at_level(logging.WARNING):
                await SchemaManager(
                    factory.registry, managers, SchemaOptions([catalog], mode="WARN", violation_sample_size=0)
                ).enforce()
            assert violation in caplog.text

    async def test_a_constraint_one_owner_reads_from_a_fragment_and_another_declares_by_hand_is_one(
        self, factory, pm, label
    ):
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

        results = await SchemaManager(
            factory.registry, GraphObjectManagerFactory(factory), SchemaOptions([scanned, by_hand])
        ).enforce()

        assert [it.status for it in results[pm.database]] == ["CREATED", "ALREADY_MATCHING"]
        await StatelessGraphObjectManager(pm).constraints.drop(uniqueness_constraint(label, "email"))


async def test_store_identity_is_stable(factory, pm):
    one = await StatelessGraphObjectManager(pm).store_identity()
    two = await StatelessGraphObjectManager(factory.get(pm.database)).store_identity()
    assert one.id == two.id and one.engine == pm.type


RACE_ROUNDS = {DatabaseType.ORACLE: 2, DatabaseType.POSTGRES: 3, DatabaseType.SQLITE: 3}
"""How many rounds of managers racing to make the store key's constraint a store runs: fewer on the SQL stores."""


async def wipe_store_stamps(pm: PersistenceManager) -> None:
    if pm.type in (DatabaseType.ORACLE, DatabaseType.POSTGRES, DatabaseType.SQLITE):
        await pm.execute(QuerySpecification("DELETE FROM drivine_node"))
    else:
        await pm.execute(QuerySpecification("MATCH (s:DrivineStore) DETACH DELETE s"))


@pytest.mark.async_only
async def test_store_identity_is_agreed_under_the_key_constraint_by_managers_racing_to_make_it(pm, caplog):
    # #298, as drivine4j#473: on a store that has never had the key's constraint, the managers race to make it. On
    # Neo4j they can deadlock doing so; elsewhere a loser's statement is refused for what the winner made meanwhile.
    # Going on without the constraint, a loser's stamp was refused by the winner's and raised out of resolve(), or
    # written before it was in force, leaving two stamps. Each manager must instead find the winner's constraint.
    stamps = StatelessGraphObjectManager(pm).backend.store_stamps().spec()
    with caplog.at_level(logging.WARNING, "drivine.store"):
        for _ in range(RACE_ROUNDS.get(pm.type, 5)):
            await StatelessGraphObjectManager(pm).constraints.drop(uniqueness_constraint("DrivineStore", "key"))
            await wipe_store_stamps(pm)
            managers = [StatelessGraphObjectManager(pm) for _ in range(16)]
            identities = await asyncio.gather(*(it.store_identity() for it in managers))
            assert len({it.id for it in identities}) == 1
            assert len(await pm.query(stamps)) == 1
    assert [it.getMessage() for it in caplog.records if "best-effort" in it.getMessage()] == []


def neo4j_only(pm: PersistenceManager) -> None:
    if pm.type is not DatabaseType.NEO4J:
        pytest.skip("Only Neo4j's constraint brings its own index, so only there is a plain one in the way of it.")


async def ranges(gom: StatelessGraphObjectManager, label: str) -> list[SchemaItem]:
    return [it for it in await gom.indexes.list("RANGE") if it.label == label]


async def uniques(gom: StatelessGraphObjectManager, label: str) -> list[SchemaItem]:
    return [it for it in await gom.constraints.list() if it.label == label]


class TestAnIndexInTheWayOfAConstraint:
    async def test_is_reported_by_name_and_left_then_replaced_when_asked(self, gom, pm, label):
        neo4j_only(pm)
        await pm.execute(QuerySpecification(f"CREATE INDEX hand_{label} FOR (n:{label}) ON (n.e)"))
        spec = uniqueness_constraint(label, "e")

        blocked = await gom.constraints.ensure(spec)

        assert blocked.status == "BLOCKED_BY_INDEX" and blocked.index is not None
        assert blocked.index.name == f"hand_{label}"
        assert [it.name for it in await ranges(gom, label)] == [f"hand_{label}"], "nothing changed"
        assert await uniques(gom, label) == []

        assert (await gom.constraints.ensure(spec, replace_blocking_index=True)).status == "CREATED"
        assert await ranges(gom, label) == [], "the constraint's own index takes its place"
        assert [it.properties for it in await uniques(gom, label)] == [("e",)]
        await gom.constraints.drop(spec)

    async def test_is_kept_when_a_value_repeats_though_no_sample_is_asked_for(self, gom, pm, label):
        neo4j_only(pm)
        await gom.indexes.ensure(range_index(label, "e"))
        await create(pm, label, {"e": "x"}, {"e": "x"})

        result = await gom.constraints.ensure(uniqueness_constraint(label, "e"), 0, replace_blocking_index=True)

        assert result.status == "VIOLATION"
        assert len(await ranges(gom, label)) == 1
        await gom.indexes.drop(range_index(label, "e"))

    async def test_with_the_opt_in_the_constraint_is_made_and_a_range_index_kept_where_it_is_not_in_the_way(
        self, gom, pm, label
    ):
        await gom.indexes.ensure(range_index(label, "e"))

        result = await gom.constraints.ensure(uniqueness_constraint(label, "e"), replace_blocking_index=True)

        assert result.status == "CREATED"
        assert [it.properties for it in await uniques(gom, label)] == [("e",)]
        if pm.type is DatabaseType.NEO4J:
            assert await ranges(gom, label) == []
        else:
            assert await ranges(gom, label) != [], "made beside the constraint, or needed by it: kept"
        await gom.constraints.drop(uniqueness_constraint(label, "e"))
        await gom.indexes.drop(range_index(label, "e"))

    async def test_a_catalog_of_both_fails_fast_naming_the_index_warns_or_replaces_it_by_the_options(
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
                await manager().enforce()
            with caplog.at_level(logging.WARNING):
                warned = (await manager(mode="WARN").enforce())[pm.database]
            assert [it.status for it in warned] == ["ALREADY_MATCHING", "BLOCKED_BY_INDEX"]
            assert f"{label}_e_range is in the way" in caplog.text
            assert len(await ranges(gom, label)) == 1, "WARN leaves it"
        replaced = (await manager(replace_blocking_index=True).enforce())[pm.database]
        assert replaced[-1].status == "CREATED"
        assert [it.properties for it in await uniques(gom, label)] == [("e",)]
        again = (await manager(replace_blocking_index=True).enforce())[pm.database]
        assert [it.status for it in again][-1] == "ALREADY_MATCHING"
        await gom.constraints.drop(uniqueness_constraint(label, "e"))
        await gom.indexes.drop(range_index(label, "e"))

    async def test_a_constraint_ensured_at_runtime_fails_fast_naming_the_index_warns_or_replaces_it_by_the_options(
        self, factory, pm, gom, label, caplog
    ):
        neo4j_only(pm)
        await pm.execute(QuerySpecification(f"CREATE INDEX hand_{label} FOR (n:{label}) ON (n.e)"))
        spec = uniqueness_constraint(label, "e")
        # On this database alone: ensure targets every graph database the registry holds.
        given = SchemaCatalog.of(spec).named(label).for_database(pm.database)
        managers = GraphObjectManagerFactory(factory)

        def manager(**options: Any) -> SchemaManager:
            return SchemaManager(factory.registry, managers, SchemaOptions([], **options))

        with pytest.raises(DrivineError, match=f"the index hand_{label} is in the way of it"):
            await manager().ensure_catalog(given)
        with caplog.at_level(logging.WARNING):
            warned = (await manager(mode="WARN").ensure_catalog(given))[pm.database]
        assert [it.status for it in warned] == ["BLOCKED_BY_INDEX"]
        assert f"hand_{label} is in the way" in caplog.text
        assert [it.name for it in await ranges(gom, label)] == [f"hand_{label}"], "WARN leaves it"
        replaced = (await manager(replace_blocking_index=True).ensure_catalog(given))[pm.database]
        assert [it.status for it in replaced] == ["CREATED"]
        assert await ranges(gom, label) == [], "the constraint's own index takes its place"
        assert [it.properties for it in await uniques(gom, label)] == [("e",)]
        await gom.constraints.drop(spec)

    async def test_the_markers_key_reclaims_a_plain_index_made_on_it_by_hand(self, factory, pm, gom, label):
        neo4j_only(pm)
        marker = uniqueness_constraint("_DrivineSchema", "scope")
        await gom.constraints.drop(marker)
        await pm.execute(QuerySpecification("CREATE INDEX hand_marker_scope FOR (n:_DrivineSchema) ON (n.scope)"))
        catalog = SchemaCatalog.of(range_index(label, "a")).named(label).with_version("1").for_database(pm.database)

        await SchemaManager(factory.registry, GraphObjectManagerFactory(factory), SchemaOptions([catalog])).enforce()

        assert [it.properties for it in await uniques(gom, "_DrivineSchema")] == [("scope",)]
        assert await ranges(gom, "_DrivineSchema") == []
        await gom.indexes.drop(range_index(label, "a"))

    async def test_the_store_keys_constraint_reclaims_a_plain_index_made_on_it_by_hand(self, factory, pm, gom):
        neo4j_only(pm)
        await gom.constraints.drop(uniqueness_constraint("DrivineStore", "key"))
        await pm.execute(QuerySpecification("CREATE INDEX hand_store_key FOR (n:DrivineStore) ON (n.key)"))

        await StatelessGraphObjectManager(factory.get(pm.database)).store_identity()

        assert [it.properties for it in await uniques(gom, "DrivineStore")] == [("key",)]
        assert await ranges(gom, "DrivineStore") == []
