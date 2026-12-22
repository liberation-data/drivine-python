"""
A Cypher statement written for a graph engine runs on a SQL store, compiled to its SQL, and gives the same rows: each
case of the Cypher spec (tests/cypher, see its README.md) is a test of its own on Neo4j, Postgres, Oracle and
SQLite.
queries.yaml reads the graph it writes, written again before each case; writes.yaml and temporal.yaml start from an
empty graph. refusals.yaml is compiled with no store, by tests/unit/test_cypher_refusals.py.
"""

import textwrap
from typing import Any

import pytest

from drivine import DatabaseType, PersistenceManager, QuerySpecification
from drivine.backend.cypher import quote_name
from drivine.query.statement import cypher_statement
from tests.cypher.cypher_spec import (
    HELD_FAILURES,
    SCORED,
    Case,
    check_rows,
    expanded,
    failure_matches,
    held_for,
    held_passes,
    load,
    may_pass,
    skipped_for,
    whole_floats_for,
)

NAMES = {
    DatabaseType.NEO4J: "neo4j",
    DatabaseType.POSTGRES: "postgres",
    DatabaseType.ORACLE: "oracle",
    DatabaseType.SQLITE: "sqlite",
}
"""The name a step gives each store by."""

QUERIES = load("queries.yaml")
WRITES = load("writes.yaml")
TEMPORAL = load("temporal.yaml")


async def query(pm: PersistenceManager, cypher: str, parameters: dict[str, Any] | None = None) -> list[Any]:
    statement = cypher_statement(textwrap.dedent(cypher).strip())
    return await pm.query(QuerySpecification[Any](statement).bind(parameters))


RESET: set[int] = set()
"""The Neo4j managers whose constraints and indexes `clear` has dropped, once for the run: see `clear`."""


async def clear(pm: PersistenceManager) -> None:
    """
    Removes every node and relationship, as the other tests clear the graph: the spec's statements match its labels
    (`:Person`) where they don't name the one its nodes share (`:CyTest`), so another test's nodes would be found. On
    Neo4j, the first time, every constraint and index but its token lookups goes too, as drivine4j's
    `TestCleanup.resetGraph` empties the graph for its spec: Neo4j's `db.labels()` lists a label an index or a
    constraint names, as another test's vector index on `:SizedTest`, though no node has it.
    """
    if pm.type is DatabaseType.NEO4J:
        if id(pm) not in RESET:
            # Constraints first: a uniqueness constraint owns its index, which is not dropped while it holds it.
            for name in await pm.query(QuerySpecification[str]("SHOW CONSTRAINTS YIELD name RETURN name")):
                await pm.execute(QuerySpecification(f"DROP CONSTRAINT {quote_name(name)} IF EXISTS"))
            shown = "SHOW INDEXES YIELD name, type WHERE type <> 'LOOKUP' RETURN name"
            for name in await pm.query(QuerySpecification[str](shown)):
                await pm.execute(QuerySpecification(f"DROP INDEX {quote_name(name)} IF EXISTS"))
            RESET.add(id(pm))
        await pm.execute(QuerySpecification("MATCH (n) DETACH DELETE n"))
    else:
        await pm.execute(QuerySpecification("DELETE FROM drivine_edge"))
        await pm.execute(QuerySpecification("DELETE FROM drivine_node"))


async def run(pm: PersistenceManager, file: str, case: Case) -> None:
    """
    Each step of the case of the spec file that runs on the store, in turn: its rows checked, or its failure. A step
    held on the store (`HELD`) must fail, until its port lands, unless it may pass there too; one skipped on it skips
    the rest of the case. One held where the store gives a whole float as an integer (`Hold.whole_floats`) is checked
    with each such integer read as the float, and must give one, so the steps after it are checked too.
    """
    store = NAMES[pm.type]
    for index, step in enumerate(case.steps):
        if not step.runs_on(store):
            continue
        skipped = skipped_for(file, case, index, store)
        if skipped is not None:
            pytest.skip(f"{case.name}, step {index + 1}, is skipped on {store} for liberation-data/{skipped}")
        whole = whole_floats_for(file, case, index, store)
        if whole is not None:
            if not await check(pm, case, index, store, file, whole_floats=True):
                pytest.fail(held_passes(file, case, index, store, whole))
            continue
        issue = held_for(file, case, index, store)
        if issue is None:
            await check(pm, case, index, store, file)
            continue
        try:
            await check(pm, case, index, store, file)
        except HELD_FAILURES:
            # Held, as liberation-data/drivine-python#<issue> has it.
            continue
        if not may_pass(file, case, index, store):
            pytest.fail(held_passes(file, case, index, store, issue))


async def check(
    pm: PersistenceManager, case: Case, index: int, store: str, file: str, whole_floats: bool = False
) -> int:
    """
    The step at `index` of the case of the spec file run on the store: its rows checked, as the file's are compared
    (see `check_rows`), or its failure. Returns how many integers were read as the floats the step expects, where
    `whole_floats`.
    """
    step = case.steps[index]
    where = f"{case.name}, step {index + 1}, on {store}: {step.cypher.strip()}"
    parameters = expanded(step.parameters)
    if step.error is not None:
        with pytest.raises(Exception) as failed:  # noqa: PT011
            await query(pm, step.cypher, parameters)
        assert failure_matches(step, failed.value), f"{where}\nexpected: {step.error}\nactual:   {failed.value}"
        return 0
    rows = await query(pm, step.cypher, parameters)
    return check_rows(step, rows, where, scored=file in SCORED, whole_floats=whole_floats)


@pytest.mark.parametrize("case", QUERIES.cases, ids=[it.name for it in QUERIES.cases])
async def test_queries(cypher_pm: PersistenceManager, case: Case):
    await clear(cypher_pm)
    await query(cypher_pm, QUERIES.graph or "")
    await run(cypher_pm, "queries.yaml", case)


@pytest.mark.parametrize("case", WRITES.cases, ids=[it.name for it in WRITES.cases])
async def test_writes(cypher_pm: PersistenceManager, case: Case):
    await clear(cypher_pm)
    await run(cypher_pm, "writes.yaml", case)


@pytest.mark.parametrize("case", TEMPORAL.cases, ids=[it.name for it in TEMPORAL.cases])
async def test_temporal(cypher_pm: PersistenceManager, case: Case):
    await clear(cypher_pm)
    await run(cypher_pm, "temporal.yaml", case)
