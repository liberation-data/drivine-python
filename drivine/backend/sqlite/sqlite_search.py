from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from drivine.backend.graph_statement import FullTextCatchUp, GraphStatement
from drivine.backend.matching_search import MatchingSearch, searched_labels
from drivine.backend.nearest_search import NearestSearch
from drivine.backend.sql.fragments import FRAGMENT_ROOT_ROW as ROW
from drivine.backend.sqlite.sqlite_graph import (
    JSON_ROWS,
    SqliteGraph,
    column,
    has_labels,
    json_type,
    node_document,
    path,
)
from drivine.backend.sqlite.sqlite_views import SqliteViews
from drivine.cypher.shared_compiler import VectorIndexFound, VectorSearchPlan, full_text_search, vector_search
from drivine.drivine_error import DrivineError
from drivine.model.graph_view_model import GraphViewModel
from drivine.model.target_model import TargetModel


class SqliteSearch:
    """
    Vector and full-text search on SQLite, each as one statement returning `{value, score}` for each hit, best first,
    as the graph engines do: the candidates first, then the filters (threshold, `where`, a view's requirements), then
    the trim. drivine4j's search: SQLite has no vector index, so a vector search measures every node it may find. A
    full-text index is an FTS5 table of its label's nodes' words (liberation-data/drivine-cypher-spec#834), which a
    search reads where the shared module plans it to, caught up first (see `matching`); one made by an earlier version
    is a record alone, and a search of it measures every node of the label.

    A vector search scores each node of the label that holds an embedding of the vector's size, by the function Drivine
    registers (see sqlite_functions), on Neo4j's scale: (1 + cos) / 2 for cosine, 1 / (1 + d²) for euclidean. A
    full-text search's candidates are the shared module's (`full_text_search`): the core of Lucene's syntax, each term
    counted as a whole word by `drivine_regexp_count` (see sqlite_patterns), as on Postgres and Oracle, its text lowered
    by `drivine_lower`, and scored by BM25 as Neo4j's index scores it, by `drivine_math`, then scaled by the best hit.

    A hit's row is the root's of a read of the query DSL, `n_`, which its `where` reads.
    """

    def __init__(self, graph: SqliteGraph) -> None:
        self.graph = graph

    def nearest(self, target: TargetModel, search: NearestSearch) -> GraphStatement:
        """
        The search, as the shared module plans it (its `vector` request): its candidates, each a node row and its score,
        nearest first, filtered and trimmed here. Where the index's record names its side table of packed embeddings
        (`search.index`), the statement reads it, and carries the plan's catch-up, which the connection runs first, and
        the same search planned through each node's JSON, which it runs where the catch-up can't write (see
        FullTextCatchUp, liberation-data/drivine-cypher-spec#834).
        """
        planned = self.nearest_plan(target, search)
        statement = self._ranked(
            target,
            planned.statement,
            search.where,
            search.threshold,
            search.limit,
            search.depth,
            planned.parameters,
        )
        statement = replace(statement, vector_parameter=planned.vector)
        if planned.behind is None:
            return statement
        index = search.index
        without = replace(search, index=VectorIndexFound(index.dimensions) if index is not None else None)

        def through_json() -> GraphStatement:
            # The query vector is bound once, under the name of the plan run first.
            replanned = self.nearest(target, without)
            if replanned.vector_parameter != planned.vector:
                raise DrivineError("The vector search through each node's JSON binds its vector under another name.")
            return replanned

        return replace(statement, catch_up=FullTextCatchUp(planned.behind, planned.catch_up, through_json))

    def nearest_plan(self, target: TargetModel, search: NearestSearch) -> VectorSearchPlan:
        """The module's plan of the search's candidates: see `nearest`."""
        root = target.root if isinstance(target, GraphViewModel) else target
        if search.dimensions is None:
            raise DrivineError("A vector search on SQLite needs the size of the vector searched for.")
        return vector_search(
            "SQLITE",
            self.graph.name,
            root.labels,
            search.property,
            search.similarity,
            search.dimensions,
            search.limit if search.limit is not None else search.k,
            search.k if search.limit is not None else None,
            search.partition_label,
            search.index,
        )

    def matching(self, target: TargetModel, search: MatchingSearch) -> GraphStatement:
        """
        The search, as the shared module plans it over the index the catalog records (`search.index`). Where the plan
        reads the index's FTS5 table, the statement carries the plan's catch-up, which the connection runs first, and
        the same search planned without the table, which it runs where the catch-up can't write (see FullTextCatchUp).
        """
        ranked = full_text_search(
            "SQLITE",
            self.graph.name,
            searched_labels(target, search.label),
            search.properties,
            search.text,
            search.index,
        )
        statement = self._scored(
            target, ranked.statement, search.where, search.threshold, search.limit, search.depth, ranked.parameters
        )
        if ranked.behind is None:
            return statement
        # Planned again only where it is run, as a catch-up that can't write is rare.
        return replace(
            statement,
            catch_up=FullTextCatchUp(
                ranked.behind, ranked.catch_up, lambda: self.matching(target, replace(search, index=None))
            ),
        )

    def _scored(
        self,
        target: TargetModel,
        candidates: str,
        where: str | None,
        threshold: bool,
        limit: int | None,
        depth: Mapping[str, int],
        bindings: Mapping[str, Any] | None = None,
    ) -> GraphStatement:
        root = target.root if isinstance(target, GraphViewModel) else target
        views = SqliteViews(self.graph, depth)
        filters = [
            has_labels(ROW, root.labels),
            *(["s.score >= $_threshold"] if threshold else []),
            *([f"({where})"] if where else []),
            *(views.requirements(target, ROW) if isinstance(target, GraphViewModel) else []),
        ]
        value = views.document(target, ROW) if isinstance(target, GraphViewModel) else node_document(ROW)
        return GraphStatement(
            "\n".join(
                [
                    JSON_ROWS,
                    f"SELECT json_object('value', json({value}), 'score', s.score) AS \"result\"",
                    f"FROM ({candidates}) s JOIN {self.graph.nodes} {ROW} ON {ROW}.nid = s.nid",
                    f"WHERE {' AND '.join(filters)}",
                    f"ORDER BY s.score DESC, {ROW}.nid",
                    *([f"LIMIT {limit}"] if limit is not None else []),
                ]
            ),
            {**(bindings or {}), **views.fragments.parameters},
        )

    def _ranked(
        self,
        target: TargetModel,
        candidates: str,
        where: str | None,
        threshold: bool,
        limit: int | None,
        depth: Mapping[str, int],
        bindings: Mapping[str, Any],
    ) -> GraphStatement:
        """
        The hits of candidates that are node rows already, `nid`, `labels`, `props`, `stamp` and `score`, as the
        module's vector search gives them: read as the root's row, `n_`, without the node table again.
        """
        views = SqliteViews(self.graph, depth)
        filters = [
            *(views.requirements(target, ROW) if isinstance(target, GraphViewModel) else []),
            *([f"{ROW}.score >= $_threshold"] if threshold else []),
            *([f"({where})"] if where else []),
        ]
        value = views.document(target, ROW) if isinstance(target, GraphViewModel) else node_document(ROW)
        return GraphStatement(
            "\n".join(
                [
                    JSON_ROWS,
                    f"SELECT json_object('value', json({value}), 'score', {ROW}.score) AS \"result\"",
                    f"FROM ({candidates}) {ROW}",
                    *([f"WHERE {' AND '.join(filters)}"] if filters else []),
                    f"ORDER BY {ROW}.score DESC, {ROW}.nid",
                    *([f"LIMIT {limit}"] if limit is not None else []),
                ]
            ),
            {**bindings, **views.fragments.parameters},
        )


def holds(alias: str, property: str, dimensions: int | None) -> str:
    """
    Whether the row `alias` holds an embedding under the property, of `dimensions` when given: a search by a vector
    measures only those of its size, as an embedding of another size is no point in the same space.
    """
    array = f"{json_type(alias, property)} = 'array'"
    if dimensions is None:
        return array
    return f"{array} AND json_array_length({column(alias, 'props')}, {path(property)}) = {dimensions}"
