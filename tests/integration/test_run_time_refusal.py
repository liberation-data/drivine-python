"""
A statement refused only as a row reaches the refusal (drivine-cypher-spec#400, #706) fails with the compiler's own
message, through the graph's `<graph>_fail`, which ensuring makes: Postgres raises the message alone, and Oracle as
ORA-20419. Over rows that never reach it, the same statement runs and gives its rows. A store without the function (made
before it, or by a user who may not make one) fails as before, by casting the message to a number, and runs everything
else alike. drivine4j's RunTimeRefusalStoreTest, and Drivine for TypeScript's RunTimeRefusal.spec.
"""

import dataclasses
import itertools
import time
from collections.abc import AsyncIterator
from typing import Any

import pytest

from drivine import (
    ConnectionProperties,
    DatabaseRegistry,
    PersistenceManager,
    PersistenceManagerFactory,
    QuerySpecification,
    cypher_statement,
)
from tests.integration.conftest import ORACLE, POSTGRES

STORES = [
    pytest.param("postgres", marks=pytest.mark.skipif(not POSTGRES, reason="Postgres is not configured.")),
    pytest.param("oracle", marks=pytest.mark.skipif(not ORACLE, reason="Oracle is not configured: ORACLE_TESTS=true.")),
]

GUARDED = (
    "A value is of a kind Neo4j fails the statement for, which only the row tells, so the statement writes nothing"
)
"""What a statement that writes says of a value whose kind only the row tells, before it writes anything."""

KEYS = "keys() takes a map, a node or a relationship, as in Neo4j, not a"
DELETED = "A node the statement deleted has no properties or labels to read, as in Neo4j"


def merge_arithmetic(i: int) -> str:
    """#400's: `n.flag + 1` of a truth value, in a MERGE over the node whose `i` is the one given."""
    return f"MATCH (n:DivP) WHERE n.i = {i} MERGE (n)-[r:DB {{w: n.flag + 1}}]->(n) RETURN r.w"


def keys_of_list(label: str) -> str:
    """#706's: `keys()` of a list, the label given."""
    return f"MATCH (n:{label}) RETURN keys(collect(n.vn)[0])"


def deleted_read(k: int) -> str:
    """A read of a node the statement deleted, the node's `k` given."""
    return f"MATCH (n:DN) WHERE n.k = {k} DELETE n RETURN n.v"


_STAMP = format(int(time.time() * 1000), "x")[-7:]
_COUNT = itertools.count(1)


class Store:
    """The store a test runs on: managers of pools of their own, each on a graph, and the graphs dropped after."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.postgres = name == "postgres"
        self.graphs: list[str] = []
        self.registries: list[DatabaseRegistry] = []

    def graph(self, tag: str) -> str:
        graph = f"rtr_{'pg' if self.postgres else 'ora'}_{tag}_{_STAMP}{next(_COUNT)}"
        self.graphs.append(graph)
        return graph

    def manager(self, graph: str, **as_: Any) -> tuple[PersistenceManager, DatabaseRegistry]:
        """A non-transactional persistence manager of a pool of its own on `graph`, as the user `as_` names if given."""
        registry = DatabaseRegistry()
        self.registries.append(registry)
        properties = dataclasses.replace(ConnectionProperties.from_env(self.name), default_graph_path=graph, **as_)
        registry.builder().with_properties(properties).register(self.name)
        return PersistenceManagerFactory(registry).get(self.name), registry

    def admin(self) -> PersistenceManager:
        return self.manager(self.graph("admin"))[0]

    def assert_own_message(self, error: str, message: str) -> None:
        assert (message if self.postgres else f"ORA-20419: {message}") in error, error
        assert ("invalid input syntax" if self.postgres else "ORA-01722") not in error, error

    def assert_cast_message(self, error: str, message: str) -> None:
        if self.postgres:
            assert f'invalid input syntax for type integer: "{message}' in error, error
        else:
            assert "ORA-01722" in error, error
            assert "ORA-20419" not in error, error

    async def drop_fail(self, pm: PersistenceManager, graph: str) -> None:
        await sql(pm, f"DROP FUNCTION IF EXISTS {graph}_fail(text)" if self.postgres else f"DROP FUNCTION {graph}_fail")

    async def ensure_again(self, pm: PersistenceManager, graph: str) -> PersistenceManager:
        """Ensures `graph` again, on a pool of its own: on Postgres, as a store of the version before."""
        if self.postgres:
            await sql(pm, f"COMMENT ON TABLE {graph}_node IS 'drivine:17'")
        again = self.manager(graph)[0]
        await cypher(again, "RETURN 1")
        return again


async def cypher(pm: PersistenceManager, text: str) -> list[Any]:
    return await pm.query(QuerySpecification[Any](cypher_statement(text)))


async def sql(pm: PersistenceManager, text: str) -> None:
    await pm.execute(QuerySpecification[Any](text))


def text(error: BaseException) -> str:
    """The message of `error` and of each of its causes, one line each."""
    lines: list[str] = []
    seen: set[int] = set()
    at: BaseException | None = error
    while at is not None and id(at) not in seen:
        seen.add(id(at))
        lines.append(str(at))
        at = at.__cause__ or at.__context__
    return "\n".join(lines)


async def refused(pm: PersistenceManager, statement: str) -> str:
    """The failure of `statement` on `pm`, as `text`, after the statement."""
    try:
        await cypher(pm, statement)
    except Exception as error:  # noqa: BLE001 - the failure is what the test reads
        return f"{statement}\n{text(error)}"
    raise AssertionError(f"{statement} ran, where it was to be refused")


@pytest.fixture(params=STORES)
async def store(request: pytest.FixtureRequest) -> AsyncIterator[Store]:
    on = Store(request.param)
    yield on
    pm = on.admin()
    for graph in on.graphs:
        if on.postgres:
            await sql(pm, f"DROP TABLE IF EXISTS {graph}_edge, {graph}_node, {graph}_schema CASCADE")
        else:
            await sql(pm, f"DROP PROPERTY GRAPH IF EXISTS {graph}")
            for table in ("edge", "node", "schema"):
                await sql(pm, f"DROP TABLE IF EXISTS {graph}_{table} PURGE")
    for registry in on.registries:
        await registry.close()


async def test_arithmetic_of_a_truth_value_in_a_merge_is_refused_before_anything_is_written(store: Store) -> None:
    # #400's own: a statement that writes tests first each value whose kind only the row tells, and fails with one
    # message for them all before it writes (drivine-cypher-spec#458, #493), alike with the function and without it.
    pm, _ = store.manager(store.graph("merge"))
    await cypher(pm, "CREATE (:DivP {i: 3, flag: true})")
    assert GUARDED in await refused(pm, merge_arithmetic(3))
    assert await cypher(pm, merge_arithmetic(4)) == []
    assert await cypher(pm, "MATCH ()-[r:DB]->() RETURN count(r)") == [0]


async def test_keys_of_a_list_fails_with_the_refusals_message_and_over_no_such_row_runs(store: Store) -> None:
    pm, _ = store.manager(store.graph("keys"))
    await cypher(pm, "CREATE (:T {vn: 3})")
    store.assert_own_message(await refused(pm, keys_of_list("T")), KEYS)
    assert await cypher(pm, keys_of_list("TNone")) == [None]


async def test_a_read_of_a_node_the_statement_deleted_fails_with_the_refusals_message_and_the_node_stays(
    store: Store,
) -> None:
    pm, _ = store.manager(store.graph("deleted"))
    await cypher(pm, "CREATE (:DN {k: 1, v: 'a'})")
    store.assert_own_message(await refused(pm, deleted_read(1)), DELETED)
    assert await cypher(pm, "MATCH (n:DN) RETURN count(n)") == [1]
    assert await cypher(pm, deleted_read(2)) == []
    assert await cypher(pm, "MATCH (n:DN) RETURN count(n)") == [1]


async def test_a_store_without_the_function_fails_each_refusal_as_before_and_gains_it_when_ensured(
    store: Store,
) -> None:
    # A graph of its own, ensured and then without the function before any statement asks: what a session found is
    # remembered for the process, as a store an earlier version made, or whose user may not make a function, is.
    bare = store.graph("nf")
    nf, _ = store.manager(bare)
    await cypher(nf, "RETURN 1")
    await store.drop_fail(nf, bare)
    await cypher(nf, "CREATE (:DivP {i: 3, flag: true}), (:T {vn: 3}), (:DN {k: 1, v: 'a'})")
    assert GUARDED in await refused(nf, merge_arithmetic(3))
    store.assert_cast_message(await refused(nf, keys_of_list("T")), KEYS)
    store.assert_cast_message(await refused(nf, deleted_read(1)), DELETED)
    # Rows that never reach a refusal, and statements with none, run alike.
    assert await cypher(nf, merge_arithmetic(4)) == []
    assert await cypher(nf, keys_of_list("TNone")) == [None]
    assert await cypher(nf, deleted_read(2)) == []
    assert await cypher(nf, "MATCH (n:DN) RETURN count(n) + 2") == [3]
    # Ensured again, the store has the function, and the refusal gives its own message, on the first pool too.
    again = await store.ensure_again(nf, bare)
    store.assert_own_message(await refused(again, keys_of_list("T")), KEYS)
    store.assert_own_message(await refused(nf, deleted_read(1)), DELETED)


async def test_a_function_dropped_after_a_session_found_it_fails_the_next_statement_and_the_one_after_casts(
    store: Store,
) -> None:
    if not store.postgres:
        pytest.skip("Oracle remembers a function found for as long as the process runs, as drivine4j does.")
    # Found once, it is remembered: the statement that finds it gone says so, and has the next asked again.
    gone = store.graph("gone")
    pm, _ = store.manager(gone)
    await cypher(pm, "CREATE (:T {vn: 3})")
    store.assert_own_message(await refused(pm, keys_of_list("T")), KEYS)
    await store.drop_fail(pm, gone)
    assert f"function {gone}_fail(text) does not exist" in await refused(pm, keys_of_list("T"))
    store.assert_cast_message(await refused(pm, keys_of_list("T")), KEYS)
    assert await cypher(pm, keys_of_list("TNone")) == [None]


@pytest.mark.parametrize("found_first", [True, False], ids=["revoked-after-found", "revoked-before"])
async def test_a_session_that_may_not_execute_the_function_casts_and_runs_what_never_reaches_a_refusal(
    store: Store, found_first: bool
) -> None:
    if not store.postgres:
        pytest.skip("Oracle's EXECUTE is the owner's to grant; drivine4j tests the revoke on Postgres alone.")
    # The function is there, its EXECUTE revoked from PUBLIC: called, it would fail every statement as it starts, over
    # rows that never reach the refusal too. Revoked after a session found it, the statement that finds it so fails,
    # and has the next asked again. The owner, who may, still has the refusal's own message.
    g = store.graph("rv" if found_first else "nx")
    role = f"{g}_r"
    owner, _ = store.manager(g)
    su = store.admin()
    await cypher(owner, "CREATE (:T {vn: 3})")
    await sql(su, f"CREATE ROLE {role} LOGIN PASSWORD 'reader'")
    try:
        await sql(su, f"GRANT SELECT ON {g}_node, {g}_edge, {g}_schema TO {role}")
        reader, readers = store.manager(g, user_name=role, password="reader")
        if found_first:
            store.assert_own_message(await refused(reader, keys_of_list("T")), KEYS)
        await sql(su, f"REVOKE EXECUTE ON FUNCTION {g}_fail(text) FROM PUBLIC")
        if found_first:
            assert f"permission denied for function {g}_fail" in await refused(reader, keys_of_list("TNone"))
        assert await cypher(reader, keys_of_list("TNone")) == [None]
        store.assert_cast_message(await refused(reader, keys_of_list("T")), KEYS)
        store.assert_own_message(await refused(owner, keys_of_list("T")), KEYS)
        # Closed before its role is dropped.
        await readers.close()
        store.registries.remove(readers)
    finally:
        await sql(su, f"GRANT EXECUTE ON FUNCTION {g}_fail(text) TO PUBLIC")
        await sql(su, f"DROP OWNED BY {role}")
        await sql(su, f"DROP ROLE {role}")
