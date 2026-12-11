"""Stamps as a save statement writes them. See drivine.model.stamps."""

from __future__ import annotations

from drivine.model import stamps

STAMP = "`__drivine.stamp`"
"""The stamp property, quoted: its name holds a dot."""
LOCK = "`__drivine.lock`"
"""Set and removed within a checked save, to take the node's write lock before its stamp is compared."""
MADE = "`__drivine.made`"
"""Set and removed within a save, to tell a node the save made from one it found."""
OFFERED = "$_stamp"
"""The parameter holding the stamp a save offers the nodes it marks."""
EXPECTED = "$_expected"
"""The parameter holding the stamp a checked save expects the root to carry."""

_T = stamps.TOKEN


def changes(alias: str, props: str) -> str:
    """
    Whether writing `props` (a map expression) would change a property of the entity `alias`. A null in `props` clears
    a property, and changes it only if it is there.
    """
    return (
        f"any(k IN keys({props}) WHERE CASE WHEN {props}[k] IS NULL THEN {alias}[k] IS NOT NULL "
        f"ELSE {alias}[k] IS NULL OR {alias}[k] <> {props}[k] END)"
    )


# Each clause here writes the text the shared module's StampClauses writes, which drivine4j calls and the spec's
# marker.yaml (nodeStamps.clauses) pins; tests/unit/test_stamp_pins.py checks each against the pins.

ALWAYS = "true"
"""The restamp or relink condition of a stamp that is always replaced, which is written with no `CASE`."""


def lock(*aliases: str) -> str:
    """
    Takes the write lock of each node in `aliases` and leaves it as it was: a property is set and removed again, so
    what the statement reads of a node after this is what the last writer committed.
    """
    sets = ", ".join(f"{it}.{LOCK} = true" for it in aliases)
    return f"SET {sets} REMOVE {', '.join(f'{it}.{LOCK}' for it in aliases)}"


def on_create(alias: str) -> str:
    """Follows a `MERGE` of `alias`: marks the node when the statement made it. `unmark` removes the mark."""
    return f"ON CREATE SET {alias}.{MADE} = true"


def unmark(alias: str) -> str:
    """The `REMOVE` item that takes the mark of `on_create` off again."""
    return f"{alias}.{MADE}"


def found_of(alias: str) -> str:
    """
    The stamp `alias` was found with, after a `MERGE` followed by `on_create`: empty for a node the statement made,
    `NEVER_STAMPED` for one that was there without a stamp, and its stamp for any other.
    """
    return f"CASE WHEN {alias}.{MADE} IS NOT NULL THEN '' ELSE coalesce({alias}.{STAMP}, '{stamps.NEVER_STAMPED}') END"


def node_token_of(alias: str) -> str:
    """The node token of the stamp `alias` carries."""
    return f"left({alias}.{STAMP}, {_T})"


def links_token_of(alias: str) -> str:
    """The links token of the stamp `alias` carries."""
    return f"right({alias}.{STAMP}, {_T})"


def restamp(alias: str, condition: str, offered: str = OFFERED) -> str:
    """
    Replaces the node's data token with that of `offered`, an expression for a whole stamp, when `condition` holds, or
    gives the node `offered` whole when it has no stamp of two tokens. A condition that is `ALWAYS` is written with no
    `CASE`.
    """
    two = stamps.two_tokens_of(alias)
    return f"{alias}.{STAMP} = " + _whenever(
        alias, condition, f"left({offered}, {_T}) + coalesce(right({two}, {_T + 1}), right({offered}, {_T + 1}))"
    )


def relink(alias: str, condition: str = ALWAYS, offered: str = OFFERED) -> str:
    """As `restamp`, for the links token."""
    two = stamps.two_tokens_of(alias)
    return f"{alias}.{STAMP} = " + _whenever(
        alias, condition, f"coalesce(left({two}, {_T + 1}), left({offered}, {_T + 1})) + right({offered}, {_T})"
    )


def _whenever(alias: str, condition: str, stamp: str) -> str:
    """`stamp` when `condition` holds or `alias` has no stamp of two tokens, else the stamp it has; alone for ALWAYS."""
    if condition == ALWAYS:
        return stamp
    return f"CASE WHEN ({condition}) OR {stamps.two_tokens_of(alias)} IS NULL THEN {stamp} ELSE {alias}.{STAMP} END"
