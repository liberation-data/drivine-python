# Written by scripts/unasync.py from tests/integration/sqlite/test_sqlite_write_floor.py:
# change that, and run the script again.
"""
Each of the object manager's writes raises a SQLite store's write floor (drivine-cypher-spec#255) where it writes a
moment in a time zone by name, through the connection of each API: a batch, a patch, a relationship's properties, a
transaction, and a cursor.
"""

from typing import Annotated, Any

import apsw
import pytest

from drivine.backend.sql.value_layout import TagText
from drivine.query.statement import cypher_statement
from drivine.sync import (
    CursorSpecification,
    DrivineError,
    NodeFragment,
    NodeId,
    PersistenceManager,
    QuerySpecification,
    StatelessGraphObjectManager,
    node_ref,
)

ZONED = TagText("2020-06-01T12:00:00+02:00[Europe/Stockholm]", "datetime")


class Meeting(NodeFragment, labels=["Meeting"]):
    id: Annotated[str, NodeId()]
    at: Any = None


def save_all_zoned(gom: StatelessGraphObjectManager) -> None:
    gom.save_all([Meeting(id="m3", at=ZONED)])


def patch_zoned(gom: StatelessGraphObjectManager) -> None:
    gom.patch(Meeting, "m1", set={"at": ZONED})


def patch_all_zoned(gom: StatelessGraphObjectManager) -> None:
    gom.patch_all([Meeting(id="m1", at=ZONED)], only=["at"])


def relate_zoned(gom: StatelessGraphObjectManager) -> None:
    assert gom.edges.relate(node_ref(Meeting, "m1"), node_ref(Meeting, "m2"), "BEFORE", {"since": ZONED})


def floored(path: str) -> bool:
    connection = apsw.Connection(path)
    try:
        return bool(connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'drivine_floor'").fetchall())
    finally:
        connection.close()


@pytest.mark.parametrize("write", [save_all_zoned, patch_zoned, patch_all_zoned, relate_zoned])
def test_a_write_of_a_moment_in_a_zone_by_name_raises_the_floor_and_keeps_the_zone(
    gom: StatelessGraphObjectManager, pm: PersistenceManager, path: str, write: Any
):
    gom.save_all([Meeting(id="m1"), Meeting(id="m2")])
    assert not floored(path)
    write(gom)
    assert floored(path)
    held = pm.query(
        QuerySpecification[Any](
            "SELECT COUNT(*) AS n FROM (SELECT props FROM drivine_node UNION ALL SELECT props FROM drivine_edge) "
            "WHERE instr(props, 'Europe/Stockholm') > 0"
        )
    )
    assert held == [{"n": 1}]


def test_a_cursor_over_a_statement_that_writes_a_moment_in_a_zone_by_name_raises_the_floor(
    pm: PersistenceManager, path: str
):
    created = CursorSpecification[Any](cypher_statement("CREATE (n:Meeting {at: $at}) RETURN toString(n.at)"))
    with pm.open_cursor(created.bind({"at": ZONED})) as cursor:
        assert [it for it in cursor] == [str(ZONED)]
    assert floored(path)


def test_a_cypher_update_of_a_store_whose_floor_is_above_this_drivines_is_refused_naming_why(
    pm: PersistenceManager, path: str
):
    pm.execute(QuerySpecification[Any](cypher_statement("CREATE (n:Meeting {n: 1})")))
    later = apsw.Connection(path)
    try:
        # A later Drivine's floor, whose trigger calls a level this one doesn't register.
        later.execute("CREATE TRIGGER later_floor BEFORE UPDATE ON drivine_node BEGIN SELECT drivine_writes_2(); END")
    finally:
        later.close()
    # A compiled statement's update is run by a function of Drivine's, whose failure is the statement's.
    with pytest.raises(DrivineError, match="Upgrade Drivine to update it"):
        pm.execute(QuerySpecification[Any](cypher_statement("MATCH (n:Meeting) SET n.n = 2")))
    assert pm.query(QuerySpecification[Any](cypher_statement("MATCH (n:Meeting) RETURN n.n"))) == [1]
