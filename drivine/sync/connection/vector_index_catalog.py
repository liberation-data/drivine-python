# Written by scripts/unasync.py from drivine/connection/vector_index_catalog.py:
# change that, and run the script again.
from __future__ import annotations

from typing import Any

from drivine.backend.sql import vector_index_records
from drivine.cypher.shared_compiler import SharedStore, VectorIndexEntry
from drivine.query.query_specification import QuerySpecification
from drivine.sync.connection.connection import Connection


def vector_indexes(
    connection: Connection, store: SharedStore, graph: str, spec: QuerySpecification[Any]
) -> tuple[VectorIndexEntry, ...]:
    """
    The vector indexes of the graph `graph` a Cypher statement on a SQL store is compiled knowing, read on `connection`
    as its catalog records them (see vector_index_records): only for a statement that may call
    `db.index.vector.queryNodes`, so no other pays a read, and none where the graph has no catalog yet. Read again for
    each such statement, never kept, as which indexes there are decides what the statement means. The reads are SQL,
    so they read no catalog themselves.
    """
    statement = spec.statement
    if statement is None or statement.language != "CYPHER" or not vector_index_records.searches_vectors(statement.text):
        return ()
    if not vector_index_records.made(
        connection.query(QuerySpecification[Any](vector_index_records.catalog_made(store, graph)))
    ):
        return ()
    rows = connection.query(QuerySpecification[Any](vector_index_records.records(store, graph)))
    return vector_index_records.entries(rows, graph)
