from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from drivine.backend.graph_statement import FullTextCatchUp, GraphStatement
from drivine.backend.matching_search import MatchingSearch, searched_labels
from drivine.backend.nearest_search import NearestSearch
from drivine.backend.sql.fragments import FRAGMENT_ROOT_ROW as ROW
from drivine.backend.sql.sql_graph import sql_text
from drivine.backend.sqlite.sqlite_graph import (
    JSON_ROWS,
    SIMILARITY,
    SqliteGraph,
    column,
    has_labels,
    json_type,
    json_value,
    node_document,
    path,
)
from drivine.backend.sqlite.sqlite_views import SqliteViews
from drivine.cypher.shared_compiler import full_text_search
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
        score = f"{SIMILARITY}({json_value('c', search.property)}, $_vector, {sql_text(search.similarity)})"
        candidates = (
            f"SELECT k.nid, k.score FROM (SELECT c.nid, {score} AS score FROM {self.graph.nodes} c WHERE "
            f"{has_labels('c', [search.label])} AND {holds('c', search.property, search.dimensions)}) k "
            f"WHERE k.score IS NOT NULL ORDER BY k.score DESC, k.nid LIMIT {search.k}"
        )
        return self._scored(target, candidates, search.where, search.threshold, search.limit, search.depth)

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


def holds(alias: str, property: str, dimensions: int | None) -> str:
    """
    Whether the row `alias` holds an embedding under the property, of `dimensions` when given: a search by a vector
    measures only those of its size, as an embedding of another size is no point in the same space.
    """
    array = f"{json_type(alias, property)} = 'array'"
    if dimensions is None:
        return array
    return f"{array} AND json_array_length({column(alias, 'props')}, {path(property)}) = {dimensions}"
