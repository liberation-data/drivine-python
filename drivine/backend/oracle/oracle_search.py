from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from drivine.backend.graph_statement import GraphStatement
from drivine.backend.matching_search import MatchingSearch, searched_labels
from drivine.backend.nearest_search import NearestSearch, planned
from drivine.backend.oracle.oracle_fragments import called, hinted
from drivine.backend.oracle.oracle_graph import OracleGraph, has_labels, node_document
from drivine.backend.oracle.oracle_views import OracleViews
from drivine.backend.sql.fragments import FRAGMENT_ROOT_ROW, same_key
from drivine.cypher.shared_compiler import VectorIndexFound, full_text_search
from drivine.model.graph_view_model import GraphViewModel
from drivine.model.target_model import TargetModel


class OracleSearch:
    """
    Vector and full-text search on Oracle, each as one statement returning `{value, score}` for each hit, best first,
    as the graph engines do: the index's candidates first, then the filters (threshold, `where`, a view's
    requirements), then the trim.

    Each goes through the index made for it (a table beside the nodes, see the Oracle schema grammar) where there is
    one, and otherwise reads every node of the label. A vector search goes through an index made for embeddings of the
    vector's size only, and without one measures only the embeddings of that size: Oracle refuses to measure two sizes
    against each other. It scores on Neo4j's scale ((1 + cos) / 2 for cosine, 1 / (1 + d²) for euclidean): approximate
    through the index, exact without. A full-text search's candidates are the shared module's (`full_text_search`), its
    query the core of Lucene's syntax: Oracle Text scores through the index, each property's score added, and sees only
    what has been committed; without one, each term is counted as a whole word and the counts scored by BM25, as Neo4j's
    index scores them. Either is scaled by the best hit. A hit's row is the root's of a read of the query DSL, `n_`,
    which its `where` reads: a vector search's candidates are node rows already, and a full-text search's are joined
    back by the keys Oracle keeps (`same_key`); each with the hints the DSL's fragments in it ask for (see
    oracle_fragments).
    """

    def __init__(self, graph: OracleGraph, casing_stored: bool = True) -> None:
        """`casing_stored` false writes its views' fragments with the casing written out (see OracleBackend)."""
        self.graph = graph
        self.casing_stored = casing_stored

    def nearest(self, target: TargetModel, search: NearestSearch) -> GraphStatement:
        """
        The search, as the shared module plans it (its `vector` request; drivine4j asks it on SQLite alone): its
        candidates, each a node row and its score, nearest first, filtered and trimmed here. Where the catalog records
        an index made for embeddings of the vector's size (`search.table`), the module reads the index's table, which it
        names as it made it, approximately; any other searches every node of the label holding an embedding of the
        vector's size, so a node of another size is left out (ORA-51808), as the other stores leave it out.
        """
        made = VectorIndexFound(dimensions=search.dimensions) if search.table is not None else None
        plan = planned("ORACLE", self.graph.name, target, replace(search, index=made))
        statement = self._ranked(
            target, plan.statement, search.where, search.threshold, search.limit, search.depth, plan.parameters
        )
        return replace(statement, vector_parameter=plan.vector)

    def matching(self, target: TargetModel, search: MatchingSearch) -> GraphStatement:
        ranked = full_text_search(
            "ORACLE",
            self.graph.name,
            searched_labels(target, search.label),
            search.properties,
            search.text,
            search.index,
        )
        return self._scored(
            target, ranked.statement, search.where, search.threshold, search.limit, search.depth, ranked.parameters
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
        views = OracleViews(self.graph, depth, self.casing_stored)
        row = FRAGMENT_ROOT_ROW
        filters = [
            *(views.requirements(target, row) if isinstance(target, GraphViewModel) else []),
            *([f"{row}.score >= $_threshold"] if threshold else []),
            *([f"({where})"] if where else []),
        ]
        value = views.document(target, row) if isinstance(target, GraphViewModel) else node_document(row)
        text, calls = called(
            hinted(
                "\n".join(
                    [
                        f"SELECT JSON_OBJECT('value' VALUE {value}, 'score' VALUE {row}.score RETURNING JSON) "
                        'AS "result"',
                        f"FROM ({candidates}) {row}",
                        *([f"WHERE {' AND '.join(filters)}"] if filters else []),
                        f"ORDER BY {row}.score DESC, {row}.nid",
                        *([f"FETCH FIRST {limit} ROWS ONLY"] if limit is not None else []),
                    ]
                ),
                views.fragments.hints,
            ),
            self.graph.name,
            views.fragments,
        )
        return GraphStatement(text, {**bindings, **views.fragments.parameters}, calls=calls)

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
        views = OracleViews(self.graph, depth, self.casing_stored)
        row = FRAGMENT_ROOT_ROW
        filters = [
            has_labels(row, root.labels),
            *(["s.score >= $_threshold"] if threshold else []),
            *([f"({where})"] if where else []),
            *(views.requirements(target, row) if isinstance(target, GraphViewModel) else []),
        ]
        value = views.document(target, row) if isinstance(target, GraphViewModel) else node_document(row)
        text, calls = called(
            hinted(
                "\n".join(
                    [
                        f"SELECT JSON_OBJECT('value' VALUE {value}, 'score' VALUE s.score RETURNING JSON) "
                        'AS "result"',
                        f"FROM ({candidates}) s JOIN {self.graph.nodes} {row} ON {same_key(f'{row}.nid', 's.nid')}",
                        f"WHERE {' AND '.join(filters)}",
                        "ORDER BY s.score DESC",
                        *([f"FETCH FIRST {limit} ROWS ONLY"] if limit is not None else []),
                    ]
                ),
                views.fragments.hints,
            ),
            self.graph.name,
            views.fragments,
        )
        return GraphStatement(text, {**(bindings or {}), **views.fragments.parameters}, calls=calls)
