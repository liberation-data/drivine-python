# Written by scripts/unasync.py from tests/integration/sqlite/test_sqlite_full_text_index.py:
# change that, and run the script again.
"""
A full-text index on SQLite is an FTS5 table of its label's nodes' words (liberation-data/drivine-cypher-spec#834): the
node table's triggers queue each node written, and a search that reads the table catches it up first, where it is
behind, in its own transaction. Where the catch-up can't write, on a connection that may only read or a file another
connection keeps locked, the search is planned again with no FTS5 table, and finds the same nodes from the node table.
A module before #834 makes no FTS5 table, and these are skipped.
"""

from __future__ import annotations

from typing import Annotated, Any

import apsw
import pytest

from drivine.cypher.shared_compiler import full_text_index_lookup
from drivine.sync import (
    DatabaseRegistry,
    FullTextIndex,
    NodeFragment,
    NodeId,
    PersistenceManager,
    PersistenceManagerFactory,
    QuerySpecification,
    StatelessGraphObjectManager,
    full_text_index,
    transaction,
)
from drivine.sync.connection.sqlite.sqlite_connection import SqliteConnection
from drivine.sync.connection.sqlite.sqlite_connection_provider import SqliteConnectionProvider


class Recipe(NodeFragment, labels=["Recipe"]):
    id: Annotated[str, NodeId()]
    body: Annotated[str, FullTextIndex()]


@pytest.fixture(autouse=True)
def fts5_made() -> None:
    if full_text_index_lookup("SQLITE", "drivine", "Recipe", ["body"]) is None:
        pytest.skip("The shared module makes a SQLite full-text index an FTS5 table from drivine-cypher-spec#834")


def side_table(pm: PersistenceManager) -> str:
    [table] = pm.query(
        QuerySpecification[Any]("SELECT object_name FROM drivine_schema WHERE kind = 'FULLTEXT_INDEX'").map(
            lambda row: row["object_name"]
        )
    )
    return table


def queued(pm: PersistenceManager, table: str) -> int:
    [count] = pm.query(QuerySpecification[Any](f"SELECT COUNT(*) AS n FROM {table}_q").map(lambda it: it["n"]))
    return count


def found(gom: StatelessGraphObjectManager, text: str) -> list[str]:
    return sorted(it.value.id for it in gom.load_matching(Recipe, text, top_k=10))


def written(gom: StatelessGraphObjectManager, pm: PersistenceManager) -> str:
    gom.indexes.ensure(full_text_index("Recipe", ["body"]))
    for id_, body in (("a", "kiwi tart"), ("b", "lemon tart"), ("c", "kiwi sorbet")):
        gom.save(Recipe(id=id_, body=body))
    table = side_table(pm)
    assert queued(pm, table) == 3
    return table


def test_a_search_catches_the_fts5_table_up_with_the_nodes_written_since_and_finds_them(
    gom: StatelessGraphObjectManager, pm: PersistenceManager
):
    table = written(gom, pm)
    assert found(gom, "kiwi") == ["a", "c"]
    assert queued(pm, table) == 0
    [held] = pm.query(QuerySpecification[Any](f"SELECT COUNT(*) AS n FROM {table}").map(lambda it: it["n"]))
    assert held == 3
    gom.save(Recipe(id="a", body="mango tart"))
    assert queued(pm, table) == 1
    assert found(gom, "kiwi") == ["c"]
    assert found(gom, "mango") == ["a"]


def test_a_search_in_a_transaction_catches_up_within_it(gom: StatelessGraphObjectManager, pm: PersistenceManager):
    table = written(gom, pm)
    with transaction(rollback=True):
        gom.save(Recipe(id="d", body="kiwi jam"))
        assert found(gom, "kiwi") == ["a", "c", "d"]
        assert queued(pm, table) == 0
    # Rolled back with the transaction: the node, and the catch-up the search ran in it.
    assert queued(pm, table) == 3
    assert found(gom, "kiwi") == ["a", "c"]


def test_a_search_on_a_connection_that_may_only_read_finds_the_nodes_without_the_fts5_table(
    gom: StatelessGraphObjectManager, pm: PersistenceManager, sqlite_registry: DatabaseRegistry
):
    table = written(gom, pm)
    provider = sqlite_registry.connection_provider("sqlite")
    assert isinstance(provider, SqliteConnectionProvider)
    connection = provider.connect()
    assert isinstance(connection, SqliteConnection)
    # The pool's one connection, given back to it so: the search next takes it.
    connection.session.execute("PRAGMA query_only = 1", {}).close()
    connection.release()
    try:
        assert found(gom, "kiwi") == ["a", "c"]
        assert queued(pm, table) == 3
    finally:
        connection = provider.connect()
        assert isinstance(connection, SqliteConnection)
        connection.session.execute("PRAGMA query_only = 0", {}).close()
        connection.release()


def test_a_search_on_a_file_another_connection_keeps_locked_finds_the_nodes_without_the_fts5_table(path: str):
    registry = DatabaseRegistry()
    registry.register(SqliteConnectionProvider("sqlite", path, busy_timeout=50))
    try:
        pm = PersistenceManagerFactory(registry).get("sqlite")
        gom = StatelessGraphObjectManager(pm)
        table = written(gom, pm)
        writer = apsw.Connection(path)
        writer.execute("BEGIN IMMEDIATE").close()
        try:
            assert found(gom, "kiwi") == ["a", "c"]
            assert queued(pm, table) == 3
        finally:
            writer.execute("ROLLBACK").close()
            writer.close()
        assert found(gom, "kiwi") == ["a", "c"]
        assert queued(pm, table) == 0
    finally:
        registry.close()
