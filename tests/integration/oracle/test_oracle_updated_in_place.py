"""
#609: on Oracle 23.26.4 a node updated in place is held as OSON version 2, which python-oracledb's thin mode can't read
(DPY-3021, oracle/python-oracledb#622), and encoded again it can still come back so. A compiled Cypher statement that
returned such a node failed, a read and a write alike, and a write had been kept by the time its rows failed; so did a
save under NullPolicy.CLEAR, and update(), of a node with a property bag or open labels, which read what it holds first.
Its rows, and what it holds, are now text the driver never decodes (oracleReadsAsText, oracleRowsAsText, and the held
properties as extended JSON). On 23.26.3, the image the suite pins,
every case here passed before too: run it on 23.26.4 with ORACLE_TEST_IMAGE=gvenzl/oracle-free:23-faststart.
"""

from typing import Any

import pytest

from drivine import CursorSpecification, NullPolicy, PersistenceManager, QuerySpecification, StatelessGraphObjectManager
from drivine.query.statement import cypher_statement
from tests.integration.oracle.oracle_seed import ON_ORACLE
from tests.models import Badge

pytestmark = [ON_ORACLE]

UPDATES = [
    "SET n.extra = 'x'",
    "SET n.n = n.n + 100",
    "SET n += {extra: 'y', more: [1, 2]}",
    "SET n.f = 2.5",
    "SET n.tags = ['a', 'b', 'c']",
    "REMOVE n.f",
    "SET n.big = 9007199254740993",
    "SET n.m = 1 SET n.m = 2",
    "SET n.extra = 'z' REMOVE n.extra",
    "SET n.s = 'long text ' + toString(n.n)",
    "SET n.when = date('2024-01-01')",
]
"""
Each the way one node is updated in place; one more node is created and left as it is. Each node is found and ordered
by `i`, which no update changes.
"""

COUNT = len(UPDATES) + 1


def spec(cypher: str, parameters: dict[str, Any] | None = None) -> QuerySpecification[Any]:
    return QuerySpecification[Any](cypher_statement(cypher)).bind(parameters)


async def updated(pm: PersistenceManager) -> list[dict[str, Any]]:
    """Makes the nodes anew, updates each in place, and gives each node's properties as they are then held."""
    await pm.query(spec("MATCH (n) WHERE n:CyInPlace OR n:CyInPlaceMade DETACH DELETE n"))
    await pm.query(spec("UNWIND range(0, $last) AS i CREATE (:CyInPlace {i: i, n: i, f: 1.0})", {"last": COUNT - 1}))
    for i, update in enumerate(UPDATES):
        await pm.query(spec(f"MATCH (n:CyInPlace {{i: $i}}) {update}", {"i": i}))
    return await pm.query(spec("MATCH (n:CyInPlace) RETURN properties(n) ORDER BY n.i"))


def no_stamp(found: list[Any]) -> list[Any]:
    return [{key: value for key, value in it.items() if not key.startswith("__drivine")} for it in found]


async def test_a_read_returns_a_node_updated_in_place(pm: PersistenceManager):
    held = await updated(pm)
    assert len(held) == COUNT
    assert held[UPDATES.index("SET n.f = 2.5")]["f"] == 2.5
    assert isinstance(held[-1]["f"], float)
    assert held[UPDATES.index("SET n.big = 9007199254740993")]["big"] == 9007199254740993
    assert held[UPDATES.index("SET n.when = date('2024-01-01')")]["when"] == "2024-01-01"
    order = "ORDER BY n.i"
    assert no_stamp(await pm.query(spec(f"MATCH (n:CyInPlace) RETURN n {order}"))) == no_stamp(held)
    assert no_stamp(await pm.query(spec(f"MATCH (n:CyInPlace) RETURN n {order} LIMIT {COUNT}"))) == no_stamp(held)
    assert no_stamp(await pm.query(spec(f"MATCH (n:CyInPlace) RETURN n {{.*}} {order}"))) == no_stamp(held)
    cursor_spec = CursorSpecification[Any](cypher_statement(f"MATCH (n:CyInPlace) RETURN n {order}")).batch_size(3)
    async with await pm.open_cursor(cursor_spec) as cursor:
        assert no_stamp([it async for it in cursor]) == no_stamp(held)


@pytest.mark.parametrize(
    "write",
    [
        "MATCH (n:CyInPlace) CREATE (:CyInPlaceMade {n: n.i}) RETURN n ORDER BY n.i",
        "MATCH (n:CyInPlace) CREATE (:CyInPlaceMade {n: n.i}) RETURN properties(n) ORDER BY n.i",
        "MATCH (n:CyInPlace) CREATE (n)-[:MADE]->(:CyInPlaceMade {n: n.i}) RETURN n ORDER BY n.i",
        "MATCH (n:CyInPlace) CREATE (n)-[r:MADE]->(:CyInPlaceMade {n: n.i}) DELETE r RETURN n ORDER BY n.i",
    ],
)
async def test_a_write_returns_a_node_updated_in_place_and_is_kept(pm: PersistenceManager, write: str):
    held = await updated(pm)
    assert no_stamp(await pm.query(spec(write))) == no_stamp(held)
    assert await pm.query(spec("MATCH (m:CyInPlaceMade) RETURN m.n ORDER BY m.n")) == list(range(COUNT))


async def test_a_merge_returns_a_node_it_found_updated_in_place(pm: PersistenceManager):
    held = await updated(pm)
    for i in range(COUNT):
        assert no_stamp(await pm.query(spec("MERGE (n:CyInPlace {i: $i}) RETURN n", {"i": i}))) == no_stamp([held[i]])
    assert await pm.query(spec("MATCH (n:CyInPlace) RETURN count(n)")) == [COUNT]


async def badge_updated_in_place(gom: StatelessGraphObjectManager, pm: PersistenceManager) -> None:
    """A Badge, two bags and open labels, saved, then updated in place by a Cypher SET and a save of a bag."""
    await pm.query(spec("MATCH (n:Badge) DETACH DELETE n"))
    await gom.save(Badge(uuid="b1", name="Ada", metadata={"a": 1, "b": 2.5}, extras={"x": 1, "y": 2}, kinds=["Kept"]))
    await pm.query(spec("MATCH (n:Badge {uuid: 'b1'}) SET n.name = 'Grace', n.`metadata.since` = date('2024-01-01')"))
    loaded = await gom.load(Badge, "b1")
    assert loaded is not None
    loaded.metadata = {**loaded.metadata, "c": 3}
    await gom.save(loaded)


async def test_a_clear_save_reads_what_a_node_updated_in_place_holds(gom: StatelessGraphObjectManager, pm):
    await badge_updated_in_place(gom, pm)
    loaded = await gom.load(Badge, "b1")
    assert loaded is not None
    loaded.metadata = {"a": 1}
    loaded.extras = {"y": 2}
    loaded.kinds = []
    await gom.save(loaded, null_policy=NullPolicy.CLEAR)
    saved = await gom.load(Badge, "b1")
    assert saved is not None
    # A flat bag's entries are never cleared: only a namespaced bag's held keys are (see bag_entries).
    assert (saved.name, saved.metadata, saved.extras, saved.kinds) == ("Grace", {"a": 1}, {"x": 1, "y": 2}, [])


async def test_an_update_reads_what_a_node_updated_in_place_holds(gom: StatelessGraphObjectManager, pm):
    await badge_updated_in_place(gom, pm)

    def change(badge: Badge) -> Badge:
        badge.metadata = {"b": 2.5}
        badge.kinds = ["Other"]
        return badge

    await gom.update(Badge, "b1", change)
    saved = await gom.load(Badge, "b1")
    assert saved is not None
    assert (saved.name, saved.metadata, saved.extras, saved.kinds) == ("Grace", {"b": 2.5}, {"x": 1, "y": 2}, ["Other"])
