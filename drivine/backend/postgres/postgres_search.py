from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from drivine.backend.graph_statement import GraphStatement
from drivine.backend.matching_search import MatchingSearch, searched_labels
from drivine.backend.nearest_search import NearestSearch, planned
from drivine.backend.postgres.postgres_graph import PostgresGraph, has_labels, json_value, node_document, text_of
from drivine.backend.postgres.postgres_views import PostgresViews
from drivine.backend.sql.fragments import FRAGMENT_ROOT_ROW as ROW
from drivine.cypher.shared_compiler import VectorIndexFound, full_text_search
from drivine.model.graph_view_model import GraphViewModel
from drivine.model.target_model import TargetModel


class PostgresSearch:
    """
    Vector and full-text search on Postgres, each as one statement returning `{value, score}` for each hit, best first,
    as the graph engines do: the candidates first, then the filters (threshold, `where`, a view's requirements), then
    the trim. drivine4j's statements: what one library's index serves, the other's search reads through it.

    A vector search is pgvector's: exact over every node of the label that holds an embedding of the vector's size, or
    approximate through the label's HNSW index, which holds the embeddings of its size (see the Postgres schema
    grammar). It scores on Neo4j's scale: (1 + cos) / 2 for cosine, 1 / (1 + d²) for euclidean. A full-text search's
    candidates are the shared module's (`full_text_search`): the core of Lucene's syntax, each term counted as a whole
    word as Oracle counts one without Oracle Text, scored by BM25 as Neo4j's index scores it, then scaled by the best
    hit; the trigram index of a full-text index narrows them first to the nodes whose text holds a scoring term's words,
    which changes no score.

    A hit's row is the root's of a read of the query DSL, `n_`, which its `where` reads.
    """

    def __init__(self, graph: PostgresGraph) -> None:
        self.graph = graph

    def nearest(self, target: TargetModel, search: NearestSearch) -> GraphStatement:
        """
        The search, as the shared module plans it (its `vector` request; drivine4j asks it on SQLite alone): its
        candidates, each a node row and its score, nearest first, filtered and trimmed here. Where a vector index was
        made (`search.table`, the size of the embeddings it holds), the module reads the embeddings as the index does,
        so a search of a vector of that size is answered by it; any other searches every node of the label holding an
        embedding of the vector's size, which pgvector measures alone.
        """
        made = VectorIndexFound(dimensions=int(search.table)) if search.table is not None else None
        plan = planned("POSTGRES", self.graph.name, target, replace(search, index=made))
        statement = self._ranked(
            target, plan.statement, search.where, search.threshold, search.limit, search.depth, plan.parameters
        )
        return replace(statement, vector_parameter=plan.vector)

    def matching(self, target: TargetModel, search: MatchingSearch) -> GraphStatement:
        ranked = full_text_search(
            "POSTGRES",
            self.graph.name,
            searched_labels(target, search.label),
            search.properties,
            search.text,
            search.index,
        )
        return self._scored(
            target, ranked.statement, search.where, search.threshold, search.limit, search.depth, ranked.parameters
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
        views = PostgresViews(self.graph, depth)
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
                    f"SELECT jsonb_build_object('value', {value}, 'score', s.score) AS \"result\"",
                    f"FROM ({candidates}) s JOIN {self.graph.nodes} {ROW} ON {ROW}.nid = s.nid",
                    f"WHERE {' AND '.join(filters)}",
                    f"ORDER BY s.score DESC, {ROW}.nid",
                    *([f"FETCH FIRST {limit} ROWS ONLY"] if limit is not None else []),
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
        module's vector search gives them, of the root's labels: read as the root's row, `n_`, without the node table
        again (see SqliteSearch._ranked).
        """
        views = PostgresViews(self.graph, depth)
        filters = [
            *(views.requirements(target, ROW) if isinstance(target, GraphViewModel) else []),
            *([f"{ROW}.score >= $_threshold"] if threshold else []),
            *([f"({where})"] if where else []),
        ]
        value = views.document(target, ROW) if isinstance(target, GraphViewModel) else node_document(ROW)
        return GraphStatement(
            "\n".join(
                [
                    f"SELECT jsonb_build_object('value', {value}, 'score', {ROW}.score) AS \"result\"",
                    f"FROM ({candidates}) {ROW}",
                    *([f"WHERE {' AND '.join(filters)}"] if filters else []),
                    f"ORDER BY {ROW}.score DESC, {ROW}.nid",
                    *([f"FETCH FIRST {limit} ROWS ONLY"] if limit is not None else []),
                ]
            ),
            {**bindings, **views.fragments.parameters},
        )


def embedding(alias: str, property: str, dimensions: int | None = None) -> str:
    """
    The embedding stored under the property of the row `alias` as a pgvector `vector`: the JSON array's text, which is
    the text pgvector reads a vector from. Of `dimensions` when given, as an index over it is made, so a statement that
    reads it so is answered by the index.
    """
    return f"CAST(CAST({json_value(alias, property)} AS text) AS vector{f'({dimensions})' if dimensions else ''})"


def holds(alias: str, property: str, dimensions: int | None = None) -> str:
    """
    Whether the row `alias` holds an embedding under the property, of `dimensions` where given: a search measures only
    those, as pgvector refuses to measure vectors of two sizes, and a vector index holds only those.
    """
    value = json_value(alias, property)
    sized = f" AND jsonb_array_length({value}) = {dimensions}" if dimensions else ""
    return f"jsonb_typeof({value}) = 'array'{sized}"


def searched_text(alias: str, properties: Sequence[str]) -> str:
    """
    The text a full-text search reads of the row `alias`, as the shared module's search writes it: its properties, each
    as text, a space between them, in lower case. The expression of a full-text index's trigram index (with an empty
    alias), so the search's narrowing by it is answered by the index.
    """
    return f"lower({joined_text(alias, properties)})"


def joined_text(alias: str, properties: Sequence[str]) -> str:
    """`searched_text` before it is lowered: what a full-text search measures a text's length by (drivine4j#604)."""
    return " || ' ' || ".join(f"COALESCE({text_of(alias, it)}, '')" for it in properties)
