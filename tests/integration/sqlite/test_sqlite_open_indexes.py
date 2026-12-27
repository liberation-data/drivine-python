"""
A SQLite store has two partial indexes, over the store stamp's and the schema marker's labels, so that opening it reads
Drivine's own two nodes without reading every node (liberation-data/drivine-cypher-spec#936). They are made at open,
apart from the tables: a store made before them opens as before on a connection that may only read, or one another
connection keeps locked, only without them, until a connection that may write makes them.
"""

from __future__ import annotations

import os
import re
import stat

import apsw
import pytest

from drivine import DatabaseRegistry, PersistenceManagerFactory, QuerySpecification
from drivine.backend.sqlite.sqlite_graph import SqliteGraph
from drivine.backend.store_statements import store_statements
from drivine.connection.sqlite.sqlite_connection_provider import SqliteConnectionProvider
from drivine.connection.sqlite.sqlite_session import SqliteSession


def indexes(path: str) -> list[str]:
    connection = apsw.Connection(path)
    try:
        return sorted(
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND name LIKE '%\\_node\\_%' ESCAPE '\\' "
                "AND (name LIKE '%_store' OR name LIKE '%_marker')"
            )
        )
    finally:
        connection.close()


async def opened(path: str, graph: str | None = None, busy_timeout: int | None = None) -> None:
    """Opens the store at `path` once, through a provider, as an application would, and writes the schema's marker."""
    registry = DatabaseRegistry()
    registry.register(SqliteConnectionProvider("sqlite", path, busy_timeout=busy_timeout, graph=graph))
    try:
        await PersistenceManagerFactory(registry).get("sqlite").query(QuerySpecification[int]("SELECT 1"))
    finally:
        await registry.close()


def made_before_them(path: str) -> None:
    """Drops the two indexes, as a store an earlier version made is without them."""
    connection = apsw.Connection(path)
    try:
        connection.execute("DROP INDEX drivine_node_store").close()
        connection.execute("DROP INDEX drivine_node_marker").close()
    finally:
        connection.close()


async def test_a_new_store_has_both_and_the_stamps_and_markers_reads_use_them(path: str):
    await opened(path)
    assert indexes(path) == ["drivine_node_marker", "drivine_node_store"]
    statements = store_statements("sqlite", "drivine")
    connection = apsw.Connection(path)
    try:
        reads = [(statements.stamp.read_stamps, "drivine_node_store")]
        reads += [(it, "drivine_node_marker") for it in statements.marker.read.values()]
        for statement, index in reads:
            # Bound as nothing: the plan, not the rows, is what is read.
            names = {name: None for name in _parameters(statement)}
            plan = [str(row[-1]) for row in connection.execute(f"EXPLAIN QUERY PLAN {statement}", names)]
            # A scan of the partial index reads only the label's nodes; one of the table without it reads every node.
            assert any(f"USING INDEX {index}" in it for it in plan), plan
            assert not any(it.startswith("SCAN") and "USING" not in it for it in plan), plan
    finally:
        connection.close()


async def test_a_store_made_before_them_opens_on_a_connection_that_may_only_read_and_a_writer_makes_them(path: str):
    await opened(path)
    made_before_them(path)
    session = SqliteSession(path)
    try:
        session.connection.execute("PRAGMA query_only = 1").close()
        session.ensure(SqliteGraph())
    finally:
        session.close()
    assert indexes(path) == []
    await opened(path)
    assert indexes(path) == ["drivine_node_marker", "drivine_node_store"]


async def test_a_store_with_only_one_of_them_is_given_the_other(path: str):
    await opened(path)
    connection = apsw.Connection(path)
    try:
        connection.execute("DROP INDEX drivine_node_marker").close()
    finally:
        connection.close()
    await opened(path)
    assert indexes(path) == ["drivine_node_marker", "drivine_node_store"]


def writable(path: str) -> None:
    """Lets the file be written again, and its log and the log's index, which SQLite made read-only as the file was."""
    for it in (path, f"{path}-wal", f"{path}-shm"):
        if os.path.exists(it):
            os.chmod(it, stat.S_IRUSR | stat.S_IWUSR)


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root writes a file whatever its mode")
async def test_a_store_made_before_them_opens_from_a_file_the_os_lets_it_only_read_and_a_writer_makes_them(path: str):
    await opened(path)
    made_before_them(path)
    os.chmod(path, stat.S_IRUSR)
    try:
        # SQLite opens the file read-only, and refuses the indexes with SQLITE_READONLY: the store opens without them.
        await opened(path)
        assert indexes(path) == []
    finally:
        writable(path)
    await opened(path)
    assert indexes(path) == ["drivine_node_marker", "drivine_node_store"]


async def test_a_failure_making_them_that_is_no_refusal_of_the_write_is_raised(
    path: str, monkeypatch: pytest.MonkeyPatch
):
    await opened(path)
    made_before_them(path)

    def failing(_graph: SqliteGraph, _run: object) -> None:
        raise apsw.CorruptError("database disk image is malformed")

    monkeypatch.setattr(SqliteGraph, "index", failing)
    session = SqliteSession(path)
    try:
        with pytest.raises(apsw.CorruptError):
            session.ensure(SqliteGraph())
    finally:
        session.close()


async def test_a_store_made_before_them_opens_while_another_connection_keeps_the_file_locked(path: str):
    await opened(path)
    made_before_them(path)
    writer = apsw.Connection(path)
    writer.execute("BEGIN IMMEDIATE").close()
    try:
        await opened(path, busy_timeout=50)
        assert indexes(path) == []
    finally:
        writer.execute("ROLLBACK").close()
        writer.close()
    await opened(path)
    assert indexes(path) == ["drivine_node_marker", "drivine_node_store"]


async def test_two_graphs_whose_names_differ_by_a_suffix_each_open_with_their_own(path: str):
    await opened(path, graph="g")
    await opened(path, graph="g_node")
    await opened(path, graph="g")
    assert indexes(path) == ["g_node_marker", "g_node_node_marker", "g_node_node_store", "g_node_store"]


def _parameters(statement: str) -> list[str]:
    """The names a statement binds, `$name` or `:name`, as apsw takes them."""
    return sorted(set(re.findall(r"[$:]([A-Za-z_][A-Za-z0-9_]*)", statement)))
