"""
The search spec's runner (tests/cypher/search_spec.py), with no store: a held step must still fail, by an assertion or
as the store fails, and the runner's own crash is not taken for it; a hold must name a case, steps and stores the file
has, and HELD with NOT_HELD be just what `today` says; a key, store or bar the runner doesn't know fails at once; `ids`
is a set and `ranked` an order; and the ranking's measure and bars. drivine4j's SearchSpecTest, ported.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import pytest

from tests.cypher import search_spec
from tests.cypher.cypher_spec import read
from tests.cypher.search_spec import (
    HELD,
    NOT_HELD,
    STORES,
    Agreement,
    Bar,
    Case,
    Hold,
    Ranking,
    Search,
    Step,
    StoreFailed,
    check_case,
    check_holds,
    named,
)

SPEC = search_spec.load()
SEARCH = Search("Doc", ("body",), "kiwi", 50)
STEP = Step(SEARCH, ids=("a", "b"))
HELD_ON_SQL = {"a case": [Hold("liberation-data/drivine4j#1", ("sql",), (1,))]}


def run(
    step: Step, store: str, hits: Callable[[], list[str]], held: Mapping[str, Sequence[Hold]] | None = None
) -> None:
    """Runs a case of `step` alone on `store`, its search giving `hits`."""
    check_case(Case("a case", (step,)), store, lambda _: hits(), held or {})


def failing(message: str) -> Callable[[], list[str]]:
    def hits() -> list[str]:
        raise StoreFailed(RuntimeError(message))

    return hits


def not_run() -> list[str]:
    raise AssertionError("not run")


def test_ids_are_a_set_and_ranked_an_order() -> None:
    run(STEP, "neo4j", lambda: ["b", "a"])
    with pytest.raises(AssertionError):
        run(STEP, "neo4j", lambda: ["a"])
    ranked = Step(SEARCH, ranked=("a", "b"))
    run(ranked, "neo4j", lambda: ["a", "b"])
    with pytest.raises(AssertionError):
        run(ranked, "neo4j", lambda: ["b", "a"])


def test_an_error_step_must_fail_with_its_message() -> None:
    refused = Step(SEARCH, error="Refused")
    run(refused, "neo4j", failing("Refused"))
    with pytest.raises(AssertionError):
        run(refused, "neo4j", failing("Other"))
    with pytest.raises(AssertionError):
        run(refused, "neo4j", lambda: [])


def test_a_held_step_that_passes_fails_the_case_naming_the_step_and_its_issue() -> None:
    with pytest.raises(AssertionError, match=r"a case: step 1 \(liberation-data/drivine4j#1\) held on oracle-text"):
        run(STEP, "oracle-text", lambda: ["a", "b"], HELD_ON_SQL)


def test_a_held_step_that_gives_other_hits_or_that_the_store_fails_is_held() -> None:
    run(STEP, "postgres", lambda: ["a"], HELD_ON_SQL)
    run(STEP, "oracle", failing("ORA-29902"), HELD_ON_SQL)
    run(Step(SEARCH, error="Refused"), "sqlite", lambda: ["a"], HELD_ON_SQL)


def test_a_held_step_does_not_hide_the_runners_own_crash() -> None:
    def crash() -> list[str]:
        raise KeyError("no such column")

    with pytest.raises(KeyError):
        run(STEP, "postgres", crash, HELD_ON_SQL)


def test_a_step_is_held_only_on_the_stores_its_hold_names_and_runs_only_where_only_and_except_leave() -> None:
    with pytest.raises(AssertionError):
        run(STEP, "neo4j", lambda: ["a"], HELD_ON_SQL)
    run(dataclasses.replace(STEP, except_=("graph",)), "memgraph", not_run)
    run(dataclasses.replace(STEP, only=("oracle-text",)), "oracle", not_run)


def test_a_store_the_file_has_not_fails_at_once() -> None:
    with pytest.raises(ValueError, match="no store oracletext"):
        run(STEP, "oracletext", not_run)


def test_a_hold_naming_a_step_a_case_or_a_store_the_file_has_not_fails_at_once() -> None:
    spec = dataclasses.replace(SPEC, cases=(Case("a case", (STEP,)),))
    with pytest.raises(ValueError, match=r"a case has no step \[2\] to hold: it has 1"):
        check_holds(spec, {"a case": [Hold("#1", ("sql",), (2,))]})
    with pytest.raises(ValueError, match='no case "another case" to hold'):
        check_holds(spec, {"another case": [Hold("#1", ("sql",))]})
    with pytest.raises(ValueError, match=r"\['oracletext'\]"):
        check_holds(spec, {"a case": [Hold("#1", ("oracletext",))]})


def test_the_holds_here_name_cases_steps_and_stores_the_spec_has() -> None:
    check_holds(SPEC)
    check_holds(SPEC, NOT_HELD)


def step_entries(**entries: Any) -> dict[str, Any]:
    return {"search": {"label": "Doc", "properties": ["body"], "query": "kiwi", "topK": 50}, **entries}


def test_a_step_gives_one_of_ids_ranked_and_error() -> None:
    with pytest.raises(ValueError, match="one of ids, ranked and error"):
        Step.of(step_entries())
    with pytest.raises(ValueError, match="one of ids, ranked and error"):
        Step.of(step_entries(ids=[], error="Refused"))


def test_a_key_the_runner_doesnt_know_or_a_store_or_group_no_step_can_run_on_fails_at_once() -> None:
    with pytest.raises(ValueError, match="unordered"):
        Step.of(step_entries(ids=[], unordered=True))
    with pytest.raises(ValueError, match="oracletext"):
        Step.of(step_entries(ids=[], only=["oracletext"]))
    with pytest.raises(ValueError, match="neptune"):
        Step.of(step_entries(ids=[], **{"except": ["neptune"]}))


def test_each_store_a_search_runs_on_has_one_bar_and_the_corpus_has_a_node_for_each_id_the_ranking_names() -> None:
    ranking = SPEC.ranking
    for store in STORES:
        assert ranking.bar(store) is not None, store
    ids = {it["id"] for it in ranking.rows()}
    assert {it for _, neo4j in ranking.queries for it in neo4j} <= ids


def test_the_bar_for_neo4j_holds_its_recording_and_a_bar_naming_no_store_or_a_second_bar_fails_at_once() -> None:
    ranking = SPEC.ranking
    # Neo4j is held to full agreement with its own recording, so an image that has drifted from it fails.
    neo4j = ranking.bar("neo4j")
    assert neo4j is not None and neo4j.stores == ("neo4j",)
    assert neo4j.same_top == sum(1 for _, hits in ranking.queries if hits)
    recorded = ranking.agreement({query: hits for query, hits in ranking.queries})
    assert recorded.same_top == neo4j.same_top and recorded.overlap >= neo4j.overlap
    entries = read("search.yaml")["ranking"]
    for bar in ({"stores": ["neo4j"], "sameTop": 1, "overlap": 1.0}, {"stores": ["sql"], "sameTop": 1, "overlap": 1.0}):
        with pytest.raises(ValueError, match="more than one bar"):
            Ranking.of({**entries, "bars": [*entries["bars"], bar]})
    with pytest.raises(ValueError, match="neptune"):
        Bar.of({"stores": ["neptune"], "sameTop": 1, "overlap": 1.0})


def test_the_ranking_counts_the_same_top_hit_and_the_mean_overlap_over_the_queries_neo4j_gives_hits_for() -> None:
    ranking = SPEC.ranking
    neo4j = {query: list(hits) for query, hits in ranking.queries}
    hits = [it for it in neo4j.values() if it]
    asked = len(hits)
    # Neo4j's own ranking agrees with itself: every top hit, and each query's every hit, of five or fewer.
    assert ranking.agreement(neo4j) == Agreement(asked, sum(len(it) for it in hits) / asked, asked)
    assert ranking.agreement({query: it[::-1] for query, it in neo4j.items()}).same_top == 0
    assert ranking.agreement(dict.fromkeys(neo4j, [])) == Agreement(0, 0.0, asked)


def held(case: Case, index: int, stores: Sequence[str], issue: str) -> list[tuple[str, int, str, str]]:
    """Each store of `stores` the step at `index` runs on, by case and step, and the issue, as `owner/repo#n`."""
    found = re.search(r"[\w-]+/[\w-]+#\d+", issue)
    return [
        (case.name, index + 1, store, found.group() if found else issue)
        for store in sorted(STORES)
        if named(stores, store) and case.steps[index].runs_on(store)
    ]


def test_held_holds_each_step_on_each_store_its_today_names_for_the_same_issue_and_no_other() -> None:
    """HELD, with the steps drivine-python passes (NOT_HELD), is every step `today` names, store by store."""
    cases = {it.name: it for it in SPEC.cases}
    entries = {it["name"]: it for it in read("search.yaml")["cases"]}
    today = [
        it
        for name, case in cases.items()
        for index, step in enumerate(entries[name]["steps"])
        for each in step.get("today") or ()
        for it in held(case, index, each["stores"], each.get("issue") or "unfiled")
    ]
    holds = [
        it
        for name, case_holds in (*HELD.items(), *NOT_HELD.items())
        for hold in case_holds
        for step in hold.steps or range(1, len(cases[name].steps) + 1)
        for it in held(cases[name], step - 1, hold.on, hold.issue)
    ]
    assert sorted(today) == sorted(holds)
