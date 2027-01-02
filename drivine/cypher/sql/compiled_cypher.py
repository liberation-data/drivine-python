from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CompiledCypher:
    """
    A Cypher statement as SQL: the statement, and the values its parameters are bound to. Where the statement must be
    readied first, `setup` holds the statements that ready it, each run before it, in order, with no parameters: on
    Postgres, the function a statement that writes is compiled to, which psycopg sends apart from the statement that
    calls it, as a statement with parameters is one command.

    `calls_stored_nulls_equal` says whether the statement calls the functions an Oracle graph is made with that the
    compiler's `nullsEqualStored` flag gates, `<graph>_nulls_equal`, and `<graph>_text_float`, which `toFloat()` of a
    text calls (drivine-cypher-spec#624), which a store made by an earlier version, or by a user who may not make a
    function, may not have: see OracleGraph.functions, the shared module's. `calls_stored_era` says the same of the
    functions it renumbers a year that may be BC by, `<graph>_era` and `<graph>_era_date`, and
    `calls_stored_temporal_arithmetic` of those the compiler's `temporalArithmeticStored` flag gates:
    `<graph>_temporal_arith`, and `<graph>_list_text`, which `toString()` of a list of open kind calls.
    `calls_stored_fail` says whether it, or a statement run before it, calls `<graph>_fail`, which a refusal as a row
    reaches it calls on Postgres and Oracle where the compiler is asked to (drivine-cypher-spec#400).
    `calls_stored_casing` says whether it calls an Oracle graph's functions of casing, `<graph>_lower`,
    `<graph>_lower_short`, `<graph>_upper` and `<graph>_upper_short`, which `toLower()` and `toUpper()` call where the
    compiler's `casingStored` flag is on (drivine-cypher-spec#919).

    `non_finite` says whether the statement was given NaN or an infinity, so its rows may hold the numbers that stand
    for them, as drivine4j's compiler writes them on Postgres: see postgres_non_finite. The shared compiler says it of
    a statement given one (liberation-data/drivine#673).

    `raises_floor` says, on SQLite, that the statement writes and may write a moment in a time zone by name, which an
    earlier Drivine would write back at its offset alone, its zone lost: the connection raises the store's write floor
    first, in the statement's transaction, so that earlier Drivine is refused its updates there
    (drivine-cypher-spec#255, see SqliteSession.raise_floor).
    """

    sql: str
    parameters: dict[str, Any]
    setup: tuple[str, ...] = ()
    calls_stored_nulls_equal: bool = False
    calls_stored_era: bool = False
    calls_stored_temporal_arithmetic: bool = False
    calls_stored_fail: bool = False
    calls_stored_casing: bool = False
    non_finite: bool = False
    raises_floor: bool = False
