"""
The Cypher spec's `names` and `refusals` (store.yaml): what a SQL store names the objects it makes beside its tables,
`<graph>_<kind><layout>_<readable>_<hash>`, and which graph names it refuses, so a store made from the JVM, Node and
Python names each object alike (liberation-data/drivine-python#684).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from drivine.backend.oracle.oracle_graph import OracleGraph
from drivine.backend.postgres.postgres_graph import PostgresGraph
from drivine.backend.sql.sql_graph import SqlGraph
from drivine.backend.sqlite.sqlite_graph import SqliteGraph
from drivine.drivine_error import DrivineError

STORE: dict[str, Any] = yaml.safe_load((Path(__file__).parent.parent / "cypher" / "store.yaml").read_text())
GRAPHS: dict[str, type[SqlGraph]] = {"postgres": PostgresGraph, "oracle": OracleGraph, "sqlite": SqliteGraph}


@pytest.mark.parametrize("case", STORE["names"], ids=lambda it: f"{it['store']}-{it['kind']}-{it['name']}")
def test_names_an_object_as_the_spec_does(case: dict[str, Any]) -> None:
    graph = GRAPHS[case["store"]](case["graph"])  # pyright: ignore[reportCallIssue]
    assert graph.object_name(case["kind"], case["parts"]) == case["name"]


@pytest.mark.parametrize(
    "case", STORE["refusals"], ids=lambda it: f"{it['store']}-{len(it['graph'])}-{it['graph'][:12]}"
)
def test_refuses_a_graphs_name_as_the_spec_does(case: dict[str, Any]) -> None:
    if case["refusal"] is None:
        assert GRAPHS[case["store"]](case["graph"]).name == case["graph"]  # pyright: ignore[reportCallIssue]
    else:
        with pytest.raises(DrivineError) as refused:
            GRAPHS[case["store"]](case["graph"])  # pyright: ignore[reportCallIssue]
        assert str(refused.value) == case["refusal"]
