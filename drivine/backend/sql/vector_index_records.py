"""
The graph's vector indexes as its catalog (`<graph>_schema`) records them, which a Cypher statement on a SQL store
searches by name with `db.index.vector.queryNodes(name, k, vector)`: a SQL store keeps no index a statement can name, so
the shared compiler is told which there are (`graph.vectorIndexes`, its README's "Vector search in the module"), and
refuses one it isn't told of, as Neo4j refuses an index that doesn't exist.

The records are read as they are, every record of a vector index, and not through the schema listing, which leaves out a
record whose object is gone so that `ensure` makes it again: the Cypher spec's README ("Vector search") says a
statement finds an index through its record, kept where Postgres's HNSW index was dropped, as SQLite never makes one,
and then measures every node of the label.

They are read only for a statement that may call the procedure (`searches_vectors`), and read again for each such
statement, never kept: which indexes there are decides what a statement means, not only how it is written, so an
index made or dropped by another process a moment before is found as it now is.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, cast

from drivine.backend.oracle.oracle_schema_grammar import recorded_as
from drivine.backend.postgres.postgres_statement import value_of
from drivine.backend.sql.sql_catalog import ALIASES, CATALOG_KINDS
from drivine.backend.sql.sql_graph import sql_text
from drivine.backend.sqlite.sqlite_graph import JSON_ROWS, side_table
from drivine.cypher.shared_compiler import SharedStore, VectorIndexEntry

logger = logging.getLogger("drivine.connection")

PROCEDURE = "querynodes"
"""
What a statement that may call `db.index.vector.queryNodes` holds, in any case: the procedure's own name, so a call
written with spaces around its dots or in backticks is caught too. A statement that only mentions it, in a string,
reads the catalog for nothing, and is compiled as it would be.
"""


def searches_vectors(cypher: str) -> bool:
    """Whether the Cypher statement may call `db.index.vector.queryNodes`, so its graph's vector indexes are read."""
    return PROCEDURE in cypher.lower()


def catalog_made(store: SharedStore, graph: str) -> str:
    """
    A query of the store's own catalog whose one value, `made`, is how many of the graph's catalog tables there are,
    none or one: a graph no schema was ever ensured on may have none, and then has no vector index. Asked first, as
    no statement of the store's catalog fails, where a read of a table that isn't there would, and on Postgres would
    end the transaction it is in.
    """
    catalog = f"{graph}_schema"
    if store == "POSTGRES":
        # Names are written bare, so Postgres folds them to lower case (see PostgresGraph).
        return (
            'SELECT count(*) AS "made" FROM pg_catalog.pg_class c '
            f"WHERE c.oid = to_regclass({sql_text(catalog.lower())})"
        )
    if store == "ORACLE":
        return f'SELECT COUNT(*) AS "made" FROM user_tables WHERE table_name = {sql_text(catalog.upper())}'
    return (
        f"SELECT count(*) AS \"made\" FROM sqlite_master WHERE type = 'table' "
        f"AND lower(name) = {sql_text(catalog.lower())}"
    )


def records(store: SharedStore, graph: str) -> str:
    """
    The query of every record of a vector index in the graph's catalog, each a JSON object `item` of its `label`,
    `properties`, `name` and `details` (on Oracle, a row of those columns), as the schema listing writes it, without
    the listing's test that its object is there. On Oracle a record of the kind this library wrote before drivine4j's
    is read too (see `recorded_as`). `properties` and `details` are given as their JSON text, which `entries` reads,
    with no JSON function of the store's, which would fail every record's read over one that isn't JSON. The details
    are read exactly: each store's row reader would read a size as a float, so that `3.0000000000000000001` would be
    taken as 3, where drivine4j refuses it.
    """
    catalog = f"{graph}_schema"
    kind = sql_text(CATALOG_KINDS["VECTOR"])
    if store == "POSTGRES":
        return (
            "SELECT jsonb_build_object('label', c.label, 'properties', c.properties, 'name', c.name, "
            f"'details', c.details::text) AS \"item\" FROM {catalog} c WHERE c.kind = {kind} "
            "ORDER BY c.label, c.properties"
        )
    if store == "ORACLE":
        kinds = ", ".join(sql_text(it) for it in recorded_as("VECTOR"))
        # Each its own column, as drivine4j reads them: inside a JSON_OBJECT the details' text is read as JSON again,
        # and the driver reads its size as a float.
        return (
            'SELECT c.label AS "label", c.properties AS "properties", c.name AS "name", '
            'JSON_SERIALIZE(c.details RETURNING CLOB) AS "details" '
            f"FROM {catalog} c WHERE c.kind IN ({kinds}) "
            "ORDER BY c.label, c.properties"
        )
    # On SQLite, the side table of packed embeddings the record names, where it and its queue are there: one dropped by
    # hand is searched through each node's JSON, as an index of form 2 is (liberation-data/drivine-cypher-spec#834).
    return (
        f"{JSON_ROWS}\n"
        "SELECT json_object('label', c.label, 'properties', c.properties, 'name', c.name, "
        f"'details', c.details, 'table', {side_table('c')}) AS \"item\" FROM {catalog} c WHERE c.kind = {kind} "
        "ORDER BY c.label, c.properties"
    )


def made(rows: Iterable[Any]) -> bool:
    """Whether the rows of `catalog_made` count the catalog's table."""
    counted = [value_of(it) for it in rows]
    return bool(counted) and int(counted[0] or 0) > 0


def entries(rows: Iterable[Any], graph: str = "") -> tuple[VectorIndexEntry, ...]:
    """
    The vector indexes the rows of `records` give, as the module's request names them: one for the record's name and
    one for each of its aliases, the names Neo4j's schema DDL gave the index where the schema API names it otherwise
    (see SchemaCommands), as on Neo4j a statement searches the index by the name its DDL gave it. A record that names
    none is given without a name, which the module finds as `<label>_<property>_vector`. A record the module can't take
    (not over one property, or without a whole number of dimensions or a similarity it knows) is left out, so the
    index is refused as one not made, rather than failing every search of the graph; one left out for its similarity
    is warned of, once for each graph, index and similarity.

    Each name is given once, with its own record's side table: a record's own name before another record's alias of
    it, and otherwise the first record's. The module searches the first index of a name, and `vectorTables` is keyed by
    name, so a name given twice could search one index's side table filtered by the other's label, leaving its nodes
    out (liberation-data/drivine-python#677, drivine#980). A record left out still owns its name, so no other record's
    alias of it is given, and a search of it is refused.
    """
    records: list[tuple[VectorIndexEntry, str | None, Sequence[str]]] = []
    owned: set[str] = set()
    for row in rows:
        item = _document(value_of(row))
        record = cast(Mapping[str, Any], item) if isinstance(item, Mapping) else None
        if record is not None and (own := _own_name(record)) is not None:
            owned.add(own)
        entry = _entry(record, graph) if record is not None else None
        if record is None or entry is None:
            logger.debug("A vector index record the compiler can't take is left out: %s", row)
            continue
        records.append((entry, _named(record), _aliases(record)))
    given: set[str] = set()
    found: list[VectorIndexEntry] = []
    for entry, name, aliases in records:
        own = name if name is not None else entry.effective_name()
        if own not in given:
            given.add(own)
            found.append(dataclasses.replace(entry, name=name))
        for alias in aliases:
            if alias not in owned and alias not in given:
                given.add(alias)
                found.append(dataclasses.replace(entry, name=alias))
    return tuple(found)


def _named(item: Mapping[str, Any]) -> str | None:
    """
    The record's own name, None where it names none or only blanks: the module refuses a name of only whitespace, which
    would fail every vector search of the graph, so a blank name is read as none, as drivine4j reads it
    (liberation-data/drivine-cypher-spec#991).
    """
    name = item.get("name")
    return str(name) if name is not None and _trim(str(name)) else None


_WHITESPACE = (
    "".join(
        map(chr, [*range(0x09, 0x0E), *range(0x1C, 0x21), 0xA0, 0x1680, *range(0x2000, 0x200B), 0x2028, 0x2029, 0x202F])
    )
    + "\u205f\u3000"
)
"""
The 28 code points that are whitespace in a blank name or alias and in a size's text trimmed, as Kotlin's
`Char.isWhitespace` has them, which the module's check of a name uses (liberation-data/drivine-cypher-spec#996).
Python's `strip` and `isspace` count U+0085 too, which the module doesn't: a name of it read as blank would leave the
record answering to its default name, where drivine4j and Drivine for TypeScript give it its own.
"""


def _trim(text: str) -> str:
    """`text` without the whitespace (`_WHITESPACE`) at either end, as Kotlin's `trim` gives it."""
    return text.strip(_WHITESPACE)


def _aliases(item: Mapping[str, Any]) -> list[str]:
    """
    The record's aliases, but for one that isn't text or is only blanks: such a one names no index, as drivine4j reads
    it, where the module would refuse a blank one for every search of the graph
    (liberation-data/drivine-cypher-spec#991).
    """
    given: Any = _document(item.get("details"))
    details: Mapping[str, Any] = cast(Mapping[str, Any], given) if isinstance(given, Mapping) else {}
    held: Any = details.get(ALIASES)
    listed = cast(list[Any], held) if isinstance(held, list) else []
    return [it for it in listed if isinstance(it, str) and _trim(it)]


def _own_name(item: Mapping[str, Any]) -> str | None:
    """
    The name the record's index owns, its own or `<label>_<property>_vector`, whether or not the module can take it: a
    record left out still owns its name, so a search of it is refused rather than run on another's index by an alias.
    """
    name = _named(item)
    if name is not None:
        return name
    properties: Any = _document(item.get("properties"))
    label = item.get("label")
    listed = cast(list[Any], properties) if isinstance(properties, list) else []
    if isinstance(label, str) and len(listed) == 1 and isinstance(listed[0], str):
        return f"{label}_{listed[0]}_vector"
    return None


def _entry(item: Mapping[str, Any], graph: str) -> VectorIndexEntry | None:
    """The record's index, unnamed: None where the module couldn't take it."""
    properties: Any = _document(item.get("properties"))
    given: Any = _document(item.get("details"))
    details: Mapping[str, Any] = cast(Mapping[str, Any], given) if isinstance(given, Mapping) else {}
    label = item.get("label")
    dimensions = _whole(details.get("dimensions"))
    similarity = _similarity(details.get("similarity"))
    if not isinstance(label, str) or not isinstance(properties, list):
        return None
    listed = cast(list[Any], properties)
    if len(listed) != 1 or not isinstance(listed[0], str) or dimensions is None or dimensions < 1:
        return None
    if similarity is None:
        _warn(graph, _own_name(item), details.get("similarity"))
        return None
    table = item.get("table")
    return VectorIndexEntry(label, listed[0], dimensions, similarity, table=table if isinstance(table, str) else None)


_warned: set[tuple[str, str | None, str]] = set()
"""Each graph, index and similarity said once to be a measure Drivine doesn't know."""


def _warn(graph: str, index: str | None, unknown: Any) -> None:
    """
    Says why an index is refused as not made: its record names a measure Drivine doesn't know, such as `cosine` in
    lower case. Once for each graph, index and similarity, as the records are read again for every search.
    """
    key = (graph, index, repr(unknown))
    if key not in _warned:
        _warned.add(key)
        logger.warning(
            "The vector index %s of graph '%s' measures by %r, which isn't a similarity Drivine knows, so it isn't "
            "searched.",
            index,
            graph,
            unknown,
        )


def _document(value: Any) -> Any:
    """A JSON value as the store gave it: text read as JSON, anything else as it is."""
    if isinstance(value, bytes | bytearray):
        value = value.decode()
    if isinstance(value, str):
        try:
            # A number read exactly, so a size that isn't whole isn't rounded to one (see _whole).
            return json.loads(value, parse_float=_number, parse_int=_number, parse_constant=_not_json)
        except ValueError:
            return None
    return value


def _not_json(constant: str) -> None:
    """`NaN` and `Infinity`, which `json.loads` takes and JSON doesn't have, so text holding one is read as none."""
    raise ValueError(constant)


def _number(text: str) -> Decimal | float:
    """
    A JSON number as the decimal it is written as; NaN, which is no size nor similarity, for one whose exponent is past
    what a Decimal holds (`1E+999999999999999999999`), which drivine4j's BigDecimal refuses too, so the record is left
    out, still holding its name, rather than failing the read. A whole number is read so as well, as one of more digits
    than `int` reads from text would leave the record out with its name.
    """
    try:
        return Decimal(text)
    except InvalidOperation:
        return math.nan


def _whole(value: Any) -> int | None:
    """
    A whole number, as a record's dimensions are written: a number, or its text in ASCII digits, read exactly, as
    drivine4j's `intValueExact` reads it, so `3.0` and `30E-1` are 3 and `3.0000000000000000001` is no whole number;
    None for anything else, and for one past a Java int, which the module can't take
    (liberation-data/drivine-cypher-spec#991).
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = _trim(value)
        # Python's Decimal also reads `3_000` and the digits of other scripts, which drivine4j refuses.
        if not _NUMERIC.fullmatch(value):
            return None
    if isinstance(value, float):
        # As a driver read a JSON number: exact only as far as a float is.
        number = Decimal(value) if math.isfinite(value) else None
    else:
        try:
            number = Decimal(value)
        except (InvalidOperation, TypeError, ValueError):
            return None
    # Past a Java int is refused before `int`, which would take minutes over `1E999999999`'s billion digits.
    if number is None or not number.is_finite() or number.copy_abs() > _JAVA_INT_MAX:
        return None
    return int(number) if number == number.to_integral_value() else None


_JAVA_INT_MAX = 2_147_483_647

_NUMERIC = re.compile(r"[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?")
"""A size written as text, as drivine4j and Drivine for TypeScript match it."""


def _similarity(named: Any) -> Literal["COSINE", "EUCLIDEAN"] | None:
    """
    The measure a record's `similarity` names, as drivine4j reads it: COSINE where it names none, and None, so the
    record is left out, for one that isn't COSINE or EUCLIDEAN as Drivine writes them, in capitals.
    """
    if named is None:
        return "COSINE"
    if named == "COSINE":
        return "COSINE"
    return "EUCLIDEAN" if named == "EUCLIDEAN" else None
