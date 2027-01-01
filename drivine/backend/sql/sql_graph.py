from __future__ import annotations

import re
from collections.abc import Sequence

from drivine.drivine_error import DrivineError

DEFAULT_GRAPH = "drivine"
"""The graph a manager on a SQL store works on when none is named."""

LAYOUT = "2"
"""
The store layout the objects a graph makes beside its tables hold values in, which their names carry after the kind
(`<graph>_ix2_…`), so an earlier layout's object is never taken for this one's (the Cypher spec's `names`).
"""

_LONGEST_ADDED = len(f"_uq{LAYOUT}__") + 8 + 2
"""
What the longest name a graph gives an object adds to the graph's own: `_uq2__`, a hash of 8 with nothing readable, and
the `_t`, `_i` or `_r` of an object made beside it (the Cypher spec's `refusals`).
"""


class SqlGraph:
    """
    A graph as a SQL store keeps it, drivine4j's layout, so a store written from the JVM, from Node and from Python is
    one: a table of nodes, each with its labels (a JSON array), its properties (a JSON object keyed by stored name) and
    its stamp; a table of relationships, from `src` to `dst`, with a type and JSON properties; and a catalog of what
    Drivine made of indexes and constraints. A node's relationships go with it: the relationship table cascades.

    What a store makes beside the tables is named by `object_name`, within the longest name the store allows.
    """

    def __init__(self, name: str, engine: str, max_object_name: int) -> None:
        """`engine` is the store's name, for what is said of a name it can't take; `max_object_name` its longest."""
        longest = max_object_name - _LONGEST_ADDED
        if not re.match(rf"^[A-Za-z][A-Za-z0-9_]{{0,{longest - 1}}}$", name):
            raise DrivineError(
                f"'{name}' cannot name a graph on {engine}: it names tables, so it is letters, digits and underscores, "
                f"begins with a letter, and is at most {longest} long, so that what it names fits in {engine}'s "
                f"{max_object_name}."
            )
        self.name = name
        self._max_object_name = max_object_name
        self.nodes = f"{name}_node"
        self.edges = f"{name}_edge"
        self.catalog = f"{name}_schema"
        """What Drivine made of indexes and constraints."""

    def both_ways(self) -> str:
        """
        The relationship rows read both ways round (`both_ways_of`), for a relationship of either direction from one
        node, joined on `a` with an equality where an OR across the two directions left Postgres reading every
        relationship of the type for a node's neighbours, and Oracle's and SQLite's recursive cascade reading every
        relationship at each step (#390). It is read with `self_loop_once`.
        """
        return both_ways_of(self.edges)

    def vectors(self, label: str, property: str) -> str:
        """The table that holds the embeddings a vector index on the label's property is over."""
        return self.object_name("v", [label, property])

    def texts(self, label: str, properties: Sequence[str]) -> str:
        """The table that holds the text a full-text index on the label's properties is over."""
        return self.object_name("t", [label, *properties])

    def object_name(self, kind: str, parts: Sequence[str]) -> str:
        """
        A name for an object of `kind` made for `parts`, as drivine4j names it and the Cypher spec's `names` pins, so
        the JVM, Node and Python make one: `<graph>_<kind><layout>_<readable>_<hash>`, the graph's name, the kind and
        the store layout (`LAYOUT`), what of the parts reads as a name, and a hash of the parts (Java's
        String.hashCode), leaving room for the `_t` or `_i` an object made beside it adds within the longest name the
        store allows.
        """
        hashed = format(_java_hash("\u0000".join(parts)) & 0xFFFFFFFF, "x")
        fixed = len(f"{self.name}_{kind}{LAYOUT}__{hashed}") + 2
        room = min(max(self._max_object_name - fixed, 0), 40)
        readable = "".join(re.sub(r"[^A-Za-z0-9]", "", it) for it in parts)[:room]
        return f"{self.name}_{kind}{LAYOUT}_{readable}_{hashed}"


def both_ways_of(edges: str) -> str:
    """
    `SqlGraph.both_ways` of the relationship table `edges`, which compiled Cypher reads too: each row once with its
    ends `a` and `b` as it is stored, `back` 0, and once the other way round, `back` 1. Its `src` and `dst` stay the
    stored ones, so the relationship keeps the direction it was written in. A step then joins on `a` (and `b`) with
    equalities, which a store can hash or index, where an OR across the two directions left Postgres comparing every
    pair of nodes, and Oracle reading every relationship at each step of a walk. A step reads it with `self_loop_once`.
    """
    return (
        f"(SELECT eid, src, dst, type, props, src AS a, dst AS b, 0 AS back FROM {edges}"
        f" UNION ALL SELECT eid, src, dst, type, props, dst AS a, src AS b, 1 AS back FROM {edges})"
    )


def self_loop_once(edge: str) -> str:
    """
    That a row `edge` of `both_ways_of` is a relationship from a node to itself only once, read as it is stored. It is
    a condition of the join, not a `WHERE` of the second half, for Postgres pushes a join's equality on `a` into the
    halves, and reads each by its index, only where neither half has a `WHERE` of its own: with one, it read the whole
    table twice at each step of a walk, ten times slower than the OR (liberation-data/drivine4j#570).
    """
    return f"({edge}.back = 0 OR {edge}.src <> {edge}.dst)"


def sql_text(text: str) -> str:
    """A string as an SQL literal."""
    return "'" + text.replace("'", "''") + "'"


def _java_hash(text: str) -> int:
    """Java's String.hashCode, over UTF-16 code units, as a 32-bit int."""
    units = text.encode("utf-16-le")
    hashed = 0
    for i in range(0, len(units), 2):
        hashed = (31 * hashed + int.from_bytes(units[i : i + 2], "little")) & 0xFFFFFFFF
    return hashed - (1 << 32) if hashed >= 1 << 31 else hashed
