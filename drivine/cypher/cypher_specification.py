from __future__ import annotations

import copy
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Literal, TypeVar

from drivine.cypher.shared_compiler import VectorIndexEntry, compile_cypher, drained
from drivine.cypher.sql.compiled_cypher import CompiledCypher
from drivine.drivine_error import DrivineError
from drivine.query.query_specification import QuerySpecification
from drivine.query.statement import Statement

T = TypeVar("T")

RESULT = "result"
"""The one column of the rows a compiled statement gives, as the shared compiler names it (see shared_compiler)."""


def cypher_compiled(
    spec: QuerySpecification[T],
    store: Literal["POSTGRES", "ORACLE", "SQLITE"],
    graph: str,
    nulls_equal_stored: bool = True,
    era_stored: bool = True,
    indexed_properties: Iterable[tuple[str, str]] = (),
    temporal_arithmetic_stored: bool = True,
    fail_stored: bool = False,
    list_text_stored: bool = False,
    vector_indexes: Sequence[VectorIndexEntry] = (),
    casing_stored: bool = True,
) -> tuple[QuerySpecification[T], CompiledCypher | None]:
    """
    The specification, with a Cypher statement compiled to the store's SQL over the graph's tables by the shared
    compiler (see shared_compiler), so a statement written for a graph engine runs here and gives the same rows;
    anything else as it is. Then the compiled statement, where it was compiled, whose `setup` readies it, each run first
    with no parameters (see CompiledCypher). On Oracle `nulls_equal_stored`, `era_stored` and
    `temporal_arithmetic_stored` say whether it may call the functions the graph is made with, its stored
    `nulls_equal` and `text_float`, `era`, and `temporal_arith` and `list_text`, and `casing_stored` its functions of
    casing, `lower`, `lower_short`, `upper` and `upper_short`: the compiler says which it calls; and
    `indexed_properties` are the labelled indexes a key equality may be read through. On Postgres and Oracle
    `fail_stored` says whether a refusal as a row reaches it calls the graph's `<graph>_fail`, and on Postgres
    `list_text_stored` whether `toString()` of a list calls its `<graph>_list_text` (see compile_cypher). On every SQL
    store `vector_indexes` are the graph's vector indexes, which `db.index.vector.queryNodes` finds by name (see
    vector_index_records).
    """
    statement = spec.statement
    if statement is None or statement.language != "CYPHER":
        return spec, None
    if not isinstance(spec.parameters, Mapping) and spec.parameters:
        raise DrivineError("A Cypher statement takes named parameters ($name), not a list of them.", spec)
    parameters: Mapping[str, Any] = spec.parameters if isinstance(spec.parameters, Mapping) else {}
    try:
        compiled = compile_cypher(
            statement.text,
            drained(parameters),
            store,
            graph,
            nulls_equal_stored,
            era_stored,
            indexed_properties,
            temporal_arithmetic_stored=temporal_arithmetic_stored,
            fail_stored=fail_stored,
            list_text_stored=list_text_stored,
            vector_indexes=vector_indexes,
            casing_stored=casing_stored,
        )
    except DrivineError as error:
        if error.spec is None:
            raise DrivineError(str(error), spec) from error
        raise
    sql = copy.copy(spec)
    sql.statement = Statement(compiled.sql, "SQL")
    sql.parameters = compiled.parameters
    return sql, compiled
