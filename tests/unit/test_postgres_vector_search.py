"""
A nearest search on Postgres is the shared module's (liberation-data/drivine-python#683), as SQLite's is: the module's
candidates filtered and trimmed here, the query vector bound under the name the plan gives it, and the vector index
read where one was made for embeddings of the vector's size.
"""

from __future__ import annotations

import json
from typing import Annotated, Any

from drivine import ModelRegistry, NodeFragment, NodeId, VectorIndex
from drivine.backend.nearest_search import NearestSearch, planned
from drivine.backend.postgres.postgres_backend import PostgresBackend
from drivine.backend.postgres.postgres_graph import PostgresGraph
from drivine.cypher.shared_compiler import VectorIndexFound


class Doc(NodeFragment, labels=["Doc", "Kept"]):
    id: Annotated[str, NodeId()]
    embedding: Annotated[list[float] | None, VectorIndex(dimensions=3)] = None


DOC = ModelRegistry().fragment(Doc)
BACKEND = PostgresBackend(PostgresGraph())


def test_the_modules_candidates_are_filtered_and_trimmed_here_and_the_vector_is_bound_by_the_plans_name():
    widened = NearestSearch("Doc", "embedding", "COSINE", 20, "n_.nid > 0", True, 4, dimensions=3)
    plan = planned("POSTGRES", BACKEND.graph.name, DOC, widened)
    statement = BACKEND.nearest(DOC, widened)
    # The module's candidates are node rows already: read as the root's row, without the node table again.
    assert f"FROM ({plan.statement}) n_\n" in statement.text
    assert "n_.score >= $_threshold AND (n_.nid > 0)\n" in statement.text
    assert statement.text.endswith("ORDER BY n_.score DESC, n_.nid\nFETCH FIRST 4 ROWS ONLY")
    assert statement.vector_parameter == plan.vector
    assert statement.bindings == plan.parameters
    assert json.loads(plan.request)["vector"]["topK"] == 4
    assert json.loads(plan.request)["vector"]["searchK"] == 20


def test_reads_the_index_only_where_it_was_made_for_embeddings_of_the_vectors_size():
    def asked(index: VectorIndexFound | None) -> dict[str, Any]:
        search = NearestSearch("Doc", "embedding", "COSINE", 5, dimensions=3, index=index)
        return json.loads(planned("POSTGRES", "drivine", DOC, search).request)["vector"]

    assert asked(VectorIndexFound(dimensions=3))["index"] == {"dimensions": 3}
    assert "index" not in asked(None)
    sized = BACKEND.nearest(DOC, NearestSearch("Doc", "embedding", "COSINE", 5, table="3", dimensions=3)).text
    unsized = BACKEND.nearest(DOC, NearestSearch("Doc", "embedding", "COSINE", 5, table="4", dimensions=3)).text
    # Through the index, the embedding read as the index reads it; an index of another size is not asked.
    assert "AS vector(3)) <=>" in sized
    assert "AS vector(3)) <=>" not in unsized
    assert unsized == BACKEND.nearest(DOC, NearestSearch("Doc", "embedding", "COSINE", 5, dimensions=3)).text


def test_a_partitions_search_is_of_its_labels_nodes():
    search = NearestSearch("Tenant", "embedding", "COSINE", 5, dimensions=3, partition_label="Tenant")
    assert json.loads(planned("POSTGRES", "drivine", DOC, search).request)["vector"]["partitionLabel"] == "Tenant"
    assert """labels @> '["Tenant"]'""" in BACKEND.nearest(DOC, search).text


def test_a_vector_of_whole_numbers_is_bound_as_floats_which_pgvector_casts_from():
    # psycopg binds a list of small whole numbers as smallint[], which pgvector has no cast to `vector` from.
    statement = BACKEND.nearest(DOC, NearestSearch("Doc", "embedding", "COSINE", 5, dimensions=3))
    spec = statement.spec({statement.vector_parameter: [1, 0, 0]})
    bound = dict(spec.parameters)[statement.vector_parameter]  # pyright: ignore[reportArgumentType, reportCallIssue]
    assert bound == [1.0, 0.0, 0.0]
    assert all(isinstance(it, float) for it in bound)
