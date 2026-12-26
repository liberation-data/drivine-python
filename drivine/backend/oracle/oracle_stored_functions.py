from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import ClassVar, Literal

from drivine.backend.sql.missing_store_function import list_text_name
from drivine.backend.store_statements import store_statements
from drivine.drivine_error import DrivineError

logger = logging.getLogger("drivine.oracle")

clock: Callable[[], float] = time.monotonic
"""
Seconds, as `time.monotonic` counts them, by which OracleStoredFunctions remembers a session that calls no function:
replaced by a test that lets ABSENT_FOR pass.
"""


def nulls_equal_name(graph: str) -> str:
    """The function the store keeps beside the graph `graph`'s tables that compares two values that may hold a null."""
    return f"{graph}_nulls_equal"


def text_float_name(graph: str) -> str:
    """
    The function the store keeps beside the graph `graph`'s tables that reads a text in `toFloat()` as Neo4j does
    (drivine-cypher-spec#624): the compiler calls it on nulls_equal's flag.
    """
    return f"{graph}_text_float"


def era_name(graph: str) -> str:
    """
    The function the store keeps beside the graph `graph`'s tables that renumbers the year of an ISO text as Oracle
    does: the shared module's, made with the graph (see OracleGraph.functions).
    """
    return f"{graph}_era"


def era_date_name(graph: str) -> str:
    """
    The function the store keeps beside the graph `graph`'s tables that renumbers the year Oracle writes as ISO 8601
    does: the shared module's, made with the graph (see OracleGraph.functions).
    """
    return f"{graph}_era_date"


def temporal_key_name(graph: str) -> str:
    """
    The function the store keeps beside the graph `graph`'s tables that gives a temporal value's key, by which it is
    compared and ordered: one of the era functions, the shared module's, made with the graph (see OracleGraph.functions).
    """
    return f"{graph}_temporal_key"


def temporal_arithmetic_name(graph: str) -> str:
    """
    The function the store keeps beside the graph `graph`'s tables that works out `+`, `-`, `*` and `/` of a temporal
    value read from the store: the shared module's, made with the graph (see OracleGraph.functions).
    """
    return f"{graph}_temporal_arith"


def fail_name(graph: str) -> str:
    """
    The function the store keeps beside the graph `graph`'s tables that fails a statement with the compiler's message
    as a row reaches a refusal (drivine-cypher-spec#400): the shared module's, made with the graph.
    """
    return f"{graph}_fail"


def casing_names(graph: str) -> list[str]:
    """
    The functions the store keeps beside the graph `graph`'s tables that upper and lower a text as compiled `toUpper()`
    and `toLower()` do, Java's casing (drivine-cypher-spec#919): over a CLOB and over a VARCHAR2 each, the shared
    module's, made with the graph. `<graph>_lower` is the one a save and a fill lower a copy by (see lower_copies).
    """
    return [f"{graph}_lower", f"{graph}_lower_short", f"{graph}_upper", f"{graph}_upper_short"]


StoredFunction = Literal["nulls_equal", "era", "temporal_arithmetic", "fail", "casing"]
"""
Which of a graph's stored functions a session is asked of: `<graph>_nulls_equal`, the era functions together,
`<graph>_temporal_arith`, `<graph>_fail`, or the functions of casing together. Each is asked of apart, as a store made
by an earlier version may have one and not another.
"""


NO_FUNCTION = frozenset({904, 942, 1031, 6575})
"""
The errors calling a function there is none of gives: ORA-00904 where there is none, or none the session may call
(Oracle says the same of one it may not execute, and of a synonym for one that is gone), ORA-06575 where it is not
valid, and ORA-00942 or ORA-01031 where something it reads is not granted. Any other error, a connection lost among
them, is the statement's to report.
"""


def is_missing(error: BaseException) -> bool:
    """Whether `error`, raised calling the function, says the session has no function it may call: see NO_FUNCTION."""
    detail = error.args[0] if error.args else None
    return getattr(detail, "code", None) in NO_FUNCTION


class OracleStoredFunctions:
    """
    Whether a session may call the functions a graph's store keeps beside its tables (see `OracleGraph.functions`). A
    store made by an earlier version lacks those added since until the graph is ensured again, and a user who may not
    make a function (`CREATE PROCEDURE`) has none at all: a Cypher statement is then compiled to call none of those it
    lacks, and a statement of the query DSL that calls one is refused; a warning says so once for each graph and
    function. drivine4j's `OracleStoredFunctions`.

    Asked only by a statement that would call one (see `OracleConnection`), which calls the function to find out:
    `<graph>_nulls_equal` and `<graph>_text_float` together by `check`, `<graph>_era`, `<graph>_era_date` and
    `<graph>_temporal_key` together by `era_check`, `<graph>_temporal_arith` and `<graph>_list_text` together by
    `temporal_arithmetic_check`, `<graph>_fail` by `checked(graph, "fail")`, and the functions of casing,
    `<graph>_lower`, `<graph>_lower_short`, `<graph>_upper` and `<graph>_upper_short`, together by
    `checked(graph, "casing")`. A session that may call it is remembered
    for the function, the database, its user and the graph, for as long as the process runs: a function dropped after
    that is not noticed, and a statement that calls it fails until the process restarts. One that may not is remembered
    for ABSENT_FOR seconds, or until the graph is ensured in this process (see `ensured`), so a store without the
    function is not asked on every statement, and a graph ensured later still gains it.

    What it remembers is the process's, shared by the async API and the sync one.
    """

    ABSENT_FOR: ClassVar[float] = 60.0
    """How long, in seconds, a session found to call no function is taken to call none before it is asked again."""

    _callable: ClassVar[set[str]] = set()
    """The function, and the database, user and graph, of each session found to call it."""

    _absent: ClassVar[dict[str, float]] = {}
    """The function, and the database, user and graph, of each session found to call none, and when (by `clock`) to ask
    again."""

    _warned: ClassVar[set[str]] = set()
    """The function, and the database, user and graph, of each session that was said to have none."""

    _lock: ClassVar[threading.Lock] = threading.Lock()

    @classmethod
    def check(cls, graph: str) -> str:
        """
        The query that tells whether a session may call the graph `graph`'s `<graph>_nulls_equal`, and its
        `<graph>_text_float`, which the compiler calls on the same flag (drivine-cypher-spec#624): the shared module's
        probe, which calls both.
        """
        return _probe(graph, "nullsEqualStored")

    @classmethod
    def era_check(cls, graph: str) -> str:
        """
        The query that tells whether a session may call the functions the graph `graph` renumbers a year that may be BC
        and keys a temporal value by, `<graph>_era`, `<graph>_era_date` and `<graph>_temporal_key`: the shared module's
        probe, which calls them. They are asked of together, as a statement that calls one is compiled to call none
        where the session may not call one: the graph is made with them at once, and a store that has none gives the
        same rows, planned more slowly. They are asked of apart from `check`'s, which a store made by a version before
        them has.
        """
        return _probe(graph, "eraStored")

    @classmethod
    def temporal_arithmetic_check(cls, graph: str) -> str:
        """
        The query that tells whether a session may call the graph `graph`'s `<graph>_temporal_arith`, and its
        `<graph>_list_text`, which the compiler calls on the same flag: the shared module's probe, which calls both.
        Asked of apart, as a store made by a version before them has the others.
        """
        return _probe(graph, "temporalArithmeticStored")

    @classmethod
    def checked(cls, graph: str, function: StoredFunction) -> str:
        """The query that tells whether a session may call the graph `graph`'s `function` (see StoredFunction)."""
        if function == "era":
            return cls.era_check(graph)
        if function == "temporal_arithmetic":
            return cls.temporal_arithmetic_check(graph)
        if function == "fail":
            return _probe(graph, "failStored")
        if function == "casing":
            return _probe(graph, "casingStored")
        return cls.check(graph)

    @classmethod
    def key(cls, database: str, graph: str, function: StoredFunction = "nulls_equal") -> str:
        """
        What a session of the database and user `database` is remembered by for the graph `graph`'s `function`: the
        function, then the database, the user and the graph, joined by `|`.
        """
        return f"{named(graph, function)}|{database}|{graph}"

    @classmethod
    def known(cls, key: str) -> bool | None:
        """
        What is remembered of the session `key` (see `key`): true where it may call the function, false where it was
        found to call none within ABSENT_FOR, and None where it must be asked.
        """
        with cls._lock:
            if key in cls._callable:
                return True
            until = cls._absent.get(key)
            return False if until is not None and clock() < until else None

    @classmethod
    def found(cls, key: str, graph: str, callable_: bool, function: StoredFunction = "nulls_equal") -> bool:
        """
        Remembers what the session `key` was found to call, and warns once for it where it may call no function: the
        graph `graph`'s `function`. `callable_` is given back.
        """
        with cls._lock:
            if callable_:
                cls._callable.add(key)
                cls._absent.pop(key, None)
                return True
            cls._absent[key] = clock() + cls.ABSENT_FOR
            first = key not in cls._warned
            cls._warned.add(key)
        if first:
            logger.warning(
                "The Oracle graph '%s' has no function %s, which the graph is made with where its user may make a "
                "function (CREATE PROCEDURE, which the RESOURCE role grants). %s",
                graph,
                named(graph, function),
                _LOST[function],
            )
        return False

    @classmethod
    def ensured(cls, graph: str) -> None:
        """Asks again, of every session, whether it may call the functions of `graph`: it has just been ensured."""
        with cls._lock:
            for key in [it for it in cls._absent if it.endswith(f"|{graph}")]:
                del cls._absent[key]


def _probe(graph: str, flag: str) -> str:
    """The shared module's statement that finds whether a session may call the functions the compiler flag `flag` names."""
    probes: dict[str, str] = (store_statements("oracle", graph).stored_functions or {}).get("probes", {})
    probe = probes.get(flag)
    if probe is None:
        raise DrivineError(f"The shared module has no statement that finds whether a session may call {flag}.")
    return probe


def named(graph: str, function: StoredFunction) -> str:
    """The graph `graph`'s `function`, as a warning names it, and as `OracleStoredFunctions.key` keys it."""
    if function == "era":
        return f"{era_name(graph)}, {era_date_name(graph)} and {temporal_key_name(graph)}"
    if function == "temporal_arithmetic":
        # The probe calls both, as the compiler calls both or neither: either may be the one missing.
        return f"{temporal_arithmetic_name(graph)} or {list_text_name(graph)}"
    if function == "fail":
        return fail_name(graph)
    if function == "casing":
        # The probe calls all four, as the compiler calls them on one flag: any may be the one missing.
        names = casing_names(graph)
        return f"{', '.join(names[:-1])} or {names[-1]}"
    # The probe calls both, as the compiler calls both or neither: either may be the one missing (#635).
    return f"{nulls_equal_name(graph)} or {text_float_name(graph)}"


_NULLS_EQUAL_LOST = (
    "Until the graph is ensured by such a user, a Cypher statement that writes, or the step of a reduce(), compares two "
    "lists or maps that hold a null and differ as JSON as false, where Cypher may give null, and reads a text in "
    "toFloat() that isn't a plain decimal, such as '1_000' or '0x10', as null."
)
"""
What a statement loses where the session may not call `<graph>_nulls_equal`, or `<graph>_text_float`, which the same
probe calls (the compiler's `nullsEqualStored` gates both).
"""

_ERA_LOST = (
    "Until the graph is ensured by such a user, Oracle takes longer to plan a Cypher statement that reads or writes a "
    "date or a moment whose year may be before 1000; it gives the same rows."
)
"""What a statement loses where the session may not call the era functions: time, and no rows."""

_TEMPORAL_ARITHMETIC_LOST = (
    "Until the graph is ensured by such a user, an order of the query DSL by arithmetic of a property's value is "
    "refused, and a Cypher statement works out temporal arithmetic, and toString() of a list, without the store's "
    "functions, where arithmetic on a temporal value read from the store, of a kind the statement doesn't know, fails."
)
"""
What a statement loses where the session may not call `<graph>_temporal_arith`, or `<graph>_list_text`, which the same
probe calls (the compiler's `temporalArithmeticStored` gates both).
"""

_FAIL_LOST = (
    "Until the graph is ensured by such a user, a Cypher statement refused as a row reaches the refusal fails with "
    "ORA-01722, which names only the first character of the refusal's message, and not with ORA-20419 and the message."
)
"""What a statement loses where the session may not call `<graph>_fail` (drivine-cypher-spec#400): the message."""

_CASING_LOST = (
    "Until the graph is ensured by such a user, toLower() and toUpper() write the casing out where they are read, the "
    "same text, which Oracle may take past PGA_AGGREGATE_LIMIT to parse (ORA-04036) where a statement groups and orders "
    "by one, and the lowercased copies are lowered by that SQL written out."
)
"""
What a statement loses where the session may not call the functions of casing (drivine-cypher-spec#919): drivine4j's
words. A Cypher statement and a fragment of the query DSL are compiled with the casing written out, and a save and a
fill of the lowercased copies lower each copy so, which gives the same copy.
"""

_LOST: dict[StoredFunction, str] = {
    "nulls_equal": _NULLS_EQUAL_LOST,
    "era": _ERA_LOST,
    "temporal_arithmetic": _TEMPORAL_ARITHMETIC_LOST,
    "fail": _FAIL_LOST,
    "casing": _CASING_LOST,
}
"""What a statement loses where the session may not call each function."""
