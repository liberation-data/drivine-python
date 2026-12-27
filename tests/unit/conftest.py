from typing import Any

import pytest

from drivine.backend import store_statements
from drivine.backend.oracle import oracle_indexed_properties


@pytest.fixture
def no_labelled_indexes(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    An Oracle connection reads no labelled index before it compiles a Cypher statement (#508), for a test of what else
    a session is given that counts its statements.
    """
    monkeypatch.setattr(oracle_indexed_properties, "query", lambda graph: None)


def casing_probe(graph: str) -> str:
    """The probe of the functions of casing the module writes from 0.71.0 (drivine-cypher-spec#953)."""
    return (
        f"SELECT LENGTH({graph}_lower(TO_CLOB('A'))), {graph}_lower_short('A'), "
        f"LENGTH({graph}_upper(TO_CLOB('a'))), {graph}_upper_short('a') FROM DUAL"
    )


def inline_lowering(value: str) -> str:
    """What the fake module writes for the lowering written out, `OracleCasing.lower` in the real one."""
    return f"OracleCasing.lower({value})"


@pytest.fixture
def module_casing(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """
    The module's answers of drivine-cypher-spec#953, faked so a test drives either answer without the real module's:
    `storeStatements`' probe of `casingStored`, and its `lowering`, a call of `<graph>_lower` with `casingStored`, else
    the lowering written out (here `OracleCasing.lower(value)`), as a statement with `into`. Every other request is the
    module's own. Gives each `lowering` asked, as the request had it.
    """
    asked: list[dict[str, Any]] = []
    answer = store_statements._answer  # pyright: ignore[reportPrivateUsage]

    def faked(store: Any, graph: str | None, asking: dict[str, Any]) -> dict[str, Any]:
        lowering = asking.get("lowering")
        if lowering is not None:
            assert store == "oracle" and graph is not None
            asked.append({"store": store, "graph": graph, **asking})
            value, into = lowering["value"], lowering.get("into")
            lowered = f"{graph}_lower({value})" if lowering["casingStored"] else inline_lowering(value)
            if into is None:
                return {"lowering": lowered}
            if lowering["casingStored"]:
                return {"lowering": f"{into} := {lowered};"}
            return {"lowering": f"SELECT {lowered} INTO {into} FROM DUAL;"}
        given = answer(store, graph, asking)
        if store == "oracle" and graph is not None and not asking:
            functions = dict(given.get("storedFunctions") or {})
            functions["probes"] = {**functions.get("probes", {}), "casingStored": casing_probe(graph)}
            given = {**given, "storedFunctions": functions}
        return given

    monkeypatch.setattr(store_statements, "_answer", faked)
    monkeypatch.setattr(store_statements, "_asked", {})
    monkeypatch.setattr(store_statements, "_lowerings", {})
    return asked
