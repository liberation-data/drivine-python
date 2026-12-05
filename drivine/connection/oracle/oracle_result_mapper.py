from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, cast

from drivine.backend.sql import value_layout
from drivine.mapper.graph_result_mapper import GraphResultMapper
from drivine.query.query_specification import QuerySpecification

_JSON_SUFFIX = ":json"

ROWS_AS_TEXT = "rows:json"
"""The one column of a compiled write's one row: its rows, a JSON list of extended JSON (`oracleRowsAsText`)."""


class OracleResultMapper:
    """
    Rows as Oracle gives them, keyed by column name, through the specification's post-processors. A row of one column
    is that column's value, as a record of one column is on the graph engines.

    A column named `<name>:json` holds JSON as text, which is parsed and named `<name>`: a PL/SQL block returns its
    JSON that way, as a returned result set with a JSON column gives only its prefetched rows in thin mode
    (oracle/node-oracledb#1795), and the held properties are read so, as python-oracledb can't read every document
    (#609). A JSON number comes back as a Decimal, and is given as an int or a float.
    """

    def map_query_results(
        self,
        rows: Sequence[Sequence[Any]],
        columns: Sequence[str],
        spec: QuerySpecification[Any],
        layout: bool = False,
    ) -> list[Any]:
        """
        The rows mapped, with `layout`, as the object manager's own are, each JSON value read in the store layout (see
        value_layout); a user's own SQL is read as the driver reads it. A compiled statement's are read from their text:
        see map_compiled_rows.
        """
        return GraphResultMapper.post_process(self.map_rows(rows, columns, layout), spec)

    def map_compiled_rows(
        self, rows: Sequence[Sequence[Any]], columns: Sequence[str], spec: QuerySpecification[Any]
    ) -> list[Any]:
        """
        The rows of a compiled Cypher statement, each value read from its text in Oracle's extended JSON, through the
        specification's post-processors. The shared compiler is asked for text (`oracleReadsAsText` and
        `oracleRowsAsText`, see shared_compiler): a read's rows a value each in the column `RESULT`, a write's in one
        row whose column `rows:json` holds them all as a list. So python-oracledb never decodes a document Oracle sends
        as OSON version 2, which its thin mode can't read (DPY-3021, oracle/python-oracledb#622): on Oracle 23.26.4 a
        read of a node updated in place failed so, and a write that returned one failed after it had been kept (#609).
        A null is None.
        """
        if list(columns) == [ROWS_AS_TEXT]:
            values: list[Any] = read_text(rows[0][0]) if rows and rows[0][0] is not None else []
        else:
            values = [None if row[0] is None else read_text(row[0]) for row in rows]
        return GraphResultMapper.post_process(values, spec)

    def map_rows(self, rows: Sequence[Sequence[Any]], columns: Sequence[str], layout: bool = False) -> list[Any]:
        results: list[Any] = []
        for row in rows:
            record: dict[str, Any] = {}
            for column, value in zip(columns, row, strict=True):
                if column.endswith(_JSON_SUFFIX):
                    # In the store layout (see value_layout), its floats as Oracle's extended JSON marks them.
                    record[column[: -len(_JSON_SUFFIX)]] = None if value is None else read_text(value)
                else:
                    record[column] = value_layout.read_value(_native(value)) if layout else _native(value)
            results.append(next(iter(record.values())) if len(record) == 1 else record)
        return results


def _native(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, list):
        return [_native(it) for it in value]  # pyright: ignore[reportUnknownVariableType]
    if isinstance(value, dict):
        return {key: _native(it) for key, it in value.items()}  # pyright: ignore[reportUnknownVariableType]
    return value


_NON_FINITE = {"Nan": math.nan, "Inf": math.inf, "-Inf": -math.inf}
"""Oracle's names in its extended JSON for NaN and the infinities, and the floats they are."""


def read_text(text: str) -> Any:
    """
    A value from its text in Oracle's extended JSON, read in the store layout: each map that is exactly a float,
    `{"$numberDouble": 2.5}`, or NaN or an infinity, `{"$numberDouble": "Nan"}` ("Inf", "-Inf"), the float it is, at
    any depth, before the module reads the rest (see value_layout.read_after); a map of the user's with that key has
    two `$`, as the layout escapes it. Drivine for TypeScript's `withFloats`.
    """
    return value_layout.read_after(text, _with_floats)


def _with_floats(value: Any) -> Any:
    if isinstance(value, list):
        return [_with_floats(it) for it in cast(list[Any], value)]
    if isinstance(value, Mapping):
        entries = cast(Mapping[str, Any], value)
        if len(entries) == 1 and "$numberDouble" in entries:
            number = entries["$numberDouble"]
            if isinstance(number, str) and number in _NON_FINITE:
                return _NON_FINITE[number]
            if isinstance(number, (int, float)) and not isinstance(number, bool):
                return float(number)
        return {key: _with_floats(it) for key, it in entries.items()}
    return value
