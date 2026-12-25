"""
The spec's marker.yaml (tests/cypher) `nodeStamps`: the stamp's form, what a save hands back, and the Cypher that marks
a stamp, as the shared module and drivine4j write them. This library keeps its own copy of each, as a save calls them
for every node, so each pin is run through that copy here, and a copy that drifts fails.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from drivine.backend import cypher_stamps
from drivine.model import stamps

PINS: dict[str, Any] = yaml.safe_load((Path(__file__).parents[1] / "cypher" / "marker.yaml").read_text())["nodeStamps"]


def test_every_pin_is_read_here_so_a_pin_this_library_does_not_check_fails() -> None:
    assert sorted(PINS) == sorted(
        ["property", "token", "separator", "neverStamped", "tokens", "stamps", "handedBack", "clauses"]
    )


def test_the_stamps_form() -> None:
    assert stamps.PROPERTY == PINS["property"]
    assert stamps.TOKEN == PINS["token"]
    assert stamps.NEVER_STAMPED == PINS["neverStamped"]
    token = f"[0-9a-f]{{{PINS['token']}}}"
    assert re.fullmatch(f"{token}{PINS['separator']}{token}", stamps.fresh())
    # `tokens` pins the text of a token made from a 64-bit value; this library makes its tokens from random bytes, so
    # only their form, above, is its to keep.


def test_each_stamp_is_taken_apart_as_pinned() -> None:
    assert PINS["stamps"]
    for pin in PINS["stamps"]:
        stamp = pin["stamp"]
        taken = {
            "stamp": stamp,
            "nodeToken": stamps.data_token(stamp),
            "linksToken": stamps.links_token(stamp),
            "withoutLinks": stamps.without_links(stamp),
        }
        assert taken == {k: pin[k] for k in taken}
        # `twoTokens` and `hasNodeToken` are drivine4j's checks of a stamp in memory; this library checks a stored stamp
        # only in Cypher, by two_tokens_of, which `clauses` pins.


def test_a_save_hands_back_what_each_pin_says() -> None:
    assert PINS["handedBack"]
    for pin in PINS["handedBack"]:
        handed = stamps.handed_back(pin["carried"], pin["found"], pin["now"])
        assert {**pin, "handedBack": handed} == pin


def _written(pin: dict[str, Any]) -> str | None:
    """The clause `pin` names, written by this library for the alias and arguments it gives; None if it has none."""
    alias: str = pin.get("alias", "")
    writers: dict[str, Callable[[], str]] = {
        "lock": lambda: cypher_stamps.lock(*pin["aliases"]),
        "onCreate": lambda: cypher_stamps.on_create(alias),
        "unmark": lambda: cypher_stamps.unmark(alias),
        "foundOf": lambda: cypher_stamps.found_of(alias),
        "nodeTokenOf": lambda: cypher_stamps.node_token_of(alias),
        "linksTokenOf": lambda: cypher_stamps.links_token_of(alias),
        "twoTokensOf": lambda: stamps.two_tokens_of(alias),
        "restamp": lambda: cypher_stamps.restamp(alias, pin["condition"], pin["offered"]),
        "relink": lambda: cypher_stamps.relink(alias, pin["condition"], pin["offered"]),
        "setClause": lambda: stamps.set_clause(alias),
        "linksClause": lambda: stamps.links_clause(alias),
    }
    writer = writers.get(pin["clause"])
    return writer() if writer else None


def test_each_clause_is_written_as_pinned() -> None:
    assert PINS["clauses"]
    for pin in PINS["clauses"]:
        assert {**pin, "text": _written(pin)} == pin
