"""
The vector spec's runner (tests/cypher/vector_spec.py, and cypher_spec's scored rows), with no store: HELD with NOT_HELD
is just what vector.yaml's `today` says, a hold names a case, steps and stores the file has, a key or a store the runner
doesn't know fails at once, each index is made under its name, and rows are compared as a scored file's are: each float
within 1e-6, and a run of hits that score alike in any order, but no other.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Sequence
from typing import Any, cast

import pytest

from drivine.schema.schema_ddl import translate
from drivine.schema.schema_ddl_result import Create
from drivine.schema.schema_item import SchemaItem
from tests.cypher.cypher_spec import (
    HELD,
    SCORED,
    Case,
    Hold,
    Step,
    check_rows,
    expanded,
    held_for,
    read,
    whole_floats_for,
)
from tests.cypher.vector_spec import FILE, NOT_HELD, STORES, VectorIndex, check_holds, load, named, of

SPEC = load()


def held(case: Case, index: int, stores: Sequence[str], issue: str) -> list[tuple[str, int, str, str]]:
    """Each store of `stores` the step at `index` runs on, by case and step, and the issue, as `owner/repo#n`."""
    found = re.search(r"[\w-]+/[\w-]+#\d+", issue)
    return [
        (case.name, index + 1, store, found.group() if found else issue)
        for store in sorted(STORES)
        if named(stores, store) and case.steps[index].runs_on(store)
    ]


def test_held_holds_each_step_on_each_store_its_today_names_for_the_same_issue_and_no_other() -> None:
    """
    HELD, with the steps drivine-python passes (NOT_HELD), is every step `today` names, store by store: but for the
    holds of whole scores (`Hold.whole_floats`), which `today` doesn't name, and which the next test checks.
    """
    cases = {it.name: it for it in SPEC.cases}
    entries = {it["name"]: it for it in read(FILE)["cases"]}
    today = [
        it
        for name, case in cases.items()
        for index, step in enumerate(entries[name]["steps"])
        for each in step.get("today") or ()
        for it in held(case, index, each["stores"], each.get("issue") or "unfiled")
    ]
    holds = [
        it
        for name, case_holds in (*HELD[FILE].items(), *NOT_HELD.items())
        for hold in case_holds
        if not hold.whole_floats
        for step in hold.steps or range(1, len(cases[name].steps) + 1)
        for it in held(cases[name], step - 1, hold.on, f"liberation-data/{hold.repository}#{hold.issue}")
    ]
    assert today, "vector.yaml's today names no step"
    assert sorted(today) == sorted(holds)


def whole(value: Any) -> bool:
    """Whether a value of the rows, or one in it, is a float of a whole value."""
    if isinstance(value, float):
        return value.is_integer()
    if isinstance(value, list):
        return any(whole(it) for it in cast(list[Any], value))
    if isinstance(value, dict):
        return any(whole(it) for it in cast(dict[str, Any], value).values())
    return False


def test_the_holds_of_whole_scores_are_on_postgres_for_912_each_step_whose_rows_hold_a_whole_float() -> None:
    """
    Beyond `today`, the runner holds on Postgres each step whose rows hold a whole float, which it gives as an integer
    (liberation-data/drivine-cypher-spec#912), and that no other hold takes in: just those.
    """
    expected = sorted(
        (case.name, index + 1)
        for case in SPEC.cases
        for index, step in enumerate(case.steps)
        if step.rows is not None
        and whole(expanded(step.rows))
        and step.runs_on("postgres")
        and held_for(FILE, case, index, "postgres") is None
    )
    holds = [(name, hold) for name, case_holds in HELD[FILE].items() for hold in case_holds if hold.whole_floats]
    assert all(
        (hold.issue, hold.repository, hold.on) == (912, "drivine-cypher-spec", ("postgres",)) for _, hold in holds
    )
    assert sorted((name, step) for name, hold in holds for step in hold.steps or ()) == expected
    for store in ("neo4j", "oracle", "sqlite"):
        assert not any(
            whole_floats_for(FILE, case, index, store) for case in SPEC.cases for index in range(len(case.steps))
        )


def test_the_holds_here_name_cases_steps_and_stores_the_spec_has() -> None:
    check_holds(SPEC)
    check_holds(SPEC, NOT_HELD)


def test_a_hold_naming_a_step_a_case_or_a_store_the_file_has_not_fails_at_once() -> None:
    name = SPEC.cases[0].name
    steps = len(SPEC.cases[0].steps)
    with pytest.raises(ValueError, match=rf"has no step \[{steps + 1}\] to hold"):
        check_holds(SPEC, {name: [Hold(1, ("sql",), (steps + 1,))]})
    with pytest.raises(ValueError, match='no case "another case" to hold'):
        check_holds(SPEC, {"another case": [Hold(1, ("sql",))]})
    with pytest.raises(ValueError, match=r"\['memgraph'\]"):
        check_holds(SPEC, {name: [Hold(1, ("memgraph",))]})


def content(**changes: Any) -> dict[str, Any]:
    """vector.yaml's content, its first step of its first case with `changes`."""
    made = copy.deepcopy(read(FILE))
    made["cases"][0]["steps"][0].update(changes)
    return made


def test_the_file_is_read_and_a_key_or_a_store_the_runner_doesnt_know_fails_at_once() -> None:
    assert of(content()) == SPEC
    with pytest.raises(ValueError, match="unordered"):
        of(content(unordered=True))
    with pytest.raises(ValueError, match="falkordb"):
        of(content(only=["falkordb"]))
    with pytest.raises(ValueError, match="graph"):
        of(content(**{"except": ["graph"]}))
    with pytest.raises(ValueError, match="neptune"):
        of(content(today=[{"stores": ["neptune"], "issue": "#1"}]))
    with pytest.raises(ValueError, match="score"):
        of(content(today=[{"stores": ["sql"], "score": 1.0}]))
    entries = copy.deepcopy(read(FILE))
    entries["indexes"][0]["options"]["hnswM"] = 16
    with pytest.raises(ValueError, match="hnswM"):
        of(entries)


def test_each_index_is_made_under_its_name_as_the_schema_ddl_reads_it() -> None:
    assert [(it.name, it.label, it.similarity) for it in SPEC.indexes] == [
        ("chunk_cos", "Chunk", "COSINE"),
        ("place_l2", "Place", "EUCLIDEAN"),
    ]
    for index in SPEC.indexes:
        made = translate(index.ddl())
        assert isinstance(made, Create) and made.if_not_exists, made
        assert made.alias == index.name
        assert (made.spec.label, made.spec.properties) == (index.label, (index.property,))
        assert (getattr(made.spec, "dimensions", None), getattr(made.spec, "similarity", None)) == (
            index.dimensions,
            index.similarity,
        )


def test_an_index_listed_is_the_files_only_under_its_name_and_of_its_shape() -> None:
    index = VectorIndex("Chunk", "embedding", "chunk_cos", 3, "COSINE")
    assert index.held_as(SchemaItem("Chunk", ("embedding",), "chunk_cos", 3, "COSINE"))
    # A SQL store names it as the schema API does, and keeps the DDL's name as an alias.
    assert index.held_as(
        SchemaItem("Chunk", ("embedding",), "Chunk_embedding_vector", 3, "COSINE", aliases=("chunk_cos",))
    )
    assert not index.held_as(SchemaItem("Chunk", ("embedding",), "Chunk_embedding_vector", 3, "COSINE"))
    assert not index.held_as(SchemaItem("Chunk", ("embedding",), "chunk_cos", 4, "COSINE"))
    assert not index.held_as(SchemaItem("Chunk", ("embedding",), "chunk_cos", 3, "EUCLIDEAN"))
    assert not index.held_as(SchemaItem("Other", ("embedding",), "chunk_cos", 3, "COSINE"))


def scored(rows: list[Any], given: list[Any]) -> None:
    check_rows(Step("RETURN 1", rows=rows), given, "", scored=True)


def test_vector_yamls_rows_are_scored() -> None:
    assert FILE in SCORED


def test_a_float_is_compared_within_1e_6_where_scored_and_exactly_where_not() -> None:
    rows = [["c", 0.800000011920929]]
    scored(rows, [["c", 0.8]])
    scored([0.03846153989434242], [1 / 26])
    with pytest.raises(AssertionError):
        scored(rows, [["c", 0.80001]])
    with pytest.raises(AssertionError):
        check_rows(Step("RETURN 1", rows=rows), [["c", 0.8]], "")
    # The kinds still count: an integer is not a float, nor null a number.
    with pytest.raises(AssertionError):
        scored([["doc-en", 2, 1.0]], [["doc-en", 2.0, 1.0]])
    with pytest.raises(AssertionError):
        scored([["f", None]], [["f", 0.0]])
    scored([[[0.6, 0.8, 0.0], "c", 1.0]], [[[0.6000000001, 0.8, 0.0], "c", 1.0]])


def test_hits_that_score_alike_in_a_run_come_in_any_order_and_no_others_do() -> None:
    rows = [["a", 1.0], ["d", 1.0], ["c", 0.800000011920929], ["b", 0.5], ["g", 0.0]]
    scored(rows, [["d", 1.0], ["a", 1.0], ["c", 0.8], ["b", 0.5], ["g", 0.0]])
    # Alike within 1e-6, as Neo4j's float32 scores and a SQL store's doubles are.
    scored([["a", 0.633630633354187], ["d", 0.633630633354187]], [["d", 0.6336306], ["a", 0.63363063]])
    for given in (
        [["a", 1.0], ["c", 0.8], ["d", 1.0], ["b", 0.5], ["g", 0.0]],
        [["a", 1.0], ["d", 1.0], ["b", 0.5], ["c", 0.8], ["g", 0.0]],
        [["a", 1.0], ["a", 1.0], ["c", 0.8], ["b", 0.5], ["g", 0.0]],
        [["a", 1.0], ["d", 1.0], ["c", 0.8], ["b", 0.5]],
    ):
        with pytest.raises(AssertionError):
            scored(rows, given)
    # A run is of scores within 1e-6 of its first, not chained: 1.0, 1.0 - 8e-7 and 1.0 - 1.6e-6 make a run of two.
    chained = [["a", 1.0], ["b", 1.0 - 8e-7], ["c", 1.0 - 1.6e-6]]
    scored(chained, [["b", 1.0 - 8e-7], ["a", 1.0], ["c", 1.0 - 1.6e-6]])
    with pytest.raises(AssertionError):
        scored(chained, [["a", 1.0], ["c", 1.0 - 1.6e-6], ["b", 1.0 - 8e-7]])
    # Two runs of the same score apart are each a run of their own.
    scored([["a", 1.0], ["b", 0.5], ["c", 1.0], ["d", 1.0]], [["a", 1.0], ["b", 0.5], ["d", 1.0], ["c", 1.0]])
    with pytest.raises(AssertionError):
        scored([["a", 1.0], ["b", 0.5], ["c", 1.0]], [["c", 1.0], ["b", 0.5], ["a", 1.0]])
    # The last column alone is the score: rows alike in another column keep their order.
    with pytest.raises(AssertionError):
        scored([["doc-en", 1.0, "x"], ["doc-fr", 1.0, "y"]], [["doc-fr", 1.0, "y"], ["doc-en", 1.0, "x"]])
    # Unscored, as in queries.yaml, the order counts.
    with pytest.raises(AssertionError):
        check_rows(Step("RETURN 1", rows=[["a", 1.0], ["d", 1.0]]), [["d", 1.0], ["a", 1.0]], "")


def whole_floats(rows: list[Any], given: list[Any]) -> int:
    return check_rows(Step("RETURN 1", rows=rows), given, "", scored=True, whole_floats=True)


def test_held_for_whole_scores_an_integer_is_read_as_the_float_of_its_value_and_counted_and_nothing_else_is() -> None:
    rows = [["a", 1.0], ["d", 1.0], ["c", 0.800000011920929], ["b", 0.5], ["g", 0.0]]
    assert whole_floats(rows, [["d", 1], ["a", 1], ["c", 0.8], ["b", 0.5], ["g", 0]]) == 3
    # None given as an integer: the hold's issue is fixed, which the runner reports as a held step that passes.
    assert whole_floats(rows, [["a", 1.0], ["d", 1.0], ["c", 0.8], ["b", 0.5], ["g", 0.0]]) == 0
    # The step is still checked: other hits, an integer of another value, or an integer where one is expected, fail.
    for given in (
        [["a", 1], ["d", 1], ["c", 0.8], ["b", 0.5]],
        [["a", 1], ["d", 1], ["b", 0.5], ["c", 0.8], ["g", 0]],
        [["a", 1], ["d", 1], ["c", 1], ["b", 0.5], ["g", 0]],
    ):
        with pytest.raises(AssertionError):
            whole_floats(rows, given)
    assert whole_floats([["doc-en", 2, 1.0]], [["doc-en", 2, 1]]) == 1
    with pytest.raises(AssertionError):
        whole_floats([["doc-en", 2, 1.0]], [["doc-en", 2.0, 1]])
    # A tie run sorts alike whether its whole floats come back as integers or not, lists among them.
    assert (
        whole_floats(
            [[[0.0, 1.0, 0.0], "b", 1.0], [[0.6, 0.8, 0.0], "c", 1.0]],
            [[[0.6, 0.8, 0], "c", 1], [[0, 1, 0], "b", 1]],
        )
        == 6
    )
    # Without the hold, an integer is no float.
    with pytest.raises(AssertionError):
        scored([["b", 1.0]], [["b", 1]])
