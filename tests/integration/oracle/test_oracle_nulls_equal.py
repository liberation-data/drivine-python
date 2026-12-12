"""
The function an Oracle graph is made with, `<graph>_nulls_equal`, which a compiled Cypher statement compares two lists
or maps that may hold a null by, and what happens where a store has none (#188): drivine4j's OracleFreshGraphTest and
CypherWriteOracleTest of liberation-data/drivine4j#323, with #337's form of the concurrent test.
"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest

from drivine import ConnectionProperties, QuerySpecification, cypher_statement
from drivine.backend.oracle import oracle_stored_functions
from drivine.backend.oracle.oracle_graph import OracleGraph
from drivine.backend.oracle.oracle_stored_functions import OracleStoredFunctions
from drivine.connection.oracle.oracle_connection import OracleConnection
from drivine.connection.oracle.oracle_connection_provider import OracleConnectionProvider
from tests.integration.oracle.oracle_seed import ON_ORACLE

pytestmark = ON_ORACLE

WRITE = (
    "CREATE (n:CyWrite) WITH n, [null] AS a, [1] AS b, [null] AS c "
    "RETURN [coalesce(a = b, 'null'), coalesce(a = c, 'null')]"
)
"""A statement that writes, comparing a pair that differs as JSON and a pair that is the same, both holding a null."""

READ = "WITH [null] AS a, [1] AS b, [null] AS c RETURN [coalesce(a = b, 'null'), coalesce(a = c, 'null')]"
"""The same comparisons in a read."""


def properties() -> ConnectionProperties:
    return ConnectionProperties.from_env("oracle")


def connect_string() -> str:
    it = properties()
    return f"{it.host}:{it.port or 1521}/{it.database_name}"


def provider_for(graph: str, user: str | None = None, password: str | None = None) -> OracleConnectionProvider:
    """A provider of its own pool for the graph `graph`, as the test user unless another is named."""
    it = properties()
    return OracleConnectionProvider(
        f"nulls-{graph}", connect_string(), user or it.user_name, password or it.password, graph=graph
    )


async def run(statements: list[str], user: str | None = None, password: str | None = None) -> None:
    """Runs `statements` in a session of its own, outside any graph, as the test user unless another is named."""
    provider = provider_for("drivine", user, password)
    pool = provider._pool_of()
    connection = await pool.acquire()
    try:
        cursor = connection.cursor()
        try:
            for statement in statements:
                await cursor.execute(statement)
        finally:
            cursor.close()
    finally:
        await pool.release(connection)
        await provider.end()


async def answer(sql: str) -> Any:
    """The one value the query `sql` gives, asked in a session of its own outside any graph."""
    provider = provider_for("drivine")
    pool = provider._pool_of()
    connection = await pool.acquire()
    try:
        cursor = connection.cursor()
        try:
            await cursor.execute(sql)
            row = await cursor.fetchone()
        finally:
            cursor.close()
    finally:
        await pool.release(connection)
        await provider.end()
    return row[0] if row else None


def dropping(graph: str) -> list[str]:
    """What drops the graph `graph`'s store, all its functions among it (see `OracleGraph.functions`)."""
    functions = [it.split("(", 1)[0].split()[-1] for it in OracleGraph(graph).functions]
    return [
        f"DROP PROPERTY GRAPH IF EXISTS {graph}",
        f"DROP TABLE IF EXISTS {graph}_edge PURGE",
        f"DROP TABLE IF EXISTS {graph}_node PURGE",
        f"DROP TABLE IF EXISTS {graph}_schema PURGE",
        *(f"DROP FUNCTION IF EXISTS {it}" for it in functions),
    ]


async def cypher(provider: OracleConnectionProvider, text: str) -> list[Any]:
    connection = await provider.connect()
    try:
        return await connection.query(QuerySpecification[Any](cypher_statement(text)))
    finally:
        await connection.release()


@pytest.fixture
def forgetting(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """
    Nothing remembered of any session: a session found to call a function is remembered for the process, and these
    tests take the function away.
    """
    monkeypatch.setattr(OracleStoredFunctions, "_callable", set())
    monkeypatch.setattr(OracleStoredFunctions, "_absent", {})
    monkeypatch.setattr(OracleStoredFunctions, "_warned", set())
    yield


@pytest.fixture
async def graph(request: pytest.FixtureRequest, forgetting: None) -> AsyncIterator[str]:
    """A graph of the test's own, dropped before and after it."""
    name = f"nulls_{request.node.name.removeprefix('test_')[:24]}"
    await run(dropping(name))
    yield name
    await run(dropping(name))


async def test_the_graph_is_made_with_the_function_which_answers_as_cypher_would(graph: str):
    await run([OracleGraph(graph).ensuring])
    f = OracleGraph(graph).nulls_equal
    compared = (
        f"NVL(TO_CHAR({f}(JSON('[null]'), JSON('[1]'))), 'null') || ',' || "
        f"TO_CHAR({f}(JSON('[1, null]'), JSON('[2, null]'))) || ',' || "
        f"TO_CHAR({f}(JSON('{{\"x\": [1]}}'), JSON('{{\"x\": [1]}}')))"
    )
    assert await answer(f"SELECT {compared} FROM DUAL") == "null,0,1"


async def test_a_function_of_the_graphs_name_that_is_not_valid_is_made_again(graph: str):
    f = OracleGraph(graph).nulls_equal
    await run(
        [
            f"BEGIN EXECUTE IMMEDIATE 'CREATE OR REPLACE FUNCTION {f} RETURN NUMBER IS BEGIN RETURN nope; END;'; "
            "EXCEPTION WHEN OTHERS THEN NULL; END;"
        ]
    )
    await run([OracleGraph(graph).ensuring])
    assert await answer(f"SELECT TO_CHAR({f}(JSON('[1, null]'), JSON('[2, null]'))) FROM DUAL") == "0"


async def test_a_user_who_may_not_make_a_function_has_the_graph_made_without_it_and_a_statement_compiled_to_call_none(
    graph: str,
):
    # Making a function takes CREATE PROCEDURE, which this user lacks (ORA-01031). The test container's system user
    # has the test user's password.
    user = "drivine_no_procedure"
    password = properties().password or ""
    await run(
        [
            f"DROP USER IF EXISTS {user} CASCADE",
            f'CREATE USER {user} IDENTIFIED BY "{password}" DEFAULT TABLESPACE users QUOTA UNLIMITED ON users',
            f"GRANT CREATE SESSION, CREATE TABLE, CREATE SEQUENCE, CREATE PROPERTY GRAPH TO {user}",
        ],
        "system",
        password,
    )
    restricted = provider_for(graph, user, password)
    try:
        assert await cypher(restricted, WRITE) == [[False, "null"]]
        assert await cypher(restricted, READ) == [["null", "null"]]
        # A year BC is renumbered inline, as before the store kept its era functions (liberation-data/drivine#572).
        assert await cypher(
            restricted,
            "RETURN [toString(date('0001-01-01') - duration('P1D')), toString(date('-0044-03-15') + duration('P1D')), "
            "date('-0044-03-15').year]",
        ) == [["0000-12-31", "-0044-03-16", -44]]
        assert await cypher(
            restricted, "CREATE (n:CyTemporal {day: date('-0044-03-15') + duration('P1D')}) RETURN toString(n.day)"
        ) == ["-0044-03-16"]
        connection = await restricted.connect()
        try:
            functions = ", ".join(f"'{graph.upper()}_{it}'" for it in ("NULLS_EQUAL", "ERA", "ERA_DATE"))
            made = await connection.query(
                QuerySpecification[Any](
                    'SELECT object_name AS "name" FROM user_objects '
                    f"WHERE object_name IN ('{graph.upper()}_NODE', {functions})"
                )
            )
        finally:
            await connection.release()
        assert made == [f"{graph.upper()}_NODE"]
    finally:
        await restricted.end()
        await run([f"DROP USER IF EXISTS {user} CASCADE"], "system", password)


async def test_a_store_without_the_function_compares_as_before_until_the_graph_is_ensured_again(graph: str):
    # A store an earlier version made: the first connection makes the graph, the function with it, which is then taken
    # away.
    provider = provider_for(graph)
    try:
        await cypher(provider, "RETURN 1")
        await run([f"DROP FUNCTION {OracleGraph(graph).nulls_equal}"])
        assert await cypher(provider, WRITE) == [[False, "null"]]
        # A read declares the function itself.
        assert await cypher(provider, READ) == [["null", "null"]]
        # A pool made again ensures the graph again, and the session is asked again at once.
        await provider.end()
        assert await cypher(provider, WRITE) == [["null", "null"]]
    finally:
        await provider.end()


async def test_a_store_without_the_texts_float_calls_neither_until_the_graph_is_ensured_again(graph: str):
    # A store ensured before drivine-cypher-spec#624 has nulls_equal and not <graph>_text_float, which the same flag
    # gates: a statement that writes calls neither, and a read declares both. Drivine for TypeScript's
    # OracleNullsEqual.spec, ported.
    provider = provider_for(graph)
    written = (
        "CREATE (n:CyWrite {s: '1_000'}) WITH n, [null] AS a, [1] AS b RETURN [coalesce(a = b, 'null'), toFloat(n.s)]"
    )
    try:
        await cypher(provider, "RETURN 1")
        await run([f"DROP FUNCTION {graph}_text_float"])
        # The narrow read of a statement that writes: a text that isn't a plain decimal is null.
        assert await cypher(provider, written) == [[False, None]]
        assert await cypher(provider, "MATCH (n:CyWrite {s: '1_000'}) RETURN toFloat(n.s) LIMIT 1") == [1000]
        # A pool made again ensures the graph again, and the session is asked again at once.
        await provider.end()
        assert await cypher(provider, written) == [["null", 1000]]
    finally:
        await provider.end()


@pytest.mark.async_only
async def test_sessions_that_make_the_function_at_once_while_others_call_it_all_succeed(graph: str):
    # #270: two pools first ensuring a graph whose function is missing both run CREATE OR REPLACE FUNCTION. The sessions
    # are opened once, before the rounds, as drivine4j#337 opens them: a round's worth of new sessions each time is more
    # than a listener may hand out, and has nothing to do with the race. Reused sessions are what a pool hands out, and
    # after the first round each caller holds a cursor on the function dropped since, so the rounds after it are the
    # harder case, not an easier one.
    await run([OracleGraph(graph).ensuring])
    f = OracleGraph(graph).nulls_equal
    era, era_date = OracleGraph(graph).era, OracleGraph(graph).era_date
    ensuring = OracleGraph(graph).ensuring
    provider = provider_for(graph)
    pool = provider._pool_of()
    sessions: list[Any] = []
    try:
        # Opened inside the try, so the ones opened before one that is refused are still closed.
        for _ in range(6):
            sessions.append(await pool.acquire())

        async def at_once(i: int, session: Any) -> None:
            cursor = session.cursor()
            try:
                if i % 2 == 0:
                    await cursor.execute(ensuring)
                    return
                for _ in range(20):
                    try:
                        await cursor.execute(f"SELECT {f}(JSON('[1, null]'), JSON('[2, null]')) FROM DUAL")
                        await cursor.fetchall()
                    except Exception as error:
                        # The function dropped, or being made: called while another session makes it.
                        if getattr(error.args[0] if error.args else None, "code", None) not in (904, 6575):
                            raise
            finally:
                cursor.close()

        for _ in range(15):
            # The era functions too (liberation-data/drivine#572), made by the same sessions at once.
            await run([f"DROP FUNCTION {it}" for it in (f, era, era_date)])
            outcomes = await asyncio.gather(*(at_once(i, it) for i, it in enumerate(sessions)), return_exceptions=True)
            assert [it for it in outcomes if it is not None] == []
            assert await answer(f"SELECT TO_CHAR({f}(JSON('[1, null]'), JSON('[2, null]'))) FROM DUAL") == "0"
            assert await answer(f"SELECT {era}('0000-01-01') || ',' || {era_date}('-0001-01-01') FROM DUAL") == (
                "-0001-01-01,0000-01-01"
            )
    finally:
        for session in sessions:
            await pool.release(session)
        await provider.end()


# Whether a session may call the function, asked of a real session of a store whose function each test makes or takes
# away.


async def session_of(provider: OracleConnectionProvider) -> OracleConnection:
    connection = await provider.connect()
    assert isinstance(connection, OracleConnection)
    return connection


async def test_a_session_found_to_call_no_function_is_not_asked_again_until_a_minute_passes(
    graph: str, monkeypatch: pytest.MonkeyPatch
):
    # A store without the function would otherwise pay a query and a second compile on every statement.
    provider = provider_for(graph)
    connection = await session_of(provider)
    try:
        await run([f"DROP FUNCTION {OracleGraph(graph).nulls_equal}"])
        assert not await connection._calls_nulls_equal()
        await run(OracleGraph(graph).functions)
        assert not await connection._calls_nulls_equal(), "a session found to call none is remembered"
        later = oracle_stored_functions.clock() + OracleStoredFunctions.ABSENT_FOR + 1
        monkeypatch.setattr(oracle_stored_functions, "clock", lambda: later)
        assert await connection._calls_nulls_equal(), "and asked again once the minute has passed"
    finally:
        await connection.release()
        await provider.end()


async def test_a_function_that_is_not_valid_is_taken_as_missing(graph: str):
    # Calling it gives ORA-06575.
    provider = provider_for(graph)
    connection = await session_of(provider)
    try:
        await run(
            [
                f"CREATE OR REPLACE FUNCTION {OracleGraph(graph).nulls_equal}(a JSON, b JSON) RETURN NUMBER IS "
                "BEGIN RETURN nope; END;"
            ]
        )
        assert not await connection._calls_nulls_equal()
    finally:
        await connection.release()
        await provider.end()


async def test_a_function_that_fails_for_another_reason_than_not_being_there_is_not_taken_as_missing(graph: str):
    # Only the errors of a function there is none of (ORA-00904, ORA-06575…) mean none: this one, like a connection
    # lost, is reported.
    import oracledb

    provider = provider_for(graph)
    connection = await session_of(provider)
    try:
        await run(
            [
                f"CREATE OR REPLACE FUNCTION {OracleGraph(graph).nulls_equal}(a JSON, b JSON) RETURN NUMBER IS "
                "BEGIN RAISE_APPLICATION_ERROR(-20001, 'failed'); END;"
            ]
        )
        with pytest.raises(oracledb.DatabaseError) as raised:
            await connection._calls_nulls_equal()
        assert raised.value.args[0].code == 20001
    finally:
        await connection.release()
        await provider.end()
