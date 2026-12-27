"""
A nearest search on SQLite is the shared module's (liberation-data/drivine-cypher-spec#834): the module's candidates
read with no second join of the node table, the query vector bound under the name the plan gives it, and the side
table's catch-up carried only where the search reads the table, with nothing to run in its place, as the search is right
without it. As Drivine for TypeScript's SqliteVectorSearch.spec.
"""

from __future__ import annotations

import json
from typing import Annotated, Any

import pytest

from drivine import DrivineError, ModelRegistry, NodeFragment, NodeId, VectorIndex
from drivine.backend.nearest_search import NearestSearch
from drivine.backend.sqlite.sqlite_backend import SqliteBackend
from drivine.backend.sqlite.sqlite_graph import SqliteGraph
from drivine.backend.sqlite.sqlite_search import SqliteSearch
from drivine.cypher import shared_compiler
from drivine.cypher.shared_compiler import VectorIndexFound, vector_search


class Doc(NodeFragment, labels=["Doc", "Kept"]):
    id: Annotated[str, NodeId()]
    embedding: Annotated[list[float] | None, VectorIndex(dimensions=3)] = None


SIDE = "drivine_v2_Docembedding_1a2b3c"
DOC = ModelRegistry().fragment(Doc)
BACKEND = SqliteBackend(SqliteGraph())
SEARCH = NearestSearch("Doc", "embedding", "COSINE", 5, dimensions=3)


def test_the_modules_candidates_are_the_row_a_filter_reads_and_the_vector_is_bound_by_the_plans_name():
    widened = NearestSearch("Doc", "embedding", "COSINE", 20, "n_.nid > 0", True, 4, dimensions=3)
    planned = SqliteSearch(BACKEND.graph).nearest_plan(DOC, widened)
    statement = BACKEND.nearest(DOC, widened)
    assert f"FROM ({planned.statement}) n_\n" in statement.text
    assert "WHERE n_.score >= $_threshold AND (n_.nid > 0)\n" in statement.text
    assert statement.text.endswith("ORDER BY n_.score DESC, n_.nid\nLIMIT 4")
    # The node table is read only within the module's candidates.
    assert statement.text.count("JOIN drivine_node") == planned.statement.count("JOIN drivine_node")
    assert statement.vector_parameter == planned.vector
    assert statement.bindings == planned.parameters
    # The search's top_k is what comes back, and search_k what is measured.
    assert json.loads(planned.request)["vector"]["topK"] == 4
    assert json.loads(planned.request)["vector"]["searchK"] == 20


def test_the_side_tables_catch_up_is_carried_only_where_the_search_reads_it_with_nothing_in_its_place():
    assert BACKEND.nearest(DOC, SEARCH).catch_up is None
    # A record of an earlier form names no table: each node's JSON is measured.
    assert (
        BACKEND.nearest(
            DOC, NearestSearch("Doc", "embedding", "COSINE", 5, dimensions=3, index=VectorIndexFound(3))
        ).catch_up
        is None
    )
    indexed = NearestSearch("Doc", "embedding", "COSINE", 5, dimensions=3, index=VectorIndexFound(3, SIDE))
    statement = BACKEND.nearest(DOC, indexed)
    planned = SqliteSearch(BACKEND.graph).nearest_plan(DOC, indexed)
    assert SIDE in statement.text
    assert statement.catch_up is not None
    assert statement.catch_up.behind == planned.behind
    assert statement.catch_up.statements == planned.catch_up
    assert statement.catch_up.without is None
    assert statement.spec().full_text_catch_up is statement.catch_up
    # A vector of another size than the index's measures each node's JSON, with no catch-up.
    other = BACKEND.nearest(
        DOC, NearestSearch("Doc", "embedding", "COSINE", 5, dimensions=2, index=VectorIndexFound(3, SIDE))
    )
    assert other.catch_up is None
    assert SIDE not in other.text


def test_a_side_table_that_isnt_a_name_drivine_makes_is_refused_and_a_search_needs_the_vectors_size():
    with pytest.raises(DrivineError, match="isn't a name Drivine makes"):
        BACKEND.nearest(
            DOC,
            NearestSearch(
                "Doc", "embedding", "COSINE", 5, dimensions=3, index=VectorIndexFound(3, "drivine_v2_x; DROP TABLE t")
            ),
        )
    with pytest.raises(DrivineError, match="needs the size of the vector searched for"):
        BACKEND.nearest(DOC, NearestSearch("Doc", "embedding", "COSINE", 5))


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        ({"sql": "SELECT 1", "vector": "_v", "behind": "SELECT 1"}, "catch-up without its check, or one alone"),
        ({"sql": "SELECT 1", "vector": "_v", "catchUp": ["DELETE FROM t"]}, "catch-up without its check, or one alone"),
        ({"sql": "SELECT 1"}, "gave no statement"),
        ({"error": "unreadable"}, "The vector search can't be asked of the shared module: unreadable"),
        ({"refusal": "No."}, "No."),
    ],
    ids=["a check alone", "a catch-up alone", "no vector's name", "an error", "a refusal"],
)
def test_a_plan_the_module_gives_wrong_or_refuses_is_a_drivine_error(
    monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any], message: str
):
    monkeypatch.setattr(shared_compiler, "_compile", lambda _: json.dumps(answer))
    with pytest.raises(DrivineError, match=message):
        vector_search("SQLITE", "drivine", ["Doc"], "embedding", "COSINE", 3, 5)
