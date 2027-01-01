"""What drivine4j names the objects a SQL store makes beside its tables: this library names them alike, to the hash."""

import json
from pathlib import Path

from drivine.backend.oracle.oracle_graph import OracleGraph
from drivine.backend.sql.sql_graph import LAYOUT

DRIVINE4J = json.loads((Path(__file__).parent.parent / "golden" / "drivine4j-oracle-schema.json").read_text())
"""What drivine4j wrote of a store's schema on Oracle, and the names it gives objects (see its `source`)."""


def test_names_objects_as_drivine4j_names_them_to_the_hash_of_javas_string_hash_code():
    """
    drivine4j's names of that commit, but for the store layout's digit after the kind, which it named without then
    (`<graph>_ix_…`) and names with now, as the Cypher spec's `names` pins (see test_store_names_spec).
    """
    # A graph's name of that commit past the longest the spec takes now (112 on Oracle, as `_uq2__` is a character
    # longer) is refused (see test_store_names_spec's refusals).
    names = [it for it in DRIVINE4J["objectNames"] if len(it["graph"]) <= 112]
    assert len(names) > 10
    for it in names:
        written = OracleGraph(it["graph"]).object_name(it["kind"], it["parts"])
        assert written == it["name"].replace(f"_{it['kind']}_", f"_{it['kind']}{LAYOUT}_", 1)
