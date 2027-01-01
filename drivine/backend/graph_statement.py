from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from drivine.query.query_specification import QuerySpecification


@dataclass(frozen=True)
class StoredFunctionCalls:
    """
    The stored functions of the Oracle graph `graph` a statement calls, as the shared module's fragments in it say
    (`Fragments.calls_stored_nulls_equal`, `calls_stored_era`, `calls_stored_temporal_arithmetic`): the connection makes
    sure the session may call them before it runs the statement (see OracleConnection). `casing`, the functions of
    casing (`Fragments.calls_stored_casing`), is never refused: the object manager compiles the fragments again with
    the casing written out where the session may not call them (drivine-cypher-spec#919).
    """

    graph: str
    nulls_equal: bool = False
    era: bool = False
    temporal_arithmetic: bool = False
    casing: bool = False


@dataclass(frozen=True)
class FullTextCatchUp:
    """
    How a SQLite search that reads its index's table, a full-text index's FTS5 table or a vector index's side table of
    packed embeddings, brings the table up to date first, as the shared module plans it
    (liberation-data/drivine-cypher-spec#834, SearchPlan, VectorSearchPlan): the connection runs `behind`, a read, and
    only where it gives 1 runs `statements`, then the search, all three in one snapshot of the file. Where `statements`
    can't write, on a file the connection can't write, one another connection keeps locked, or one written since the
    snapshot began, it runs `without()` in their place, in the same snapshot: the same search planned with no such
    table, which reads no part of the index, slower and never stale (see SqliteSession.searched). A vector search has no
    `without`: it is run as it is, as it reads each node the queue holds from its JSON beside the table, so it is right
    however far behind the table is.
    """

    behind: str
    statements: tuple[str, ...]
    without: Callable[[], GraphStatement] | None = field(default=None, compare=False)


@dataclass(frozen=True)
class GraphStatement:
    """
    A statement a backend generated, and the parameters it binds.
    """

    text: str
    bindings: Mapping[str, Any] = field(default_factory=lambda: {})
    calls: StoredFunctionCalls | None = field(default=None, kw_only=True)
    """The stored functions it calls, on Oracle, where it calls any."""
    catch_up: FullTextCatchUp | None = field(default=None, kw_only=True)
    """
    What a SQLite search runs first to catch its index's table up, where it reads one: a full-text index's FTS5 table,
    or a vector index's side table of packed embeddings.
    """
    vector_parameter: str = field(default="_vector", kw_only=True)
    """
    What a vector search binds its query vector under: `_vector`, or on a SQL store the name the module's plan gives
    it.
    """
    casing_inline: str | None = field(default=None, kw_only=True)
    """
    The statement as written for a session that may not call the Oracle graph's functions of casing, which `text`
    calls: a write block that lowers a copy by `<graph>_lower`, written again with the lowering written out
    (drivine-cypher-spec#919). The connection runs the one its session may (see OracleConnection). None where `text`
    calls none.
    """

    raises_floor: bool = field(default=False, kw_only=True)
    """
    Whether it saves, on SQLite, a value that holds a moment in a time zone by name, so the connection raises the
    store's write floor first (see QuerySpecification.raises_floor).
    """

    def spec(self, more: Mapping[str, Any] | None = None) -> QuerySpecification[Any]:
        spec = QuerySpecification[Any](self.text).bind({**self.bindings, **(more or {})})
        # A backend's statement reads the store's own JSON, which is in the store layout.
        spec.store_layout = True
        spec.stored_functions = self.calls
        spec.full_text_catch_up = self.catch_up
        spec.casing_inline = self.casing_inline
        spec.raises_floor = self.raises_floor
        return spec
