"""
The check of tests/oracle_pools.py (#662): a run with Oracle that leaves an Oracle pool open fails, naming the provider
and the test that opened it, and closes the pool; a run whose tests end their providers passes. Each is a pytest run of
its own, with ORACLE_TESTS=true and no containers: a pool needs no database to be made, its first session none to be
asked for (`min=0`).
"""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

TESTS = """
import asyncio
import threading
import time

import oracledb

from drivine.connection.oracle.oracle_connection_provider import OracleConnectionProvider
from drivine.sync.connection.oracle.oracle_connection_provider import (
    OracleConnectionProvider as SyncOracleConnectionProvider,
)

DSN = "test-container.invalid:1521/FREEPDB1"


def test_ends_its_provider():
    provider = SyncOracleConnectionProvider("ended", DSN)
    provider._pool_of()
    provider.end()


def test_ends_its_async_provider():
    async def run():
        provider = OracleConnectionProvider("ended_async", DSN)
        provider._pool_of()
        await provider.end()

    asyncio.run(run())


def test_leaves_its_provider_open():
    SyncOracleConnectionProvider("left_open", DSN, graph="leaky")._pool_of()


def test_leaves_its_async_provider_open():
    async def run():
        OracleConnectionProvider("left_open_async", DSN)._pool_of()

    asyncio.run(run())


def test_leaves_a_pool_its_threads_share_open():
    making = oracledb.create_pool

    def slowly(*args, **kwargs):
        time.sleep(0.05)
        return making(*args, **kwargs)

    oracledb.create_pool = slowly
    try:
        provider = SyncOracleConnectionProvider("shared", DSN)
        started = threading.Barrier(8)

        def connect():
            started.wait()
            provider._pool_of()

        threads = [threading.Thread(target=connect) for _ in range(8)]
        for it in threads:
            it.start()
        for it in threads:
            it.join()
    finally:
        oracledb.create_pool = making
"""


def run(tmp_path: Path, *selected: str) -> subprocess.CompletedProcess[str]:
    (tmp_path / "test_pools.py").write_text(TESTS)
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "tests.oracle_pools", "-p", "no:cacheprovider", "-c", "pytest.ini"]
        + [f"test_pools.py::{it}" for it in selected],
        cwd=tmp_path,
        env={**os.environ, "ORACLE_TESTS": "true", "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_a_run_that_leaves_an_oracle_pool_open_fails_naming_the_provider_and_the_test_that_opened_it(tmp_path: Path):
    ran = run(
        tmp_path, "test_ends_its_provider", "test_leaves_its_provider_open", "test_leaves_its_async_provider_open"
    )
    assert ran.returncode == 1, ran.stdout + ran.stderr
    assert "2 Oracle pool(s) left open after the session's fixtures closed (#662)" in ran.stdout
    assert (
        "sync provider 'left_open' (graph leaky), opened in test_pools.py::test_leaves_its_provider_open (call)"
        in ran.stdout
    )
    assert (
        "async provider 'left_open_async' (graph drivine), opened in "
        "test_pools.py::test_leaves_its_async_provider_open (call)" in ran.stdout
    )
    assert "'ended'" not in ran.stdout
    # The tests passed: the check is what failed the run.
    assert "3 passed" in ran.stdout


def test_a_run_whose_tests_end_their_providers_passes(tmp_path: Path):
    ran = run(tmp_path, "test_ends_its_provider", "test_ends_its_async_provider")
    assert ran.returncode == 0, ran.stdout + ran.stderr
    assert "left open" not in ran.stdout


def test_a_pool_that_threads_share_is_counted_once(tmp_path: Path):
    ran = run(tmp_path, "test_leaves_a_pool_its_threads_share_open")
    assert ran.returncode == 1, ran.stdout + ran.stderr
    assert "1 Oracle pool(s) left open" in ran.stdout, ran.stdout
