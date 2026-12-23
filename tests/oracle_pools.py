"""
A check that a run with Oracle leaves no Oracle pool open (#662). Each pool an OracleConnectionProvider opens, async or
sync, is noted with the provider and the test that opened it. Once the session's fixtures are torn down, and before
Drivine's plugin stops the containers, a pool still open fails the run, naming them. A sync one is closed then, so that
its background thread doesn't raise DPY-4011 at exit, when the container has gone, burying the summary.

A test that makes a provider of its own ends it (`await provider.end()`), and one that makes a registry closes it.
"""

from __future__ import annotations

import contextlib
import os
from dataclasses import dataclass
from typing import Any

import pytest


@dataclass(frozen=True)
class OpenedPool:
    """A pool an Oracle provider opened, and where."""

    pool: Any
    provider: str
    graph: str
    sync: bool
    test: str

    @property
    def open(self) -> bool:
        """Whether the pool is still open: python-oracledb drops a pool's `_impl` as it closes it."""
        return getattr(self.pool, "_impl", None) is not None

    def __str__(self) -> str:
        kind = "sync" if self.sync else "async"
        return f"{kind} provider '{self.provider}' (graph {self.graph}), opened in {self.test}"


OPENED: list[OpenedPool] = []
"""Every pool an Oracle provider opened in this run."""


def current_test() -> str:
    """The test running now, as pytest names it, or that none is (a session's own setup or teardown)."""
    return os.environ.get("PYTEST_CURRENT_TEST", "no test (outside the tests)")


def tracking(cls: type, sync: bool) -> None:
    """Wraps `cls._pool_of`, so each pool it opens is noted in OPENED."""
    pool_of = cls._pool_of  # type: ignore[attr-defined]

    def noted(self: Any) -> Any:
        before = self._pool
        pool = pool_of(self)
        # `before` is read outside the provider's lock, so threads that connect at once each see the pool as new.
        if pool is not before and not any(opened.pool is pool for opened in OPENED):
            OPENED.append(OpenedPool(pool, self.name, self.graph_name, sync, current_test()))
        return pool

    cls._pool_of = noted  # type: ignore[attr-defined]


def left_open() -> list[OpenedPool]:
    """The pools opened in this run and not closed."""
    return [opened for opened in OPENED if opened.open]


def close(opened: OpenedPool) -> None:
    """
    Closes a sync pool left open, whose background thread would otherwise raise DPY-4011 at exit. An async pool's
    background work is a task of the loop it was made on, which has gone with that loop, and it can't be closed on
    another.
    """
    if opened.sync:
        with contextlib.suppress(Exception):
            opened.pool.close(force=True)


def report(open_pools: list[OpenedPool]) -> str:
    lines = "\n".join(f"  {opened}" for opened in open_pools)
    return (
        f"{len(open_pools)} Oracle pool(s) left open after the session's fixtures closed (#662). End each provider a "
        f"test makes, and close each registry:\n{lines}"
    )


if os.environ.get("ORACLE_TESTS") == "true":
    from drivine.connection.oracle.oracle_connection_provider import OracleConnectionProvider
    from drivine.sync.connection.oracle.oracle_connection_provider import (
        OracleConnectionProvider as SyncOracleConnectionProvider,
    )

    tracking(OracleConnectionProvider, sync=False)
    tracking(SyncOracleConnectionProvider, sync=True)

    @pytest.hookimpl(tryfirst=True)
    def pytest_sessionfinish(session: pytest.Session) -> None:
        """
        Fails the run for each pool left open. It runs before the hooks that stop the containers, and after the last
        test's teardown has torn the session's fixtures down; a run cut short (`-x`, a ^C) hasn't torn them down yet,
        so it is not checked.
        """
        if session.shouldstop or session.shouldfail or session.exitstatus == pytest.ExitCode.INTERRUPTED:
            return
        open_pools = left_open()
        if not open_pools:
            return
        reporter = session.config.pluginmanager.get_plugin("terminalreporter")
        if reporter is not None:
            reporter.write_sep("=", "Oracle pools left open", red=True, bold=True)
            reporter.write_line(report(open_pools), red=True)
        for opened in open_pools:
            close(opened)
        if session.exitstatus == pytest.ExitCode.OK:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
