"""
A store function compiled Cypher calls that the graph's store doesn't have, as a store made before it came and read by a
user who may not make it: told apart from the driver's own failure, so the user is told what to do.
"""

from __future__ import annotations

import re

from drivine.drivine_error import DrivineError

LIST_TEXT_SINCE = "drivine:17"
"""The store layout that came with `<graph>_list_text` (drivine-cypher-spec#346)."""

LIST_TEXT_DOCS = "https://drivine.org/store-layout/17/"
"""What the store layout that came with `<graph>_list_text` changed, and how to ensure a graph: the same link in all
three libraries."""

_POSTGRES_UNDEFINED_FUNCTION = "42883"
_ORACLE_NO_FUNCTION = re.compile(r"ORA-(00904|06575)\b")


def list_text_name(graph: str) -> str:
    """The function a store keeps beside the graph `graph`'s tables that `toString()` of a list calls."""
    return f"{graph}_list_text"


def missing_list_text(failure: BaseException, graph: str) -> DrivineError | None:
    """
    What to raise for `failure` where it says the graph `graph`'s `<graph>_list_text` is missing: on Postgres an
    undefined function (42883), and on Oracle an identifier there is none of or a function not valid (ORA-00904,
    ORA-06575), naming it. None for any other failure, which is raised as it is.
    """
    name = list_text_name(graph).lower()

    def names_it(it: BaseException) -> bool:
        if name not in str(it).lower():
            return False
        return getattr(it, "sqlstate", None) == _POSTGRES_UNDEFINED_FUNCTION or bool(
            _ORACLE_NO_FUNCTION.search(str(it))
        )

    seen: BaseException | None = failure
    while seen is not None and not names_it(seen):
        seen = seen.__cause__ or seen.__context__
    if seen is None:
        return None
    # Worded as drivine4j's NeedsEnsuring.missing, alike in the three libraries.
    return DrivineError(
        f"The graph '{graph}' needs ensuring by a user with DDL rights: its function {list_text_name(graph)}, which "
        f"toString() of a list calls, is missing (it came with the store layout {LIST_TEXT_SINCE}) - see "
        f"{LIST_TEXT_DOCS}"
    )
