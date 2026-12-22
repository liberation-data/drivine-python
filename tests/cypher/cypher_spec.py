"""
A file of the Cypher spec, in tests/cypher: the statements each store runs, and what each gives. The three Drivine
libraries run the same files; README.md there describes them, and scripts/sync_cypher_spec.py copies them from a tag of
drivine-cypher-spec. drivine4j's CypherSpec, ported.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

SPEC = Path(__file__).parent


GROUPS = {
    "graph": {"neo4j", "memgraph", "falkordb", "neptune"},
    "sql": {"postgres", "oracle", "sqlite"},
}
"""The groups a step may name for its stores: the graph engines, and the stores Cypher is compiled to SQL for."""


class _Loader(yaml.SafeLoader):
    """
    YAML 1.2's core schema: `true` and `false` alone are booleans, and a number is written as JSON writes one, so a
    whole number stays an int and one with a fraction a float (2 is not 2.0). PyYAML reads YAML 1.1, where `yes`, `no`,
    `on` and `off` are booleans, `10:30` is a number and `2024-01-01` a date, where drivine4j reads text.
    """


_Loader.yaml_implicit_resolvers = {
    key: [
        (tag, regexp)
        for tag, regexp in resolvers
        if tag.rsplit(":", 1)[-1] not in ("bool", "int", "float", "timestamp")
    ]
    for key, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_Loader.add_implicit_resolver("tag:yaml.org,2002:bool", re.compile(r"^(?:true|false)$"), list("tf"))
_Loader.add_implicit_resolver("tag:yaml.org,2002:int", re.compile(r"^[-+]?[0-9]+$"), list("-+0123456789"))
_Loader.add_implicit_resolver(
    "tag:yaml.org,2002:float",
    re.compile(r"^[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?$"),
    list("-+0123456789."),
)


@dataclass(frozen=True)
class Step:
    cypher: str
    note: str | None = None
    parameters: dict[str, Any] = field(default_factory=lambda: {})
    rows: list[Any] | None = None
    """The rows expected; with no rows and no error, the statement is run and what it gives is not read."""
    error: str | list[str] | bool | None = None
    """The message expected of the statement's failure, a list of messages any one of which it may give, or true for
    any failure."""
    only: list[str] | None = None
    """The stores or groups the step is run on."""
    except_: list[str] = field(default_factory=lambda: [])
    """The stores or groups the step is not run on."""
    unordered: bool = False
    """The rows are compared in any order."""
    unordered_lists: bool = False
    """Each list in the rows is compared in any order: not the rows, which `unordered` is for."""
    key_order: bool = False
    """Each map in the rows has its keys in the order expected."""
    today: list[Any] | None = None
    """
    What a store gives today where it differs, and the issue, as in search.yaml: not read. A library holds such a step
    in its own HELD, where it is run and must still fail.
    """

    def runs_on(self, store: str) -> bool:
        def named(names: list[str]) -> bool:
            return any(it == store or store in GROUPS.get(it, set()) for it in names)

        return (self.only is None or named(self.only)) and not named(self.except_)


@dataclass(frozen=True)
class Case:
    name: str
    steps: list[Step]
    description: str | None = None


@dataclass(frozen=True)
class CypherSpec:
    cases: list[Case]
    label: str | None = None
    """
    The label every node the spec writes carries. A runner empties the whole graph before each case all the same, as
    the statements match plain labels (`:Person`), where a node another test left would show up.
    """
    graph: str | None = None
    """The Cypher that writes the graph each case starts from."""

    def case(self, name: str) -> Case:
        return next(it for it in self.cases if it.name == name)


_KEYS = {"except": "except_", "unorderedLists": "unordered_lists", "keyOrder": "key_order"}


def read(file: str) -> Any:
    """The spec file of that name, in tests/cypher, as YAML 1.2 reads it: see `_Loader`."""
    return yaml.load((SPEC / file).read_text(encoding="utf-8"), Loader=_Loader)  # noqa: S506


def cases_of(content: Any) -> list[Case]:
    """The cases of a spec file's content, as `read` gives it."""
    return [
        Case(
            it["name"],
            [Step(**{_KEYS.get(key, key): value for key, value in step.items()}) for step in it["steps"]],
            it.get("description"),
        )
        for it in content.get("cases", [])
    ]


def load(file: str) -> CypherSpec:
    """The spec file of that name, in tests/cypher."""
    content = read(file)
    return CypherSpec(cases_of(content), content.get("label"), content.get("graph"))


def expanded(value: Any) -> Any:
    """
    The value with each `{$repeat: text, times: n}` in it written out, the text repeated n times, and each `{$float:
    "NaN"}`, `{$float: "Infinity"}` and `{$float: "-Infinity"}` the float it names.
    """
    if isinstance(value, Mapping):
        if set(value) == {"$repeat", "times"}:  # pyright: ignore[reportUnknownArgumentType]
            return str(value["$repeat"]) * int(value["times"])
        if set(value) == {"$float"}:  # pyright: ignore[reportUnknownArgumentType]
            return float(str(value["$float"]))
        return {key: expanded(it) for key, it in value.items()}  # pyright: ignore[reportUnknownVariableType]
    if isinstance(value, list):
        return [expanded(it) for it in value]  # pyright: ignore[reportUnknownVariableType]
    return value


def canonical(value: Any, step: Step, sort: bool | None = None) -> Any:
    """
    The value in a form that compares as the step says: of its kind (true is not 1, and 2 is not 2.0), a map as its
    entries in order where key order counts, and a list sorted where its order does not.
    """
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, int):
        return ("int", value)
    if isinstance(value, float):
        # NaN in the rows is the same as NaN there, though it is equal to nothing.
        return ("float", "NaN") if math.isnan(value) else ("float", value)
    if isinstance(value, Mapping):
        entries = {str(key): canonical(it, step) for key, it in value.items()}  # pyright: ignore[reportUnknownVariableType]
        return ("ordered", tuple(entries.items())) if step.key_order else entries
    if isinstance(value, (list, tuple)):
        items = [canonical(it, step) for it in value]  # pyright: ignore[reportUnknownVariableType]
        return sorted(items, key=_sort_key) if (step.unordered_lists if sort is None else sort) else items
    return value


def _sort_key(value: Any) -> str:
    """A text that orders canonical values, the same for two that are equal: a map's entries in the order of their
    keys."""
    if isinstance(value, dict):
        entries: dict[str, Any] = value  # pyright: ignore[reportUnknownVariableType]
        return "{" + ",".join(f"{key}:{_sort_key(it)}" for key, it in sorted(entries.items())) + "}"
    if isinstance(value, list):
        return "[" + ",".join(_sort_key(it) for it in value) + "]"  # pyright: ignore[reportUnknownVariableType]
    return repr(value)


def failure_matches(step: Step, failure: BaseException) -> bool:
    """Whether the failure is the one the step expects."""
    message = str(failure)
    if isinstance(step.error, str):
        return message == step.error
    if isinstance(step.error, list):
        return message in step.error
    return True


@dataclass(frozen=True)
class Hold:
    """Steps of a case held on some stores until the issue whose port makes them pass lands: see `HELD`."""

    issue: int
    """The issue of drivine-python's whose port makes the steps pass."""
    on: tuple[str, ...]
    """The stores or groups the steps are held on."""
    steps: tuple[int, ...] | None = None
    """The steps, from 1; every step of the case where None."""
    repository: str = "drivine-python"
    """The repository of liberation-data's that `issue` is in: the shared module's fixes are drivine-cypher-spec's."""
    skip: bool = False
    """
    Whether the steps are skipped on those stores, not run, rather than run and expected to fail: for a store
    that fails them only now and then, which a hold that checks they fail can't hold. The runner skips the rest of
    the case from the first of them. As drivine4j's `CypherSpec.HELD` `skip`.
    """
    may_pass: str | None = None
    """
    Why the steps may pass on those stores as well as fail as the issue has it, where they are held: for a store whose
    answer differs from run to run or from host to host, as Neo4j's does for a dropped variable
    (liberation-data/drivine#764). A step held so is run, its failure is the run's answer when it fails, and its
    passing doesn't fail. As Drivine for TypeScript's `mayPass`.
    """


def _steps(first: int, last: int) -> tuple[int, ...]:
    """The steps from `first` to `last`."""
    return tuple(range(first, last + 1))


HELD: dict[str, dict[str, list[Hold]]] = {
    "queries.yaml": {
        # The native SQLite extension refuses a backreference, which the JVM's regular expressions answer.
        "A regular expression with a backreference": [
            Hold(240, ("sqlite",), steps=(1, 3, 4), repository="drivine-cypher-spec"),
        ],
        # The native SQLite extension refuses \R, a line break of any kind, which the JVM's regular expressions answer.
        "A regular expression's escapes and classes": [
            Hold(352, ("sqlite",), steps=(6, 18), repository="drivine-cypher-spec"),
        ],
        # Oracle's server sometimes ends the session mid-statement here (ORA-03113, DPY-4011), and passes it in most
        # runs, so it is skipped on Oracle, as drivine4j skips it (liberation-data/drivine4j#838, #839).
        "collect skips nulls": [Hold(838, ("oracle",), repository="drivine4j", skip=True)],
    },
    # The SQL stores' compiler reads no SEARCH yet, and refuses vector.similarity.cosine() and
    # vector.similarity.euclidean() as functions it doesn't compile: each step of them that gives rows is held there,
    # as vector.yaml's `today` says (liberation-data/drivine-cypher-spec#160). tests/unit/test_vector_spec.py checks
    # that these, with tests/cypher/vector_spec.NOT_HELD, are just what `today` names.
    "vector.yaml": {
        "One neighbour": [Hold(160, ("sql",), steps=(2,), repository="drivine-cypher-spec")],
        "Parameters": [Hold(160, ("sql",), steps=(2,), repository="drivine-cypher-spec")],
        "A filter after the k nearest": [Hold(160, ("sql",), steps=(4, 5), repository="drivine-cypher-spec")],
        "SEARCH": [Hold(160, ("sql",), repository="drivine-cypher-spec")],
        "From each SEARCH hit, a traversal": [Hold(160, ("sql",), repository="drivine-cypher-spec")],
        "In a CALL subquery": [Hold(160, ("sql",), steps=(2,), repository="drivine-cypher-spec")],
        "A vector from each row": [Hold(160, ("sql",), steps=(3,), repository="drivine-cypher-spec")],
        "vector.similarity over nodes": [Hold(160, ("sql",), steps=(1, 2, 3), repository="drivine-cypher-spec")],
        "vector.similarity of two lists": [Hold(160, ("sql",), steps=_steps(1, 8), repository="drivine-cypher-spec")],
    },
}
"""
The steps of a spec tag past what drivine-python runs that a port here has yet to make pass, by file and case. Each is
run, and must fail; one that passes fails, so that its hold is taken out when its port lands. As Drivine for
TypeScript's. A skip (`Hold.skip`) isn't run, and a step that may pass (`Hold.may_pass`) doesn't fail when it passes.
"""


def skipped_for(file: str, case: Case, index: int, store: str) -> str | None:
    """
    The issue the step at `index` (from 0) of the case of `file` is skipped for on `store`, if it is, as `repository#n`:
    see `Hold.skip`.
    """
    for hold in HELD.get(file, {}).get(case.name, []):
        named = any(it == store or store in GROUPS.get(it, set()) for it in hold.on)
        if hold.skip and named and (hold.steps is None or index + 1 in hold.steps):
            return f"{hold.repository}#{hold.issue}"
    return None


def may_pass(file: str, case: Case, index: int, store: str) -> bool:
    """Whether the step at `index` (from 0) of the case of `file`, held on `store`, may pass there (`Hold.may_pass`)."""
    for hold in HELD.get(file, {}).get(case.name, []):
        named = any(it == store or store in GROUPS.get(it, set()) for it in hold.on)
        if hold.may_pass is not None and named and (hold.steps is None or index + 1 in hold.steps):
            return True
    return False


def held_for(file: str, case: Case, index: int, store: str) -> str | None:
    """
    The issue the step at `index` (from 0) of the case of `file` is held for on `store`, if it is, as `repository#n`:
    see `HELD`.
    """
    for hold in HELD.get(file, {}).get(case.name, []):
        named = any(it == store or store in GROUPS.get(it, set()) for it in hold.on)
        if not hold.skip and named and (hold.steps is None or index + 1 in hold.steps):
            return f"{hold.repository}#{hold.issue}"
    return None


HELD_FAILURES = (Exception, pytest.fail.Exception)
"""What a held step fails with: the store's or the compiler's failure, or the check's."""


def held_passes(file: str, case: Case, index: int, store: str, issue: str) -> str:
    """What is said of a held step that passes."""
    return (
        f"{file}, {case.name}, step {index + 1} is held on {store} for liberation-data/{issue}, and passes: take it "
        "out of HELD."
    )


SCORED = frozenset({"vector.yaml"})
"""
The files whose rows carry scores, compared as `check_rows` compares them when `scored`: each float within
SCORE_TOLERANCE, and the rows of a run that score alike in any order.
"""

SCORE_TOLERANCE = 1e-6
"""How near a float must be to the one a scored file names: Neo4j's scores are float32s, so 0.8 comes back
0.800000011920929."""


def check_rows(step: Step, rows: list[Any], where: str, scored: bool = False) -> None:
    """
    That the rows are those the step expects, compared as it says. Where `scored` (a file of SCORED), each float is
    compared within SCORE_TOLERANCE, and a run of consecutive rows whose last column, the score, is the same number
    within it is compared in any order, as if sorted by the rest of the row: Neo4j's own order of hits that score alike
    is not stable, so a search for 10 gave `a` then `d`, and one for 2 gave `d` then `a` (vector.yaml).
    """
    if step.rows is None:
        return
    expected = canonical(expanded(step.rows), step, step.unordered)
    actual = canonical(rows, step, step.unordered)
    if not scored:
        assert actual == expected, f"{where}\nexpected: {step.rows}\nactual:   {rows}"
        return
    if isinstance(expected, list) and isinstance(actual, list):
        expected_rows, actual_rows = cast(list[Any], expected), cast(list[Any], actual)
        if len(expected_rows) == len(actual_rows):
            runs = _score_runs(expected_rows)
            expected, actual = _ties_sorted(expected_rows, runs), _ties_sorted(actual_rows, runs)
    assert _close(actual, expected), f"{where}\nexpected: {step.rows}\nactual:   {rows}"


def _score(row: Any) -> float | None:
    """The score of a canonical row, its last column, where that is a number: a row of one column is that column."""
    last: Any = row
    if isinstance(row, list):
        columns = cast(list[Any], row)
        last = columns[-1] if columns else None
    elif isinstance(row, dict):
        values = list(cast(dict[str, Any], row).values())
        last = values[-1] if values else None
    if isinstance(last, tuple) and len(cast(tuple[Any, ...], last)) == 2:
        kind, value = cast(tuple[Any, Any], last)
        if kind in ("int", "float") and isinstance(value, (int, float)):
            return float(value)
    return None


def _score_runs(rows: list[Any]) -> list[tuple[int, int]]:
    """Each run, from and to, of two or more consecutive rows whose score is the same within SCORE_TOLERANCE."""
    runs: list[tuple[int, int]] = []
    start = 0
    for index in range(1, len(rows) + 1):
        first = _score(rows[start])
        score = _score(rows[index]) if index < len(rows) else None
        if first is not None and score is not None and abs(first - score) <= SCORE_TOLERANCE:
            continue
        if index - start > 1:
            runs.append((start, index))
        start = index
    return runs


def _ties_sorted(rows: list[Any], runs: list[tuple[int, int]]) -> list[Any]:
    """The rows with each run sorted by the rest of each row than its score, so that their order within it doesn't
    count."""

    def rest(row: Any) -> str:
        return _sort_key(cast(list[Any], row)[:-1] if isinstance(row, list) else row)

    rows = list(rows)
    for start, end in runs:
        rows[start:end] = sorted(rows[start:end], key=rest)
    return rows


def _close(actual: Any, expected: Any) -> bool:
    """Whether two canonical values are the same, each float within SCORE_TOLERANCE of the other."""
    kind: type[Any] = type(actual)  # pyright: ignore[reportUnknownVariableType]
    if kind is not type(expected):
        return False
    if kind is tuple and actual[:1] == expected[:1] == ("float",):
        found, wanted = actual[1], expected[1]
        if isinstance(found, float) and isinstance(wanted, float):
            return found == wanted or abs(found - wanted) <= SCORE_TOLERANCE
    if kind is dict:
        found_map: dict[str, Any] = actual
        wanted_map: dict[str, Any] = expected
        return found_map.keys() == wanted_map.keys() and all(_close(found_map[it], wanted_map[it]) for it in wanted_map)
    if kind in (list, tuple):
        found_items: Sequence[Any] = actual
        wanted_items: Sequence[Any] = expected
        return len(found_items) == len(wanted_items) and all(
            _close(a, e) for a, e in zip(found_items, wanted_items, strict=True)
        )
    return actual == expected
