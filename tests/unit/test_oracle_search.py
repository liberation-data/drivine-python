"""What Oracle's vector search measures by a vector of a given size: Oracle refuses to measure two sizes (ORA-51808)."""

from typing import Annotated

import pytest

from drivine import DrivineError, ModelRegistry, NodeFragment, NodeId, VectorIndex
from drivine.backend.nearest_search import NearestSearch
from drivine.backend.oracle.oracle_backend import OracleBackend
from drivine.backend.oracle.oracle_graph import OracleGraph


class SizedNote(NodeFragment, labels=["SizedNote"]):
    id: Annotated[str, NodeId()]
    embedding: Annotated[list[float] | None, VectorIndex(dimensions=3)] = None


EMBEDDING = "TO_VECTOR(JSON_QUERY(c.props, '$.embedding' RETURNING CLOB))"

backend = OracleBackend(OracleGraph())
note = ModelRegistry().fragment(SizedNote)


def test_measures_only_the_embeddings_of_the_vectors_size_which_oracle_refuses_to_measure_against_another():
    sql = backend.nearest(note, NearestSearch("SizedNote", "embedding", "COSINE", 5, dimensions=3)).text
    assert f"VECTOR_DIMENSION_COUNT({EMBEDDING}) = 3" in sql
    # The module plans a search for the size of the vector searched for, which load_nearest always gives.
    with pytest.raises(DrivineError, match="needs the size of the vector searched for"):
        backend.nearest(note, NearestSearch("SizedNote", "embedding", "COSINE", 5))


def test_reads_the_index_table_the_module_names_where_the_catalog_records_one_of_the_vectors_size():
    search = NearestSearch("SizedNote", "embedding", "EUCLIDEAN", 20, limit=5, table="any", dimensions=3)
    statement = backend.nearest(note, search)
    assert "FROM drivine_v2_SizedNoteembedding_" in statement.text
    assert "FETCH APPROX FIRST $_cy_vec2 ROWS ONLY" in statement.text
    assert EMBEDDING not in statement.text
    # The vector is bound under the plan's name, and how many the index is asked for is the plan's too.
    assert statement.vector_parameter == "_cy_vec1"
    assert statement.bindings["_cy_vec2"] == 20
    assert "FETCH FIRST 5 ROWS ONLY" in statement.text


def test_measures_every_node_where_no_index_of_the_vectors_size_is_recorded():
    statement = backend.nearest(note, NearestSearch("SizedNote", "embedding", "COSINE", 5, dimensions=3))
    assert "drivine_v2_" not in statement.text
    assert "FETCH FIRST $_cy_vec2 ROWS ONLY" in statement.text
    assert statement.bindings["_cy_vec2"] == 5


def test_searches_the_graphs_own_property_graph_tables_and_a_partitions_index():
    graph = OracleGraph("other")
    other = OracleBackend(graph)
    exact = other.nearest(note, NearestSearch("Hot", "embedding", "COSINE", 5, dimensions=3, partition_label="Hot"))
    # The SQL property graph the store's DDL names after the graph, holding only the partition's nodes.
    assert "FROM GRAPH_TABLE (other\n" in exact.text
    assert """',"Hot","') > 0""" in exact.text
    assert "JOIN other_node n_" not in exact.text
    assert exact.text.endswith(") n_\nORDER BY n_.score DESC, n_.nid")
    indexed = other.nearest(
        note, NearestSearch("Hot", "embedding", "COSINE", 5, table="any", dimensions=3, partition_label="Hot")
    )
    # The module names the partition's table as store layout 2 makes it, whatever the catalog recorded.
    assert "FROM other_v2_Hotembedding_" in indexed.text
    assert "JOIN other_node c ON c.nid = k.nid" in indexed.text


def test_looks_for_a_vector_index_made_for_embeddings_of_the_vectors_size_only():
    sized = backend.vector_index_table("SizedNote", "embedding", 3)
    assert sized.text.endswith(" AND JSON_VALUE(details, '$.dimensions' RETURNING NUMBER) = $dimensions")
    assert sized.bindings["dimensions"] == 3
    # A vector index looked for without a size is any made.
    unsized = backend.vector_index_table("SizedNote", "embedding")
    assert "dimensions" not in unsized.text
    assert "dimensions" not in unsized.bindings
