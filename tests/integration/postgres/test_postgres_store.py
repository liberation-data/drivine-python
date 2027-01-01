"""
drivine4j's store on Postgres, as Drivine makes and keeps it: made at the provider's first connection, cascades, its
catalog of indexes, and search, with an index and without. TypeScript's PostgresStore.spec, ported.
"""

import dataclasses
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from enum import Enum
from typing import Annotated, Any

import pytest

from drivine import (
    CascadeType,
    ConnectionProperties,
    DatabaseRegistry,
    DrivineError,
    FullTextIndex,
    GraphView,
    NodeFragment,
    NodeId,
    PatchResult,
    PersistenceManager,
    PersistenceManagerFactory,
    QuerySpecification,
    Relationship,
    Root,
    StatelessGraphObjectManager,
    VectorIndex,
    above,
    case_of,
    cypher_statement,
    equal_to,
    full_text_index,
    range_index,
    refs,
    transactional,
    uniqueness_constraint,
    vector_index,
)
from drivine.backend.postgres.postgres_backend import PostgresBackend
from drivine.backend.postgres.postgres_graph import PostgresGraph
from drivine.dsl.query import Query
from tests.integration.postgres.conftest import ON_POSTGRES
from tests.integration.sql.sql_seed import SqlSeed

pytestmark = ON_POSTGRES

GRAPH = PostgresGraph()


class Ticket(NodeFragment, labels=["PgStore", "Ticket"]):
    id: Annotated[str, NodeId()]
    title: str | None = None


class Owner(NodeFragment, labels=["PgStore", "Owner"]):
    id: Annotated[str, NodeId()]


class Item(NodeFragment, labels=["PgStore", "Item"]):
    id: Annotated[str, NodeId()]


class Tag(NodeFragment, labels=["PgStore", "Tag"]):
    id: Annotated[str, NodeId()]


class Holding(GraphView):
    owner: Annotated[Owner, Root()]
    items: Annotated[list[Item], Relationship("HOLDS")] = []
    tags: Annotated[list[Tag], Relationship("TAGGED")] = []


class Doc(NodeFragment, labels=["PgStore", "Doc"]):
    id: Annotated[str, NodeId()]
    body: Annotated[str | None, FullTextIndex()] = None
    embedding: Annotated[list[float] | None, VectorIndex(dimensions=3)] = None


@pytest.fixture
async def seed(pm: PersistenceManager) -> AsyncIterator[SqlSeed]:
    seed = SqlSeed(pm, "PgStore")
    await seed.clear()
    await pm.execute(QuerySpecification[Any](f"DELETE FROM {GRAPH.catalog} WHERE label LIKE 'PgStore%'"))
    yield seed
    await seed.clear()


async def exists(pm: PersistenceManager, table: str) -> bool:
    row = await pm.get_one(QuerySpecification[Any](f"SELECT to_regclass('{table}') IS NOT NULL AS made"))
    return row["made"]


async def test_makes_a_graphs_tables_at_its_providers_first_connection_whatever_is_sent_first(
    pm: PersistenceManager, registry: DatabaseRegistry, factory: PersistenceManagerFactory
):
    name = "pgstore_lazy"
    # CASCADE: the store's functions return a row of its node table.
    await pm.execute(QuerySpecification[Any](f"DROP TABLE IF EXISTS {name}_edge, {name}_node, {name}_schema CASCADE"))
    if registry.registered("postgres_lazy") is None:
        properties = dataclasses.replace(ConnectionProperties.from_env("postgres"), default_graph_path=name)
        registry.builder().with_properties(properties).register("postgres_lazy")
    lazy_pm = factory.get("postgres_lazy")
    assert not await exists(pm, f"{name}_node")
    # Plain SQL, through a persistence manager alone.
    assert await lazy_pm.query(QuerySpecification[Any]("SELECT 1 AS one")) == [{"one": 1}]
    for table in ("node", "edge", "schema"):
        assert await exists(pm, f"{name}_{table}")
    assert await StatelessGraphObjectManager(lazy_pm).count(Ticket) == 0
    # drivine4j's store, as its node table's comment says: a manager on the JVM finds it made.
    comment = await pm.get_one(
        QuerySpecification[Any](f"SELECT obj_description(to_regclass('{name}_node'), 'pg_class') AS version")
    )
    assert comment["version"] == PostgresGraph.version()
    await pm.execute(QuerySpecification[Any](f"DROP TABLE {name}_edge, {name}_node, {name}_schema CASCADE"))


async def test_a_store_an_earlier_layout_made_gains_what_it_lacks_at_its_providers_first_connection(
    pm: PersistenceManager, registry: DatabaseRegistry, factory: PersistenceManagerFactory
):
    # A store made at drivine:16 has no <graph>_list_text, which toString() of a list of open kind calls since
    # drivine:17 (drivine-cypher-spec#346): a provider's first connection finds the old version and makes it.
    name = "pgstore_layout16"
    drop = f"DROP TABLE IF EXISTS {name}_edge, {name}_node, {name}_schema CASCADE"
    await pm.execute(QuerySpecification[Any](drop))
    await pm.execute(QuerySpecification[Any](PostgresGraph(name).ensuring))
    await pm.execute(QuerySpecification[Any](f"DROP FUNCTION {name}_list_text(jsonb)"))
    await pm.execute(QuerySpecification[Any](f"COMMENT ON TABLE {name}_node IS 'drivine:16'"))
    if registry.registered("postgres_layout16") is None:
        properties = dataclasses.replace(ConnectionProperties.from_env("postgres"), default_graph_path=name)
        registry.builder().with_properties(properties).register("postgres_layout16")
    old = factory.get("postgres_layout16")
    rows = await old.query(
        QuerySpecification[Any](cypher_statement("CREATE (n:PgStoreOld {l: [1, 2]}) RETURN toString(n.l) AS text"))
    )
    assert rows == ["[1, 2]"]
    comment = await pm.get_one(
        QuerySpecification[Any](f"SELECT obj_description(to_regclass('{name}_node'), 'pg_class') AS version")
    )
    assert comment["version"] == PostgresGraph.version()
    await pm.execute(QuerySpecification[Any](drop))


async def test_a_pool_calls_the_graphs_function_of_a_lists_text_where_its_probe_finds_it_and_jit_wont_fire_on_it(
    pm: PersistenceManager, monkeypatch: pytest.MonkeyPatch
):
    # The store's probe of <graph>_list_text is asked once for a pool, and gives a row only where JIT won't fire on the
    # function (drivine-cypher-spec#566, liberation-data/drivine#953): a pool whose sessions have JIT off calls it, so a
    # function dropped after is missed, and the statement says what to do. A pool whose probe finds no function writes
    # the list's text out where it is read. The text is the same either way.
    name = "pgstore_list_text"
    drop = f"DROP TABLE IF EXISTS {name}_edge, {name}_node, {name}_schema CASCADE"
    await pm.execute(QuerySpecification[Any](drop))
    properties = dataclasses.replace(ConnectionProperties.from_env("postgres"), default_graph_path=name)
    # libpq reads the sessions' startup options from PGOPTIONS as each connection opens.
    monkeypatch.setenv("PGOPTIONS", "-c jit=off")
    jit_off = DatabaseRegistry()
    jit_off.builder().with_properties(properties).register("jit_off")
    none = DatabaseRegistry()
    none.builder().with_properties(properties).register("none")
    read = QuerySpecification[Any](cypher_statement("MATCH (n:PgStoreText) RETURN [toString(n.l), toString(n.s)]"))
    try:
        calling = PersistenceManagerFactory(jit_off).get("jit_off")
        await calling.execute(QuerySpecification[Any](cypher_statement("CREATE (:PgStoreText {l: [1, 2], s: ['a']})")))
        assert await calling.query(read) == [["[1, 2]", "[a]"]]
        await pm.execute(QuerySpecification[Any](f"DROP FUNCTION {name}_list_text(jsonb)"))
        with pytest.raises(DrivineError) as failed:
            await calling.query(read)
        assert str(failed.value).startswith(
            f"The graph '{name}' needs ensuring by a user with DDL rights: its function {name}_list_text, which "
            "toString() of a list calls, is missing"
        )
        # A pool first connecting to the store as it is now, its sessions' JIT as the server has it, finds no function
        # and writes the text out.
        monkeypatch.delenv("PGOPTIONS")
        assert await PersistenceManagerFactory(none).get("none").query(read) == [["[1, 2]", "[a]"]]
    finally:
        await jit_off.close()
        await none.close()
        await pm.execute(QuerySpecification[Any](drop))


async def test_a_store_without_the_texts_float_says_what_to_do_until_a_providers_first_connection_makes_it(
    pm: PersistenceManager, registry: DatabaseRegistry, factory: PersistenceManagerFactory
):
    # toFloat() of a text calls the graph's <graph>_to_float on Postgres since drivine:18 (drivine-cypher-spec#633),
    # which a store made at drivine:17 lacks. Drivine for TypeScript's ListTextStoreFunction.spec, ported.
    name = "pgstore_layout17"
    drop = f"DROP TABLE IF EXISTS {name}_edge, {name}_node, {name}_schema CASCADE"
    await pm.execute(QuerySpecification[Any](drop))
    properties = dataclasses.replace(ConnectionProperties.from_env("postgres"), default_graph_path=name)
    for it in ("postgres_layout17", "postgres_layout17_again"):
        if registry.registered(it) is None:
            registry.builder().with_properties(properties).register(it)
    store = factory.get("postgres_layout17")
    await store.execute(QuerySpecification[Any](cypher_statement("CREATE (:PgStoreFloat {s: '1_000'})")))
    read = QuerySpecification[Any](cypher_statement("MATCH (n:PgStoreFloat) RETURN toFloat(n.s)"))
    assert await store.query(read) == [1000]
    # As a store an earlier version made: no text's float function. The provider has connected, and makes it no more.
    await pm.execute(QuerySpecification[Any](f"DROP FUNCTION {name}_to_float(text)"))
    with pytest.raises(DrivineError) as failed:
        await store.query(read)
    # In drivine4j's and Drivine for TypeScript's words.
    assert str(failed.value) == (
        f"The graph '{name}' needs ensuring by a user with DDL rights: its function {name}_to_float, which "
        "toFloat() of a text calls, is missing (it came with the store layout drivine:18) - see "
        "https://drivine.org/store-layout/23/"
    )
    # toFloat() of a number names no function, so it runs on such a store.
    assert await store.query(QuerySpecification[Any](cypher_statement("RETURN toFloat(1)"))) == [1]
    # A provider's first connection to a store the version before made makes it.
    await pm.execute(QuerySpecification[Any](f"COMMENT ON TABLE {name}_node IS 'drivine:17'"))
    assert await factory.get("postgres_layout17_again").query(read) == [1000]
    await pm.execute(QuerySpecification[Any](drop))


async def test_makes_a_graphs_tables_when_its_managers_first_statement_is_a_batch_in_a_transaction_of_its_own(
    pm: PersistenceManager, registry: DatabaseRegistry, factory: PersistenceManagerFactory
):
    name = "pgstore_batch"
    await pm.execute(QuerySpecification[Any](f"DROP TABLE IF EXISTS {name}_edge, {name}_node, {name}_schema CASCADE"))
    if registry.registered("postgres_batch") is None:
        properties = dataclasses.replace(ConnectionProperties.from_env("postgres"), default_graph_path=name)
        registry.builder().with_properties(properties).register("postgres_batch")
    batch = StatelessGraphObjectManager(factory.get("postgres_batch"))
    # A fragment and a view: two statements, which run in a transaction the batch opens.
    await batch.save_all([Ticket(id="t1"), Holding(owner=Owner(id="o1"), items=[Item(id="i1")])])
    assert await batch.count(Ticket) == 1
    holding = await batch.load(Holding, "o1")
    assert holding is not None and [it.id for it in holding.items] == ["i1"]
    await pm.execute(QuerySpecification[Any](f"DROP TABLE {name}_edge, {name}_node, {name}_schema CASCADE"))


async def test_keeps_a_graphs_tables_made_at_a_transactions_first_statement_though_the_transaction_rolls_back(
    pm: PersistenceManager, registry: DatabaseRegistry, factory: PersistenceManagerFactory
):
    name = "pgstore_rolled"
    drop = f"DROP TABLE IF EXISTS {name}_edge, {name}_node, {name}_schema CASCADE"
    await pm.execute(QuerySpecification[Any](drop))
    if registry.registered("postgres_rolled") is None:
        properties = dataclasses.replace(ConnectionProperties.from_env("postgres"), default_graph_path=name)
        registry.builder().with_properties(properties).register("postgres_rolled")
    rolled = StatelessGraphObjectManager(factory.get("postgres_rolled"))

    @transactional()
    async def open_ticket() -> None:
        await rolled.save(Ticket(id="rolled-1"))
        raise ValueError("Changed our minds")

    with pytest.raises(ValueError, match="Changed our minds"):
        await open_ticket()
    assert await exists(pm, f"{name}_node")
    assert await rolled.count(Ticket) == 0
    await pm.execute(QuerySpecification[Any](drop))


async def test_makes_a_graphs_tables_when_its_managers_first_statement_is_a_schema_statement(
    pm: PersistenceManager, registry: DatabaseRegistry, factory: PersistenceManagerFactory
):
    name = "pgstore_schema_first"
    drop = f"DROP TABLE IF EXISTS {name}_edge, {name}_node, {name}_schema CASCADE"
    await pm.execute(QuerySpecification[Any](drop))
    if registry.registered("postgres_schema_first") is None:
        properties = dataclasses.replace(ConnectionProperties.from_env("postgres"), default_graph_path=name)
        registry.builder().with_properties(properties).register("postgres_schema_first")
    schema_first = StatelessGraphObjectManager(factory.get("postgres_schema_first"))
    assert (await schema_first.indexes.ensure(range_index("Ticket", "title"))).status == "CREATED"
    assert await exists(pm, f"{name}_schema")
    await pm.execute(QuerySpecification[Any](drop))


def test_refuses_a_graph_name_that_cant_name_its_tables_within_63_characters():
    assert len(PostgresGraph(f"g{'x' * 46}").name) == 47
    with pytest.raises(DrivineError, match="cannot name a graph on Postgres"):
        PostgresGraph(f"g{'x' * 47}")
    # The longest name it gives an object, a uniqueness constraint's of nothing readable, and the `_t` beside it.
    assert len(PostgresGraph(f"g{'x' * 46}").object_name("uq", ["\u00e9"])) + 2 <= 63


async def test_deletes_a_views_root_with_every_node_it_reaches_or_only_those_left_with_nothing_else(
    gom: StatelessGraphObjectManager, seed: SqlSeed
):
    async def holding(owner: str) -> None:
        await seed.node(["Owner"], {"id": owner})
        await seed.node(["Item"], {"id": f"{owner}-item"})
        await seed.node(["Tag"], {"id": f"{owner}-tag"})
        await seed.edge(owner, "HOLDS", f"{owner}-item")
        await seed.edge(owner, "TAGGED", f"{owner}-tag")

    await holding("all")
    await seed.edge("all-item", "TAGGED", "all-tag")
    await holding("orphans")
    # Another owner holds the orphans owner's tag, so a delete of orphans only leaves it: a node is an orphan when it
    # has no relationship but to the roots deleted.
    await seed.node(["Owner"], {"id": "other"})
    await seed.edge("other", "TAGGED", "orphans-tag")
    # Every node deleted (#375): all, all-item and all-tag; then orphans and orphans-item, the tag kept.
    assert await gom.delete(Holding, "all", cascade=CascadeType.DELETE_ALL) == 3
    assert await gom.load(Item, "all-item") is None
    assert await gom.load(Tag, "all-tag") is None
    assert await gom.delete(Holding, "orphans", cascade=CascadeType.DELETE_ORPHAN) == 2
    assert await gom.load(Item, "orphans-item") is None
    assert await gom.load(Tag, "orphans-tag") is not None
    assert await gom.load(Owner, "other") is not None


async def test_records_an_index_as_drivine4j_does_reads_a_filter_through_it_and_drops_what_it_recorded(
    pm: PersistenceManager, gom: StatelessGraphObjectManager, seed: SqlSeed
):
    await pm.execute(
        QuerySpecification[Any](
            f'INSERT INTO {GRAPH.nodes} (labels, props) SELECT \'["PgStore", "Ticket"]\', '
            "jsonb_build_object('id', 't' || i, 'title', 'title ' || i) FROM generate_series(1, 3000) i"
        )
    )
    await pm.execute(QuerySpecification[Any](f"ANALYZE {GRAPH.nodes}"))
    spec = range_index("Ticket", "title")
    assert (await gom.indexes.ensure(spec)).status == "CREATED"
    assert (await gom.indexes.ensure(spec)).status == "ALREADY_MATCHING"
    name = GRAPH.object_name("ix", ["Ticket", "title"])  # store layout 2's name, the module's
    recorded = await pm.query(
        QuerySpecification[Any](
            f"SELECT kind, properties, object_name FROM {GRAPH.catalog} WHERE label = 'Ticket' AND kind = 'RANGE_INDEX'"
        )
    )
    assert recorded == [{"kind": "RANGE_INDEX", "properties": '["title"]', "object_name": name}]
    backend = PostgresBackend(GRAPH)
    model = gom.registry.fragment(Ticket)
    query = backend.render_query(Query(where=refs(Ticket).title.eq("title 7")), model, lambda it: [])
    statement = backend.load_all_fragments(model, query.where)
    plan = await pm.query(
        QuerySpecification[Any](f"EXPLAIN {statement.text}").bind({**statement.bindings, **query.bindings})
    )
    # A DSL filter is the module's fragment, given the node's labels, which compares the property's JSON, the
    # expression layout 2's index is over (drivine-cypher-spec#235, step 3), so Postgres reads it through the index.
    assert name.lower() in json.dumps(plan)
    assert [it.id for it in await gom.load_all(Ticket, refs(Ticket).title.eq("title 7"))] == ["t7"]
    await gom.indexes.drop(spec)
    assert not await exists(pm, name)
    assert not any(it.label == "Ticket" for it in await gom.indexes.list("RANGE"))
    await gom.delete_all(Ticket)


async def test_compares_and_orders_text_in_the_query_dsl_by_its_code_points_b_before_a(
    gom: StatelessGraphObjectManager, seed: SqlSeed
):
    # The DSL's text is the module's, in the C collation (drivine-cypher-spec#235, step 3): by code point, as Neo4j
    # compares and orders it, where the library's own SQL used the database's collation (`a, b, B`).
    await gom.save_all([Ticket(id=f"c-{it}", title=it) for it in ("a", "B", "b")])
    q = refs(Ticket)

    async def titles(**query: Any) -> list[str | None]:
        return [it.title for it in await gom.load_all(Ticket, **query)]

    assert await titles(order_by=q.title.asc()) == ["B", "a", "b"]
    assert await titles(where=q.title.gt("B"), order_by=q.title.asc()) == ["a", "b"]
    assert await titles(order_by=q.title.asc(), seek=q.title.after("B")) == ["a", "b"]


async def test_reports_the_values_a_uniqueness_constraint_would_refuse_and_refuses_a_second_node_once_made(
    gom: StatelessGraphObjectManager, seed: SqlSeed
):
    await seed.node(["Ticket"], {"id": "u1", "title": "same"})
    await seed.node(["Ticket"], {"id": "u2", "title": "same"})
    spec = uniqueness_constraint("Ticket", "title")
    refused = await gom.constraints.ensure(spec)
    assert refused.status == "VIOLATION"
    assert refused.sample is not None
    [held] = refused.sample
    assert held["properties"] == {"title": "same"} and held["count"] == 2 and len(held["nodes"]) == 2
    await gom.delete(Ticket, "u2")
    assert (await gom.constraints.ensure(spec)).status == "CREATED"
    with pytest.raises(DrivineError):
        await seed.node(["Ticket"], {"id": "u3", "title": "same"})
    await gom.constraints.drop(spec)
    await gom.delete_all(Ticket)


async def test_searches_by_vector_and_by_text_alike_with_an_index_and_without_one(
    pm: PersistenceManager, gom: StatelessGraphObjectManager, seed: SqlSeed
):
    docs = [
        ("d1", "graph databases store nodes", [1, 0, 0]),
        ("d2", "a relational database stores rows", [0.9, 0.1, 0]),
        ("d3", "graphs of graphs", [0, 1, 0]),
        ("d4", "nothing at all", [0, 0, 1]),
    ]
    for id_, body, embedding in docs:
        await seed.node(["Doc"], {"id": id_, "body": body, "embedding": embedding})
    # A node with an embedding of another size is not measured, as pgvector measures vectors of one size.
    await seed.node(["Doc"], {"id": "d5", "body": "graph", "embedding": [1, 0]})

    async def nearest() -> list[str]:
        return [it.value.id for it in await gom.load_nearest(Doc, [1, 0, 0], top_k=2)]

    async def matching(text: str) -> list[tuple[str, float]]:
        return [(it.value.id, it.score) for it in await gom.load_matching(Doc, text, top_k=5)]

    exact = await nearest()
    assert exact == ["d1", "d2"]
    scored = await matching("graph -relational")
    # Scored by BM25 (drivine4j#604): each holds the word once, and d5's text is the shorter.
    assert [id_ for id_, _ in scored] == ["d5", "d1"]
    assert scored[0][1] == 1
    assert sorted(id_ for id_, _ in await matching("graph*")) == ["d1", "d3", "d5"]
    await gom.indexes.ensure(vector_index("Doc", "embedding", 3))
    await gom.indexes.ensure(full_text_index("Doc", "body"))

    async def trigram() -> bool | None:
        # Found by the shared module's lookup of the catalog, as load_matching finds it.
        lookup = PostgresBackend(GRAPH).full_text_index("Doc", ["body"])
        return lookup.found(await pm.query(lookup.statement.spec())).trigram

    assert await trigram() is True
    assert await nearest() == exact
    assert await matching("graph -relational") == scored
    await gom.indexes.drop(vector_index("Doc", "embedding", 3))
    await gom.indexes.drop(full_text_index("Doc", "body"))
    assert await trigram() is False


async def test_mints_the_store_identity_once_as_a_node_of_the_graph(pm: PersistenceManager):
    identity = await StatelessGraphObjectManager(pm).store_identity()
    again = await StatelessGraphObjectManager(pm).store_identity()
    assert again.id == identity.id


class Status(str, Enum):  # noqa: UP042 - not a StrEnum: str() of this one is its name, "Status.OPEN".
    OPEN = "Open"


class Level(Enum):
    LOW = 1
    HIGH = 2


class Job(NodeFragment, labels=["PgStore", "Job"]):
    id: Annotated[str, NodeId()]
    title: str
    level: Level


async def test_tests_text_against_a_str_enum_as_the_value_it_is_stored_as(gom: StatelessGraphObjectManager, seed):
    await gom.save_all([Job(id="a", title="Open", level=Level.HIGH), Job(id="b", title="Shut", level=Level.LOW)])
    q = refs(Job)
    assert [it.id for it in await gom.load_all(Job, q.title.eq_ignore_case(Status.OPEN))] == ["a"]
    assert [it.id for it in await gom.load_all(Job, q.title.starts_with(Status.OPEN))] == ["a"]


async def test_orders_by_a_case_comparing_with_an_enum_of_numbers_as_the_number_it_is_stored_as(
    gom: StatelessGraphObjectManager, seed
):
    await gom.save_all([Job(id="a", title="Open", level=Level.HIGH), Job(id="b", title="Shut", level=Level.LOW)])
    q = refs(Job)
    ranking = case_of([equal_to(q.level, Level.LOW).then(0)], 1)
    assert [it.id for it in await gom.load_all(Job, order_by=[ranking.asc(), q.id.asc()])] == ["b", "a"]


async def test_patches_where_a_raw_condition_holds_with_each_kind_of_value_written_into_it(
    gom: StatelessGraphObjectManager, seed
):
    await gom.save(Ticket(id="t1", title="Open"))
    where = (
        "(n.props ->> 'title') = $title AND CAST($flag AS boolean) AND $gone IS NULL "
        "AND CAST($at AS timestamptz) < now() AND CAST($ids AS jsonb) @> (n.props -> 'id')"
    )
    values = {"title": "Open", "flag": True, "gone": None, "at": datetime(2024, 1, 2, tzinfo=UTC), "ids": ["t1"]}
    unmet = await gom.patch(Ticket, "t1", set={"title": "Shut"}, where=where, bindings={**values, "flag": False})
    assert unmet == PatchResult(True, False, False)
    assert await gom.patch(Ticket, "t1", set={"title": "Shut"}, where=where, bindings=values) == PatchResult(
        True, True, True
    )
    assert (await gom.load(Ticket, "t1")).title == "Shut"


async def test_a_user_who_may_only_read_the_graphs_tables_reads_them_with_cypher_once_they_are_made(
    pm: PersistenceManager, factory: PersistenceManagerFactory
):
    name, role = "pgstore_read_only", f"drivine_reader_{uuid.uuid4().hex[:8]}"
    drop = f"DROP TABLE IF EXISTS {name}_edge, {name}_node, {name}_schema CASCADE"
    await pm.execute(QuerySpecification[Any](drop))
    owner = DatabaseRegistry()
    properties = dataclasses.replace(ConnectionProperties.from_env("postgres"), default_graph_path=name)
    owner.builder().with_properties(properties).register("owner")
    reader = DatabaseRegistry()
    reader.builder().with_properties(dataclasses.replace(properties, user_name=role, password="reader")).register(
        "reader"
    )
    try:
        await (
            PersistenceManagerFactory(owner)
            .get("owner")
            .execute(QuerySpecification[Any](cypher_statement("CREATE (:PgStore:Reader {id: 'r1'})")))
        )
        await pm.execute(QuerySpecification[Any](f"CREATE ROLE {role} LOGIN PASSWORD 'reader'"))
        await pm.execute(QuerySpecification[Any](f"GRANT SELECT ON {name}_node, {name}_edge, {name}_schema TO {role}"))
        found = (
            await PersistenceManagerFactory(reader)
            .get("reader")
            .query(QuerySpecification[Any](cypher_statement("MATCH (n:Reader) RETURN n.id")))
        )
        assert found == ["r1"]
    finally:
        await owner.close()
        await reader.close()
        await pm.execute(QuerySpecification[Any](drop))
        await pm.execute(QuerySpecification[Any](f"DROP ROLE IF EXISTS {role}"))


async def test_a_user_who_may_only_read_a_store_an_earlier_layout_made_is_told_to_have_the_graph_ensured(
    pm: PersistenceManager,
):
    # A store made at drivine:16 has no <graph>_list_text, which toString() of a list of open kind calls since
    # drivine:17 (drivine-cypher-spec#346), and a user who may only read it can't make it: the statement fails saying
    # what to do, not with the store's undefined function.
    name, role = "pgstore_old_reader", f"drivine_reader_{uuid.uuid4().hex[:8]}"
    drop = f"DROP TABLE IF EXISTS {name}_edge, {name}_node, {name}_schema CASCADE"
    await pm.execute(QuerySpecification[Any](drop))
    owner = DatabaseRegistry()
    properties = dataclasses.replace(ConnectionProperties.from_env("postgres"), default_graph_path=name)
    owner.builder().with_properties(properties).register("owner")
    reader = DatabaseRegistry()
    reader.builder().with_properties(dataclasses.replace(properties, user_name=role, password="reader")).register(
        "reader"
    )
    try:
        await (
            PersistenceManagerFactory(owner)
            .get("owner")
            .execute(QuerySpecification[Any](cypher_statement("CREATE (:PgStore:Old {id: 'o1', s: '1_000'})")))
        )
        await pm.execute(QuerySpecification[Any](f"DROP FUNCTION {name}_to_float(text)"))
        await pm.execute(QuerySpecification[Any](f"COMMENT ON TABLE {name}_node IS 'drivine:17'"))
        await pm.execute(QuerySpecification[Any](f"CREATE ROLE {role} LOGIN PASSWORD 'reader'"))
        await pm.execute(QuerySpecification[Any](f"GRANT SELECT ON {name}_node, {name}_edge, {name}_schema TO {role}"))
        reading = PersistenceManagerFactory(reader).get("reader")
        # toFloat() of a text needs the dropped drivine:18 to_float, so a reader of an older store is told to ensure.
        assert await reading.query(QuerySpecification[Any](cypher_statement("MATCH (n:Old) RETURN n.id"))) == ["o1"]
        with pytest.raises(DrivineError) as failed:
            await reading.query(QuerySpecification[Any](cypher_statement("MATCH (n:Old) RETURN toFloat(n.s)")))
        assert str(failed.value) == (
            f"The graph '{name}' needs ensuring by a user with DDL rights: its function {name}_to_float, which "
            "toFloat() of a text calls, is missing (it came with the store layout drivine:18) - see "
            "https://drivine.org/store-layout/23/"
        )
        assert getattr(failed.value.root_cause, "__cause__", None) is not None
    finally:
        await owner.close()
        await reader.close()
        await pm.execute(QuerySpecification[Any](drop))
        await pm.execute(QuerySpecification[Any](f"DROP ROLE IF EXISTS {role}"))


class Opened(NodeFragment, labels=["PgStore", "Opened"]):
    id: Annotated[str, NodeId()]
    at: datetime | None = None
    open: bool | None = None
    flags: list[bool] | None = None
    days: list[datetime] | None = None
    count: int | None = None


async def test_the_query_dsl_compares_seeks_orders_and_patches_a_boolean_and_a_moment_as_a_save_stores_them(
    gom: StatelessGraphObjectManager, seed: SqlSeed
):
    # A DSL filter, seek and order is the module's fragment (drivine-cypher-spec#235, step 3), which compares a moment
    # by the tag layout 2 holds it as and a boolean as the JSON boolean it is. A port of Drivine for TypeScript's
    # PostgresStore.spec, as test_sqlite_store ports SqliteStore.spec's.
    first, second = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC)
    await gom.save_all(
        [
            Opened(id="m1", at=first, open=True, flags=[True], days=[first], count=1),
            Opened(id="m2", at=second, open=False, flags=[False], days=[second], count=2),
        ]
    )
    q = refs(Opened)

    async def found(where: Any) -> list[str]:
        return sorted(it.id for it in await gom.load_all(Opened, where))

    assert await found(q.at.eq(first)) == ["m1"]
    assert await found(q.at.gt(first)) == ["m2"]
    assert await found(q.at.in_([second])) == ["m2"]
    assert await found(q.open.eq(True)) == ["m1"]
    assert await found(q.open.in_([False])) == ["m2"]
    assert await found(q.open.not_in([False])) == ["m1"]
    assert await found(q.flags.has_item(True)) == ["m1"]
    assert await found(q.days.has_item(second)) == ["m2"]
    assert [it.id for it in await gom.load_all(Opened, order_by=q.at.asc(), seek=q.at.after(first))] == ["m2"]
    assert [it.id for it in await gom.load_all(Opened, order_by=q.open.asc(), seek=q.open.after(False))] == ["m1"]
    ordered = case_of([equal_to(q.open, False).then(0), above(q.at, first).then(1)], 2).asc()
    assert [it.id for it in await gom.load_all(Opened, order_by=ordered)] == ["m2", "m1"]

    async def patched(where: Any, bindings: dict[str, Any] | None = None) -> bool:
        return (await gom.patch(Opened, "m1", set={"count": 3}, where=where, bindings=bindings)).applied

    assert await patched(q.at.eq(first))
    assert await patched(q.open.eq(True))
    assert await patched(q.open.in_([True]))
    assert await patched(q.days.has_item(first))
    assert not await patched(q.open.eq(False))
    assert await patched("(n.props ->> 'open') = $open", {"open": True})


@pytest.mark.xfail(
    strict=True,
    reason="A raw where is SQL, which the module's fragments don't write: n.props ->> 'at' reads the tag layout 2 "
    "holds a moment as, and the moment is written in as its ISO text, so the two are never equal (drivine#782).",
)
async def test_a_raw_where_compares_a_moment_as_a_save_stores_it(gom: StatelessGraphObjectManager, seed: SqlSeed):
    first = datetime(2026, 1, 1, tzinfo=UTC)
    await gom.save(Opened(id="m1", at=first))
    patched = await gom.patch(
        Opened, "m1", set={"count": 3}, where="(n.props ->> 'at') = $when", bindings={"when": first}
    )
    assert patched.applied


async def test_a_raw_wheres_binding_named_as_the_dsls_own_keeps_its_value_beside_a_seek(
    gom: StatelessGraphObjectManager, seed: SqlSeed
):
    # The DSL's values are bound under the shared module's names (`_cy__q0`), so a caller's `_q0` is the caller's.
    # Were the seek's value bound as `_q0` too, the where would keep every node but "a", and find "b" and "c".
    await gom.save_all([Ticket(id=it) for it in ("a", "b", "c")])
    q = refs(Ticket)
    found = await gom.load_all(Ticket, "n.id <> $_q0", bindings={"_q0": "b"}, order_by=q.id.asc(), seek=q.id.after("a"))
    assert [it.id for it in found] == ["c"]
