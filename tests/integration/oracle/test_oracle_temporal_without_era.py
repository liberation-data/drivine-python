"""
The Cypher spec's temporal cases (tests/cypher/temporal.yaml) on an Oracle store without the functions that renumber a
year BC (see `OracleGraph.era`), as one an earlier version made, or whose user may not make a function, has: each
statement is compiled to renumber it inline, and gives the same rows (liberation-data/drivine#572). drivine4j's
CypherTemporalOracleWithoutEraTest of liberation-data/drivine4j#584.
"""

import dataclasses
from collections.abc import AsyncIterator
from typing import Any

import pytest

from drivine import (
    ConnectionProperties,
    DatabaseRegistry,
    PersistenceManager,
    PersistenceManagerFactory,
    QuerySpecification,
    cypher_statement,
)
from drivine.backend.oracle.oracle_graph import OracleGraph
from tests.cypher.cypher_spec import Case, skipped_for
from tests.integration.oracle.oracle_seed import ON_ORACLE
from tests.integration.oracle.test_oracle_nulls_equal import dropping
from tests.integration.test_cypher_spec import TEMPORAL, check
from tests.integration.test_cypher_spec import run as run_case

pytestmark = ON_ORACLE

GRAPH = "cy_no_era"
"""The graph the cases run on, whose era functions are dropped after its provider's first connection makes them."""

PLANNED_TOO_SLOWLY = "Temporal values from CALL"
"""
Renumbered inline, a statement of this case takes Oracle over a minute to plan, and its session keeps the PGA the plan
grew (#402): on CI the suite then ran out of PGA (ORA-04036). It is left out here; one CALL statement still runs inline
below.
"""

CASES = [it for it in TEMPORAL.cases if it.name != PLANNED_TOO_SLOWLY]


@pytest.fixture(scope="module")
async def without_era(
    registry: DatabaseRegistry, factory: PersistenceManagerFactory
) -> AsyncIterator[PersistenceManager]:
    """
    A manager of the graph: its provider makes the graph's functions on its first connection, and the era functions are
    dropped after it.
    """
    pm = factory.get("oracle")
    for statement in dropping(GRAPH):
        await pm.execute(QuerySpecification[Any](statement))
    if registry.registered("oracle_no_era") is None:
        properties = dataclasses.replace(ConnectionProperties.from_env("oracle"), default_graph_path=GRAPH)
        registry.builder().with_properties(properties).register("oracle_no_era")
    manager = factory.get("oracle_no_era")
    await manager.query(QuerySpecification[Any]("SELECT 1 FROM dual"))
    for function in (OracleGraph(GRAPH).era, OracleGraph(GRAPH).era_date):
        await pm.execute(QuerySpecification[Any](f"DROP FUNCTION {function}"))
    yield manager
    # Its sessions keep the PGA their inline plans grew (#402): ended, they free it for the suites after.
    provider = registry._providers.pop("oracle_no_era", None)
    if provider is not None:
        await provider.end()
    for statement in dropping(GRAPH):
        await pm.execute(QuerySpecification[Any](statement))


async def clear(pm: PersistenceManager) -> None:
    await pm.execute(QuerySpecification[Any](f"DELETE FROM {GRAPH}_node"))


PROBED = {
    "A duration divided, and its seconds written",
    "Arithmetic on temporal values read from the store",
}
"""
The cases that call the graph's temporal arithmetic function, which dropping the era functions leaves invalid: a
statement is compiled to call none of it then (drivine-python#602), and arithmetic on a temporal value read from the
store, of a kind the statement doesn't know, fails by name, as drivine4j holds it on Oracle
(liberation-data/drivine4j#418).
"""


PROBED_STEPS = {"A nanosecond past the microsecond": 16}
"""A case that works it out in one step alone, counted from 1: that step is held, and the case's others run (#418)."""

HELD_STEPS = {
    "A duration multiplied or divided by a number, as Neo4j works it out": (17, 20, 21, 22, 23, 24, 25, 27, 30, 31, 33),
}
"""
The steps of a case, counted from 1, that scale a duration read from the store: without the era functions the store's
temporal arithmetic function is left invalid, and each is refused by name (#418), as drivine4j holds the same steps
without the era functions (liberation-data/drivine4j#1004). Each is run and must fail so, so a hold is taken out once
the module works them out inline; the case's other steps are checked as usual, those of a duration worked out in the
statement (5, past 2^53 seconds, scaled by a float; 8, divided by a parameter of 0.0) among them.
"""


async def run_holding(pm: PersistenceManager, case: Case, held: tuple[int, ...]) -> None:
    """Each step of the case in turn: one of `held` must fail by name, as HELD_STEPS says; the rest are checked."""
    for index, step in enumerate(case.steps):
        if not step.runs_on("oracle"):
            continue
        skipped = skipped_for("temporal.yaml", case, index, "oracle")
        if skipped is not None:
            pytest.skip(f"{case.name}, step {index + 1}, is skipped on oracle for liberation-data/{skipped}")
        if index + 1 not in held:
            await check(pm, case, index, "oracle", "temporal.yaml")
            continue
        with pytest.raises(Exception, match="drivine4j#418"):  # noqa: PT011 - the store's failure, by its message
            await check(pm, case, index, "oracle", "temporal.yaml")


@pytest.mark.parametrize("case", CASES, ids=[it.name for it in CASES])
async def test_temporal_without_era(without_era: PersistenceManager, case: Case):
    await clear(without_era)
    if (steps := HELD_STEPS.get(case.name)) is not None:
        await run_holding(without_era, case, steps)
        return
    if (held := PROBED_STEPS.get(case.name)) is not None:
        others = [step for number, step in enumerate(case.steps, 1) if number != held]
        await run_case(without_era, "temporal.yaml", dataclasses.replace(case, steps=others))
        # What the others made is still there: the step itself is run after them, and is held only while it fails.
        try:
            await run_case(without_era, "temporal.yaml", dataclasses.replace(case, steps=[case.steps[held - 1]]))
        except Exception as error:
            assert "drivine4j#418" in str(error), error
            return
        pytest.fail("The held step passes without the era functions: take out the hold")
    if case.name not in PROBED:
        await run_case(without_era, "temporal.yaml", case)
        return
    try:
        await run_case(without_era, "temporal.yaml", case)
    except Exception:
        pytest.xfail("arithmetic on a temporal value read from the store fails without the function (drivine4j#418)")
    pytest.fail("A case calling the temporal arithmetic function passes without the era functions: take out the hold")


async def test_numbers_a_moment_returned_by_a_call_as_neo4j_does(without_era: PersistenceManager):
    await clear(without_era)
    await without_era.execute(
        QuerySpecification[Any](cypher_statement("CREATE (:CyTemporal {id: 'a', day: date('2024-03-15')})"))
    )
    assert await without_era.query(
        QuerySpecification[Any](
            cypher_statement("MATCH (n:CyTemporal) CALL { WITH n RETURN n.day AS d } RETURN (d + duration('P1D')).day")
        )
    ) == [16]


async def test_a_statement_that_would_call_the_era_functions_and_nulls_equal_is_compiled_to_call_only_nulls_equal(
    without_era: PersistenceManager,
):
    # The store keeps nulls_equal and not the era functions: a write that compares [null] with [1] gives null, as Cypher
    # does, and the year BC is renumbered inline.
    await clear(without_era)
    assert await without_era.query(
        QuerySpecification[Any](
            cypher_statement(
                "CREATE (n:CyTemporal {id: 'm', day: date('-0044-03-15') + duration('P1D')}) "
                "WITH n, [null] AS a, [1] AS b RETURN [coalesce(a = b, 'null'), toString(n.day)]"
            )
        )
    ) == [["null", "-0044-03-16"]]


async def test_the_store_has_no_era_function_to_call(without_era: PersistenceManager):
    # So each case above that reads or writes a year that may be BC was compiled again to renumber it inline.
    names = ", ".join(f"'{it.upper()}'" for it in (OracleGraph(GRAPH).era, OracleGraph(GRAPH).era_date))
    assert (
        await without_era.get_one(
            QuerySpecification[Any](f"SELECT COUNT(*) FROM user_objects WHERE object_name IN ({names})")
        )
        == 0
    )
