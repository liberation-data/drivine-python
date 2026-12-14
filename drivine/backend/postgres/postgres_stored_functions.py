from __future__ import annotations

import re
import threading
import time
from typing import Any, ClassVar


def clock() -> float:
    """Seconds, as `time.monotonic` counts them: replaced by a test that lets ABSENT_FOR pass."""
    return time.monotonic()


class PostgresStoredFunctions:
    """
    Whether a Postgres graph's store keeps `<graph>_fail(text)`, the function a refusal as a row reaches it calls, where
    the session may execute it (`probe`), so the statement fails with the compiler's message alone
    (drivine-cypher-spec#400). The module's ensuring block makes it where it is missing, where the user may make a
    function; a store made before it, and not ensured since, or ensured by a user who may not, has none, and a statement
    is then compiled to cast the message to a number, as before: Postgres's error reads
    `invalid input syntax for type integer: "<message> …"`. drivine4j's `PostgresStoredFunctions`.

    Asked only by a statement that has such a refusal (see PostgresConnection), by `to_regprocedure` and
    `has_function_privilege`, which read the catalog and fail for nothing, so a transaction open on the session is left
    as it was. Remembered as OracleStoredFunctions remembers its own: for the server, database, user and graph, a store
    that has it for as long as the process runs (or until a statement finds it gone, `dropped`), and one that has none
    for ABSENT_FOR seconds, or until the graph is ensured in this process (`ensured`), so a store without it is not
    asked on every statement, and a graph ensured later gains it.

    What it remembers is the process's, shared by the async API and the sync one.
    """

    ABSENT_FOR: ClassVar[float] = 60.0
    """How long, in seconds, a session found to have no function is taken to have none before it is asked again."""

    _present: ClassVar[set[str]] = set()
    """The server, database, user and graph of each session found to have the function."""

    _absent: ClassVar[dict[str, float]] = {}
    """The server, database, user and graph of each session found to have none, and when (by `clock`) to ask again."""

    _lock: ClassVar[threading.Lock] = threading.Lock()

    @classmethod
    def probe(cls, graph: str) -> str:
        """
        The statement that finds the function of the graph `graph`: a row whose value, `found`, is whether there is one
        the session may execute. A function there is, that the session may not execute (its `EXECUTE` revoked from
        `PUBLIC`), fails every statement that calls it as it starts, over rows that never reach the refusal too: such a
        session is compiled to cast.
        """
        return (
            f"SELECT coalesce(has_function_privilege(to_regprocedure('{graph}_fail(text)'), 'EXECUTE'), false) "
            'AS "found"'
        )

    @classmethod
    def key(cls, info: Any, graph: str) -> str:
        """
        What a session is remembered by for the graph `graph`: its server, database and user (psycopg's `info`), and
        the graph.
        """
        return f"{info.host}:{info.port}/{info.dbname}|{info.user}|{graph}"

    @classmethod
    def known(cls, key: str) -> bool | None:
        """
        What is remembered of the session `key`: true where its store keeps the function, false where it was found to
        have none within ABSENT_FOR, and None where it must be asked.
        """
        with cls._lock:
            if key in cls._present:
                return True
            until = cls._absent.get(key)
            return False if until is not None and clock() < until else None

    @classmethod
    def found(cls, key: str, present: bool) -> bool:
        """Remembers what the session `key` was found to have; `present` is given back."""
        with cls._lock:
            if present:
                cls._present.add(key)
                cls._absent.pop(key, None)
            else:
                cls._absent[key] = clock() + cls.ABSENT_FOR
        return present

    @classmethod
    def ensured(cls, graph: str) -> None:
        """Asks again, of every session, whether the store keeps the function of `graph`: it has just been ensured."""
        with cls._lock:
            for key in [it for it in cls._absent if it.endswith(f"|{graph}")]:
                del cls._absent[key]

    @classmethod
    def dropped(cls, graph: str) -> None:
        """
        Asks again, of every session, whether the store keeps the function of `graph`: a statement found it gone,
        dropped after a session found it, or its `EXECUTE` revoked (see `gone`), so the next statement is compiled
        without it.
        """
        with cls._lock:
            cls._present.difference_update([it for it in cls._present if it.endswith(f"|{graph}")])
            for key in [it for it in cls._absent if it.endswith(f"|{graph}")]:
                del cls._absent[key]

    @classmethod
    def gone(cls, error: BaseException, graph: str) -> bool:
        """
        Whether `error` is Postgres's for a function there is none of (`42883`), or none the session may execute
        (`42501`, its `EXECUTE` revoked), naming the graph's `<graph>_fail`: one a session found the store to keep,
        dropped or revoked since. Postgres checks `EXECUTE` as a statement starts, so without asking again a revoke
        would fail every statement that calls it, over rows that never reach the refusal too, until the process
        restarts.
        """
        name = f"{graph}_fail".lower()
        message = str(error).lower()
        state = getattr(error, "sqlstate", None)
        if state == "42883":
            return f"{name}(" in message
        if state == "42501":
            # Postgres names it without its arguments: "permission denied for function <graph>_fail".
            return re.search(rf"function {re.escape(name)}\b", message) is not None
        return False
