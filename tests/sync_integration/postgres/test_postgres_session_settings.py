# Written by scripts/unasync.py from tests/integration/postgres/test_postgres_session_settings.py:
# change that, and run the script again.
"""
Each connection Drivine opens to Postgres runs with the module's session, JIT off, as the compiled SQL's planned cost
passes any threshold (drivine-cypher-spec#697, #647); a setting the user passes in their own startup options wins.
drivine4j's PostgresJitThresholdTest and Drivine for TypeScript's PostgresSessionSettings.spec.ts.
"""

from __future__ import annotations

from typing import Any

import pytest

from drivine.sync import ConnectionProperties, DatabaseRegistry, QuerySpecification
from drivine.sync.connection.connection_provider import ConnectionProvider
from drivine.sync.connection.postgres.postgres_connection_provider import PostgresConnectionProvider
from tests.sync_integration.postgres.conftest import ON_POSTGRES

pytestmark = ON_POSTGRES

GRAPH = "cy_session"


def jit_above_cost(provider: ConnectionProvider) -> str:
    connection = provider.connect()
    try:
        rows = connection.query(QuerySpecification[Any]("SHOW jit_above_cost"))
        return rows[0]["jit_above_cost"]
    finally:
        connection.release()


def own_provider(options: str | None) -> PostgresConnectionProvider:
    env = ConnectionProperties.from_env("postgres")
    assert env.port is not None
    return PostgresConnectionProvider(
        "postgres_session_own",
        env.host,
        env.port,
        env.database_name or "drivine",
        env.user_name,
        env.password,
        graph=GRAPH,
        options=options,
    )


def test_each_pooled_connection_runs_with_jit_off(registry: DatabaseRegistry):
    provider = registry.connection_provider("postgres")
    assert provider is not None
    assert jit_above_cost(provider) == "-1"
    # A second connection, taken while the first is out, opens with it too.
    held = provider.connect()
    try:
        assert jit_above_cost(provider) == "-1"
    finally:
        held.release()


def test_the_users_own_setting_wins():
    provider = own_provider("-c jit_above_cost=500")
    try:
        assert jit_above_cost(provider) == "500"
    finally:
        provider.end()


def test_pgoptions_is_the_users_own_where_no_options_are_given(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PGOPTIONS", "-c jit_above_cost=700")
    provider = own_provider(None)
    try:
        assert jit_above_cost(provider) == "700"
    finally:
        provider.end()
