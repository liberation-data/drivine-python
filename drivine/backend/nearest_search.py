from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from drivine.backend.graph_statement import GraphStatement
from drivine.cypher.shared_compiler import VectorIndexFound
from drivine.schema.vector_index_spec import SimilarityFunction


@dataclass(frozen=True)
class NearestSearch:
    """A vector search, as the backend writes it."""

    label: str
    """The label whose vector index is searched: the fragment's first, or a partition's."""
    property: str
    similarity: SimilarityFunction
    k: int
    """How many the index is asked for. Written into the statement: an engine takes only an integer."""
    where: str | None = None
    threshold: bool = False
    """Whether the hits are held to `$_threshold`."""
    limit: int | None = None
    """How many are kept after the filter, if any are trimmed."""
    depth: Mapping[str, int] = field(default_factory=lambda: {})
    table: str | None = None
    """
    The table an index made for the search is over, where the store keeps one (see `vector_index_table`). On Postgres,
    whose index is over the node table, the size of the embeddings the index holds.
    """
    dimensions: int | None = None
    """The size of the vector searched for: a store that measures only embeddings of one size reads only those."""
    partition_label: str | None = None
    """The partition's label where the search is of a partition's index (then also `label`), else None."""
    index: VectorIndexFound | None = None
    """
    On SQLite, what the catalog records of the index (see `vector_index`): the size it was made for, and its side table
    of packed embeddings where it has one, which the search reads (liberation-data/drivine-cypher-spec#834).
    """


@dataclass(frozen=True)
class VectorIndexLookup:
    """The statement that finds what a store's catalog records of a vector index, and what its rows say of it."""

    statement: GraphStatement
    found: Callable[[Sequence[Any]], VectorIndexFound | None]
