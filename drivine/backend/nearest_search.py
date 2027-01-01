from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from drivine.backend.graph_statement import GraphStatement
from drivine.backend.matching_search import INDEX_LIMIT_CEILING
from drivine.cypher.shared_compiler import SearchStore, VectorIndexFound, VectorSearchPlan, vector_search
from drivine.drivine_error import DrivineError
from drivine.model.graph_view_model import GraphViewModel
from drivine.model.target_model import TargetModel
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
    whose index is over the node table, the size of the embeddings the index holds. On Oracle only its presence is
    read: the module names the table it searches, as layout 2 names it.
    """
    dimensions: int | None = None
    """The size of the vector searched for: a store that measures only embeddings of one size reads only those."""
    partition_label: str | None = None
    """The partition's label where the search is of a partition's index (then also `label`), else None."""
    index: VectorIndexFound | None = None
    """
    On SQLite, what the catalog records of the index (see `vector_index`): the size it was made for, and its side table
    of packed embeddings where it has one, which the search reads (liberation-data/drivine-cypher-spec#834). On
    Postgres the search gives the module the size `table` holds instead, and on Oracle the vector's size where `table`
    is found.
    """


@dataclass(frozen=True)
class VectorIndexLookup:
    """The statement that finds what a store's catalog records of a vector index, and what its rows say of it."""

    statement: GraphStatement
    found: Callable[[Sequence[Any]], VectorIndexFound | None]


def planned(store: SearchStore, graph: str, target: TargetModel, search: NearestSearch) -> VectorSearchPlan:
    """
    The shared module's plan of the search's candidates on a SQL store, its `vector` request: each node row of the
    root's labels and its score, nearest first, which the store's search filters and trims (as drivine4j's SQLite
    search asks it, `SqlViewSelect.nearestPlan`). The module takes a Java int, so a larger top_k or search_k, which a
    store's own LIMIT took, asks it for the most it can.
    """
    root = target.root if isinstance(target, GraphViewModel) else target
    if search.dimensions is None:
        raise DrivineError(f"A vector search on {store.title()} needs the size of the vector searched for.")
    return vector_search(
        store,
        graph,
        root.labels,
        search.property,
        search.similarity,
        search.dimensions,
        min(search.limit if search.limit is not None else search.k, INDEX_LIMIT_CEILING),
        min(search.k, INDEX_LIMIT_CEILING) if search.limit is not None else None,
        search.partition_label,
        search.index,
    )
