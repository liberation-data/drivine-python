"""
A store function compiled Cypher calls that the graph's store doesn't have, as a store made before it came and read by a
user who may not make it: told apart from the driver's own failure, so the user is told what to do.
"""

from __future__ import annotations

import re

from drivine.drivine_error import DrivineError

STORE_LAYOUT = "drivine:23"
"""The store layout the module's statements mark a graph with, as the node table's comment names it."""

STORE_LAYOUT_DOCS = f"https://drivine.org/store-layout/{STORE_LAYOUT.removeprefix('drivine:')}/"
"""
What a store made by an earlier version needs, and how to ensure a graph, for the store layout `STORE_LAYOUT`: the
page of the current layout, the same link in all three libraries, as drivine4j's `NeedsEnsuring.PAGE` is.
"""

_POSTGRES_UNDEFINED_FUNCTION = "42883"
_ORACLE_NO_FUNCTION = re.compile(r"ORA-(00904|06575)\b")


def list_text_name(graph: str) -> str:
    """The function a store keeps beside the graph `graph`'s tables that `toString()` of a list calls."""
    return f"{graph}_list_text"


_STORE_FUNCTIONS: tuple[tuple[str, str, str], ...] = (
    # toString() of a list of open kind (drivine-cypher-spec#346).
    ("_list_text", "toString() of a list", "drivine:17"),
    # toFloat() of a text that isn't a plain decimal, on Postgres (drivine-cypher-spec#633).
    ("_to_float", "toFloat() of a text", "drivine:18"),
    # toString() of a map, which writes each key by it, on Oracle where temporal arithmetic's flag is set and on
    # Postgres (drivine-cypher-spec#966).
    ("_key_text", "toString() of a map", "drivine:23"),
    # The functions of casing (drivine-cypher-spec#919, #953): toLower() and toUpper() on Oracle where casingStored is
    # set, and a case-insensitive copy's lowering on Postgres and Oracle. A name that holds another is listed before it,
    # as the first suffix the failure's message holds is the one named.
    ("_lower_short", "toLower() of a text, or a lowercased copy", "drivine:23"),
    ("_upper_short", "toUpper() of a text", "drivine:23"),
    ("_lower", "toLower() of a text, or a lowercased copy", "drivine:23"),
    ("_upper", "toUpper() of a text", "drivine:23"),
)
"""
The graph's functions compiled SQL calls that a store made by an earlier version may lack, by the suffix of their name:
what calls each, and the store layout it came with. A Postgres graph gains each where it is ensured.
"""


def missing_store_function(failure: BaseException, graph: str) -> DrivineError | None:
    """
    What to raise for `failure` where it says one of the graph `graph`'s functions a store made by an earlier version
    lacks is missing (see _STORE_FUNCTIONS): `<graph>_list_text`, which `toString()` of a list calls,
    `<graph>_to_float`, which `toFloat()` of a text calls on Postgres, or one of the store layout drivine:23's:
    `<graph>_key_text`, which `toString()` of a map calls, or a function of casing, `<graph>_lower`, `_lower_short`,
    `_upper` or `_upper_short`. On Postgres an undefined function (42883), and on Oracle an identifier there is none of
    or a function not valid (ORA-00904, ORA-06575, within an ORA-06550 where a PL/SQL block calls it), naming it. None
    for any other failure, which is raised as it is.
    """

    def missing(it: BaseException) -> tuple[str, str, str] | None:
        text = str(it)
        if getattr(it, "sqlstate", None) == _POSTGRES_UNDEFINED_FUNCTION:
            # The primary message alone: psycopg's goes on to quote the statement's line, the calls on it included.
            text = text.partition("\n")[0]
        elif not _ORACLE_NO_FUNCTION.search(text):
            return None
        text = text.lower()
        return next((entry for entry in _STORE_FUNCTIONS if f"{graph}{entry[0]}".lower() in text), None)

    seen: BaseException | None = failure
    found = None
    while seen is not None and (found := missing(seen)) is None:
        seen = seen.__cause__ or seen.__context__
    if found is None:
        return None
    suffix, called_by, layout = found
    # Worded as drivine4j's NeedsEnsuring.missing, alike in the three libraries.
    return DrivineError(
        f"The graph '{graph}' needs ensuring by a user with DDL rights: its function {graph}{suffix}, which "
        f"{called_by} calls, is missing (it came with the store layout {layout}) - see {STORE_LAYOUT_DOCS}"
    )
