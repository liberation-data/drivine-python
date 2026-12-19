"""
The startup options each connection of a Postgres pool Drivine makes opens with: the module's session, JIT off, before
the user's own (drivine-cypher-spec#697, #841). The planned cost of the compiled SQL, its untaken branches counted,
passes any JIT threshold, and Postgres then JIT-compiles statements that gain nothing from it. A startup option holds
for the connection's whole life and is in place before anything is planned on it, which a `SET` after connecting isn't.

PgBouncer refuses a connection whose startup carries `options` unless its `ignore_startup_parameters` names it
("unsupported startup parameter", SQLSTATE 08P01): the first refusal is logged, once, and from then on each connection
opens with the user's own options alone, and no `SET` in place of Drivine's, as behind a pooler in transaction mode a
session's `SET` would reach another client's statements. There the threshold is the database's to hold: `ALTER ROLE
<user> SET jit_above_cost = -1`. drivine4j's `PostgresStartupDataSource`.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Any

from drivine.backend.store_statements import store_statements

logger = logging.getLogger("drivine.connection")


def session_options(graph: str) -> str | None:
    """The module's Postgres session's startup options, `-c jit_above_cost=-1`: None from a module with none."""
    session = store_statements("postgres", graph).postgres_session
    return session.options if session is not None else None


def own_options(given: str | None) -> str | None:
    """
    The user's own startup options: those given, or PGOPTIONS where none are, as libpq reads it only where a connection
    names no options, which Drivine's would hide. None where there are none.
    """
    own = given or os.environ.get("PGOPTIONS")
    return own if own and own.strip() else None


def refuses_options(error: BaseException | None) -> bool:
    """
    Whether `error` is a refusal of a connection's startup options: PgBouncer's "unsupported startup parameter:
    options", or "unsupported startup parameter in options: …", a protocol violation (SQLSTATE 08P01) that names
    `options`. psycopg gives a failure to connect no SQLSTATE, so the message is read too. Any other failure to connect
    is the connection's own.
    """
    cause: BaseException | None = error
    for _ in range(5):
        if cause is None:
            return False
        message = str(cause)
        protocol = getattr(cause, "sqlstate", None) == "08P01" or "unsupported startup parameter" in message
        if protocol and "options" in message:
            return True
        cause = cause.__cause__ or cause.__context__
    return False


class PostgresStartup:
    """
    The options a pool's connections open with, the module's before the user's own (so the user's setting of a name
    wins, as Postgres takes the last `-c` of it), until a server or a pooler before it refuses them: then the user's
    own alone, from then on.
    """

    def __init__(self, pool: str, graph: str, own: str | None) -> None:
        self.pool = pool
        self.drivine = session_options(graph)
        self.own = own
        self.options = " ".join(it for it in (self.drivine, own) if it)
        """What a connection opens with until they are refused: the module's options, then the user's own."""
        self.refused = False
        """Set by the first refusal of the options: each connection after opens with the user's own alone."""
        self._refusing = threading.Lock()

    def with_options(self, kwargs: dict[str, Any]) -> dict[str, Any] | None:
        """The connection's parameters with the options, or None once they have been refused (see `without`)."""
        if self.refused or not self.drivine:
            return None
        return {**kwargs, "options": self.options}

    def without(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        """
        The connection's parameters with the user's own options alone, and none of Drivine's: no options at all where
        the user has none, as libpq then reads none.
        """
        return {**kwargs, "options": self.own} if self.own else dict(kwargs)

    def refused_by(self, error: BaseException) -> bool:
        """
        Whether `error` refuses the options (see refuses_options): if so, each connection after opens without them, and
        the first refusal is logged.
        """
        if not refuses_options(error):
            return False
        with self._refusing:
            first, self.refused = not self.refused, True
        if first:
            logger.warning(
                "Postgres pool '%s': the server, or a pooler before it, refuses startup options (%s). Connecting "
                "without Drivine's, '%s'. Set the threshold on the database instead: "
                "ALTER ROLE <user> SET jit_above_cost = -1.",
                self.pool,
                str(error).strip(),
                self.drivine,
            )
        return True
