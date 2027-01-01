"""
Cypher compiled to SQL by the shared compiler: drivine-cypher-spec's Kotlin Multiplatform module, the compiler drivine4j
and Drivine for TypeScript run, here as the native library the `drivine-cypher-compiler` wheel holds. A statement gives
the same SQL in all three libraries, and a compiler fix lands once, in the module.

Full-text search is the module's too (its README, "Full-text search"): the user's query read, BM25, each SQL store's
ranked candidates and each graph engine's search head, and the catalog lookup of the index (see `full_text_search` and
`full_text_index_lookup`), which the backends run, joining back their own projection.

The parts of a statement the object manager writes itself, which compare, sort or bind a value, are the module's too
(its README, "Fragments"): see `compile_fragment`, which the query DSL's statements ask for each condition and order
term, so they compare a value on each store as a compiled statement does.

The library is loaded on the first compile for a SQL store, or the first full-text search, not on `import drivine`, so
an application on the graph engines that doesn't search by text never loads it, and runs where it has no wheel.
"""

from __future__ import annotations

import base64
import json
import logging
import math
import platform
import sys
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any, Literal, cast

from drivine.backend.sql.value_layout import TagText
from drivine.cypher.sql.compiled_cypher import CompiledCypher
from drivine.drivine_error import DrivineError

SharedStore = Literal["POSTGRES", "ORACLE", "SQLITE"]

SearchStore = Literal["POSTGRES", "ORACLE", "SQLITE", "NEO4J", "MEMGRAPH", "FALKORDB"]
"""The stores the shared module writes a full-text search for: the SQL stores, and the graph engines' heads."""

PACKAGE = "drivine_cypher_compiler"

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_compile: Callable[[str], str] | None = None


def shared_compiler_loaded() -> bool:
    """Whether the shared compiler has been loaded in this process: a graph engine's application never loads it."""
    return _compile is not None


def _compiler(missing: Callable[[], str]) -> Callable[[str], str]:
    """The shared compiler's entry, loaded on the first call; where it isn't installed, a DrivineError of `missing`."""
    global _compile
    if _compile is None:
        with _lock:
            if _compile is None:
                try:
                    import drivine_cypher_compiler
                except ModuleNotFoundError as error:
                    if error.name != PACKAGE:
                        raise
                    raise DrivineError(missing()) from error
                _compile = drivine_cypher_compiler.compile
    return _compile


def has_wheel() -> bool:
    """
    Whether drivine-cypher-compiler has a wheel for this platform: macOS on Apple Silicon, Linux with glibc on x86_64 or
    aarch64, or Windows x64. Kotlin/Native, which builds it, has no target for Intel Macs or for musl Linux. The machine
    is the system's, so a 32-bit Python on a 64-bit system, which takes no 64-bit wheel, has none.
    """
    machine = platform.machine().lower()
    if sys.maxsize <= 2**32:
        return False
    if sys.platform == "darwin":
        return machine == "arm64"
    if sys.platform.startswith("linux"):
        return machine in ("x86_64", "aarch64") and bool(platform.libc_ver()[0])
    return sys.platform == "win32" and machine in ("amd64", "x86_64")


def not_installed(store: SharedStore) -> str:
    """
    Why Cypher can't be compiled to SQL here: drivine-cypher-compiler isn't installed. Where it has a wheel, the store's
    extra installs it; where it has none, it can't be, and the graph engines are what work here.
    """
    if has_wheel():
        extra = store.lower()
        return (
            f"Cypher on {store.capitalize() if store != 'SQLITE' else 'SQLite'} is compiled to SQL by "
            f'drivine-cypher-compiler, which drivine[{extra}] installs: pip install "drivine[{extra}]".'
        )
    return unsupported_platform()


def unsupported_platform() -> str:
    """Why Cypher can't be compiled to SQL here: drivine-cypher-compiler has no wheel for this platform."""
    machine = f"{platform.system()} {platform.machine()}".strip()
    if sys.platform.startswith("linux") and not platform.libc_ver()[0]:
        machine += " (musl, as Alpine has)"
    return (
        f"Cypher is compiled to SQL for Postgres, Oracle and SQLite by drivine-cypher-compiler, which has no wheel "
        f"for {machine}, as Kotlin/Native, which builds it, has no target for Intel Macs or for musl Linux. Neo4j, "
        "Memgraph and FalkorDB work here as they are. For the SQL stores, run on Linux with glibc (a Debian image such "
        "as python:3.x-slim), macOS on Apple Silicon or Windows x64, and install the store's extra, "
        'pip install "drivine[postgres]" for one. If you need this platform, open an issue or a pull request at '
        "https://github.com/liberation-data/drivine-cypher-spec."
    )


@dataclass(frozen=True)
class VectorIndexEntry:
    """
    A vector index of the graph as the module's request gives it (`graph.vectorIndexes`), which
    `db.index.vector.queryNodes` finds by `name`: a SQL store keeps no index a statement can name, so the library says
    which there are, as the graph's catalog records them (see vector_index_records). The name is left out where it is
    `<label>_<property>_vector`, which the module then finds it by.
    """

    label: str
    property: str
    dimensions: int
    similarity: Literal["COSINE", "EUCLIDEAN"]
    name: str | None = None
    table: str | None = None
    """
    On SQLite, the side table of packed embeddings the record names (its `object_name`), where it and its queue are
    there: given as `graph.vectorTables`, so the procedure reads it (liberation-data/drivine-cypher-spec#834).
    """

    def effective_name(self) -> str:
        """The name the module finds the index by: its own, or `<label>_<property>_vector`."""
        return self.name if self.name is not None else f"{self.label}_{self.property}_vector"

    def written(self) -> dict[str, Any]:
        """The index as the request has it, `{name, label, property, dimensions, similarity}`."""
        return {
            **({"name": self.name} if self.name is not None else {}),
            "label": self.label,
            "property": self.property,
            "dimensions": self.dimensions,
            "similarity": self.similarity,
        }


def compile_cypher(
    cypher: str,
    parameters: Mapping[str, Any],
    store: SharedStore,
    graph: str,
    nulls_equal_stored: bool = True,
    era_stored: bool = True,
    indexed_properties: Iterable[tuple[str, str]] = (),
    temporal_arithmetic_stored: bool = True,
    fail_stored: bool = False,
    list_text_stored: bool = False,
    vector_indexes: Sequence[VectorIndexEntry] = (),
    casing_stored: bool = True,
) -> CompiledCypher:
    """
    The statement compiled to the store's SQL over the graph's tables, with the values its parameters are bound to. On
    Oracle `nulls_equal_stored`, `era_stored` and `temporal_arithmetic_stored` say whether it may call the functions the
    graph is made with, and
    `indexed_properties`, each a label and a property, are the labelled indexes a key equality may be read through (see
    oracle_indexed_properties). On Postgres and Oracle `fail_stored` says whether a refusal as a row reaches it calls
    the graph's `<graph>_fail`, which fails with the compiler's message (drivine-cypher-spec#400); left out, it doesn't,
    and the statement fails by reading the message as a number. A statement the compiler refuses is a DrivineError
    with the compiler's message, as the spec's refusals pin it. On Postgres `list_text_stored` says whether `toString()`
    of a list of open kind calls the graph's `<graph>_list_text` (drivine-cypher-spec#566); left out, the statement
    writes the list's text out where it is read, which gives the same text. `vector_indexes` are the graph's vector
    indexes, which `db.index.vector.queryNodes` finds by name: one not among them is refused as Neo4j refuses an index
    that doesn't exist. On Oracle `casing_stored` says whether `toLower()` and `toUpper()` call the graph's functions of
    casing, `<graph>_lower`, `<graph>_lower_short`, `<graph>_upper` and `<graph>_upper_short`
    (liberation-data/drivine-cypher-spec#919); false, they write the casing out where they are read, the same text.
    """
    request = json.dumps(
        {
            "store": store.lower(),
            "graph": _graph(
                store,
                graph,
                nulls_equal_stored,
                era_stored,
                sorted(set(indexed_properties)),
                temporal_arithmetic_stored=temporal_arithmetic_stored,
                fail_stored=fail_stored,
                list_text_stored=list_text_stored,
                vector_indexes=vector_indexes,
                casing_stored=casing_stored,
            ),
            "cypher": cypher,
            "parameters": written(parameters),
        },
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )
    answer: dict[str, Any] = json.loads(_compiler(lambda: not_installed(store))(request))
    if "refusal" in answer:
        raise DrivineError(answer["refusal"])
    if "error" in answer:
        raise DrivineError(f"The Cypher compiler can't read the request: {answer['error']}")
    # What it warns of, such as a RETURN of several items, logged as drivine4j logs it.
    warnings: list[str] = answer.get("warnings") or []
    for warning in warnings:
        logger.warning(warning)
    stored: dict[str, Any] = answer.get("storedFunctions") or {}
    setup = tuple(answer.get("setup") or ())
    return CompiledCypher(
        sql=answer["sql"],
        parameters=decoded(answer["parameters"]),
        setup=setup,
        calls_stored_nulls_equal=bool(stored.get("nullsEqual", False)),
        calls_stored_era=bool(stored.get("era", False)),
        calls_stored_temporal_arithmetic=bool(stored.get("temporalArithmetic", False)),
        calls_stored_fail=_calls_fail(stored, store, graph, (answer["sql"], *setup)),
        calls_stored_casing=bool(stored.get("casing", False)),
        non_finite=bool(answer.get("nonFinite", False)),
        # The write level the floor is raised to, 1: any level at all means raise it (drivine-cypher-spec#255).
        raises_floor=bool(answer.get("raisesFloor")),
    )


def _calls_fail(stored: Mapping[str, Any], store: SharedStore, graph: str, statements: Iterable[str]) -> bool:
    """
    Whether the statements, a compiled statement and those run before it, call the graph `graph`'s `<graph>_fail`:
    read from their SQL, as drivine4j reads it, since the compiler may write a failure into SQL it then sets aside,
    which Oracle's flag still counts. On Postgres a write's guard over values only the row tells is a statement run
    before it, and the answer has no flag.
    """
    call = f"{graph}_fail("
    flagged = bool(stored.get("fail", store == "POSTGRES"))
    return flagged and any(call in it for it in statements)


FragmentPart = Literal["condition", "value", "order"]
"""
What a fragment is (the module's README, "Fragments"): a `condition` a `WHERE` keeps rows by, a `value` the library's
SQL groups or binds by, or an `order`, the terms an `ORDER BY` sorts by.
"""


@dataclass(frozen=True)
class FragmentVariable:
    """
    A row of the library's own SQL that a fragment's Cypher names: a node's row, with the labels the statement matched
    it by, so an equality of its property is written through that label's index; or a relationship's. The row's alias
    ends with `_`, as none the compiler names its own rows does, so a subquery the fragment writes doesn't take the
    library's row for one of its own: the module refuses any other.
    """

    row: str
    labels: tuple[str, ...] = ()
    relationship: bool = False

    def written(self) -> dict[str, Any]:
        """The variable as the request has it."""
        if self.relationship:
            return {"relationship": self.row}
        return {"node": self.row, "labels": list(self.labels)}


@dataclass(frozen=True)
class SqlFragment:
    """
    A part of a statement the library writes itself, as the module compiles it: its `terms`, one for a condition or a
    value and an order's in their order, and the values its parameters are bound to, under the names the module gives
    them (`$p` as `_cy_p`, and on Oracle a key compared by its index as `_cyk_p`), which the library binds beside its
    own and no other. `hints` are the optimizer hints the statement that holds the terms carries in its outermost
    `SELECT` (on Oracle; none on Postgres and SQLite); `non_finite` says a value it gives may be NaN or an infinity,
    read back as a statement's rows are. The `calls_stored_*` flags say, on Oracle, which of the graph's functions it
    calls, as a compiled statement's do. `implied_labels` are, by each node variable, the labels of the library's that
    every row a condition keeps carries, as a test of their labelled index the row must pass holds only of a node with
    them (on Oracle; none on Postgres and SQLite): a statement needn't test those labels again.
    """

    terms: tuple[str, ...]
    parameters: Mapping[str, Any]
    non_finite: bool = False
    hints: tuple[str, ...] = ()
    implied_labels: Mapping[str, tuple[str, ...]] = field(default_factory=dict[str, tuple[str, ...]])
    calls_stored_nulls_equal: bool = False
    calls_stored_era: bool = False
    calls_stored_temporal_arithmetic: bool = False
    calls_stored_casing: bool = False

    @property
    def term(self) -> str:
        """The one term of a condition or a value."""
        if len(self.terms) != 1:
            raise DrivineError(f"A fragment of {len(self.terms)} terms is no condition or value: {self.terms}")
        return self.terms[0]


FRAGMENTS_CACHED = 2048
"""
How many of the module's answers to a fragment request are kept, by the request's text: a statement's fragments are
asked again for each load of the same query, and the module is called for each otherwise.
"""

_fragments_answered: OrderedDict[str, str] = OrderedDict()
"""The module's answer to each fragment request asked lately, by the request's exact text, the least recent first."""

_fragments_lock = threading.Lock()


def compile_fragment(
    store: SharedStore,
    graph: str,
    part: FragmentPart,
    cypher: str,
    variables: Mapping[str, FragmentVariable],
    parameters: Mapping[str, Any] | None = None,
    descending: bool = False,
    indexed_properties: Iterable[tuple[str, str]] = (),
    nulls_equal_stored: bool = True,
    era_stored: bool = True,
    casing_stored: bool = True,
) -> SqlFragment:
    """
    The `part` the Cypher expression `cypher` is, over the library's rows `variables`, compiled to the store's SQL over
    the graph's tables, as the module's `fragment` request answers it (its README, "Fragments"), with the values
    `parameters` bind, written as a statement's are. An order is `descending` where asked. On Oracle
    `indexed_properties`, each a label and a property, are the indexes an equality may be read through, and
    `nulls_equal_stored`, `era_stored` and `casing_stored` whether it may call the functions the graph is made with:
    with `casing_stored` false, `toLower()` and `toUpper()` write the casing out, as for a session that may not call
    the graph's functions of casing (liberation-data/drivine-cypher-spec#919). An expression the
    module refuses, of a form no object manager writes among them, is a DrivineError of its refusal.

    The answer is kept for the same request (`FRAGMENTS_CACHED`): a query's fragments are the same each time it runs.
    """
    fragment: dict[str, Any] = {part: cypher}
    if part == "order" and descending:
        fragment["descending"] = True
    fragment["variables"] = {name: it.written() for name, it in variables.items()}
    request = json.dumps(
        {
            "store": store.lower(),
            "graph": _graph(
                store,
                graph,
                nulls_equal_stored,
                era_stored,
                sorted(set(indexed_properties)),
                casing_stored=casing_stored,
            ),
            "fragment": fragment,
            "parameters": written(parameters or {}),
        },
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )
    with _fragments_lock:
        text = _fragments_answered.get(request)
        if text is not None:
            _fragments_answered.move_to_end(request)
    if text is None:
        text = _compiler(lambda: not_installed(store))(request)
        with _fragments_lock:
            _fragments_answered[request] = text
            while len(_fragments_answered) > FRAGMENTS_CACHED:
                _fragments_answered.popitem(last=False)
    answer: dict[str, Any] = json.loads(text)
    if "refusal" in answer:
        raise DrivineError(answer["refusal"])
    if "error" in answer:
        raise DrivineError(f"The Cypher compiler can't read the fragment request: {answer['error']}")
    stored: dict[str, Any] = answer.get("storedFunctions") or {}
    return SqlFragment(
        terms=tuple(answer["terms"]),
        parameters=decoded(answer.get("parameters") or {}),
        non_finite=bool(answer.get("nonFinite", False)),
        hints=tuple(answer.get("hints") or ()),
        implied_labels=_implied_labels(answer.get("impliedLabels")),
        calls_stored_nulls_equal=bool(stored.get("nullsEqual", False)),
        calls_stored_era=bool(stored.get("era", False)),
        calls_stored_temporal_arithmetic=bool(stored.get("temporalArithmetic", False)),
        calls_stored_casing=bool(stored.get("casing", False)),
    )


def _implied_labels(answered: Any) -> dict[str, tuple[str, ...]]:
    """A fragment's `impliedLabels`, by each node variable, as the module answers them: none where it gives none."""
    implied: Mapping[str, Any] = answered or {}
    return {str(name): tuple(str(it) for it in labels) for name, labels in implied.items()}


_GRAPH_ENGINES = {"NEO4J": "Neo4j", "MEMGRAPH": "Memgraph", "FALKORDB": "FalkorDB"}
"""Each graph engine's name, as a message gives it."""

_GRAPH_EXTRAS = {"NEO4J": "neo4j", "MEMGRAPH": "neo4j", "FALKORDB": "falkordb"}
"""The extra that installs each graph engine's driver: Memgraph is reached over Bolt, with Neo4j's."""


def search_not_installed(store: SearchStore) -> str:
    """
    Why a full-text search can't be written here: drivine-cypher-compiler isn't installed. A SQL store's extra installs
    it. A graph engine's doesn't, as the module has no wheel for every platform the graph engines run on: there the
    `compiler` extra installs it beside the engine's, where it has a wheel.
    """
    engine = _GRAPH_ENGINES.get(store)
    if engine is None:
        return not_installed(cast(SharedStore, store))
    if has_wheel():
        return (
            f"Full-text search on {engine} is written by drivine-cypher-compiler, which the compiler extra installs: "
            f'pip install "drivine[{_GRAPH_EXTRAS[store]},compiler]".'
        )
    machine = f"{platform.system()} {platform.machine()}".strip()
    return (
        f"Full-text search on {engine} is written by drivine-cypher-compiler, which has no wheel for {machine}: "
        "Linux with glibc, macOS on Apple Silicon and Windows x64 have one. Every other statement works here as it is."
    )


@dataclass(frozen=True)
class SearchIndex:
    """
    What the library found of a full-text index, as the module's search request gives it: on Postgres whether its
    trigram index is made, on Oracle the table its Oracle Text index is over, on SQLite its FTS5 table
    (liberation-data/drivine-cypher-spec#834), and on Neo4j and Memgraph the index's name where it isn't the one Drivine
    gives it.
    """

    trigram: bool | None = None
    oracle_text: str | None = None
    name: str | None = None
    fts5: str | None = None

    def written(self) -> dict[str, Any]:
        """The index as the request has it: what was found, and nothing that wasn't."""
        found = {"trigram": self.trigram, "oracleText": self.oracle_text, "name": self.name, "fts5": self.fts5}
        return {key: it for key, it in found.items() if it is not None}


@dataclass(frozen=True)
class SearchPlan:
    """
    A full-text search as the module writes it: on a SQL store one query of the ranked candidates, `nid` and `score`,
    the best scoring 1, which the library joins back to its node table; on a graph engine the search's head, the
    index's `CALL` and each hit's node and score against the best. Its parameters are named `_cy_ft<n>`, which no
    caller binds.

    On SQLite, where the statement reads the index's FTS5 table, `behind` and `catch_up` say how to bring the table up
    to date with the nodes first (liberation-data/drivine-cypher-spec#834): the node table's triggers, SQL alone so that
    a plain `sqlite3` still writes the store, only queue the nodes written. `behind` is a read that gives 1 where the
    queue holds a node; only then are `catch_up`'s statements run, before the statement, as a statement that writes
    takes SQLite's write lock even where it writes nothing. All three read one snapshot, in a transaction or savepoint
    of the search's own begun before `behind` (see SqliteSession.searched). Both are absent where the statement reads
    no FTS5 table.
    """

    statement: str
    parameters: dict[str, Any]
    behind: str | None = None
    catch_up: tuple[str, ...] = ()


def full_text_search(
    store: SearchStore,
    graph: str | None,
    labels: Sequence[str],
    properties: Sequence[str],
    query: str,
    index: SearchIndex | None = None,
    top_k: int | None = None,
    filtered: bool = False,
    alias: str | None = None,
    score_alias: str | None = None,
) -> SearchPlan:
    """
    The full-text search the module's `search` request asks of `store` (its README, "Full-text search"), over the graph
    named `graph` on a SQL store, as the shared module plans it: drivine4j's statements, byte for byte. `labels` are the
    root's, the index's first; `properties` every property the index covers, in the order it declares them; and on a
    graph engine `top_k` how many rows the search wants, `filtered` whether its hits are filtered after the index, and
    `alias` and `score_alias` what the head names a hit's node and score. What it warns of is logged. A query with no
    word to look for is a DrivineError of the module's refusal.
    """
    search: dict[str, Any] = {"labels": list(labels), "properties": list(properties), "query": query}
    if index is not None and index.written():
        search["index"] = index.written()
    if top_k is not None:
        search["topK"] = top_k
    if filtered:
        search["filtered"] = True
    if alias is not None:
        search["alias"] = alias
    if score_alias is not None:
        search["scoreAlias"] = score_alias
    answer = _search_answer(store, graph, {"search": search})
    warnings: list[str] = answer.get("warnings") or []
    for warning in warnings:
        logger.warning(warning)
    statement = answer.get("sql") or answer.get("cypher")
    if not isinstance(statement, str):
        raise DrivineError(f"The full-text search on {store.lower()} gave no statement.")
    behind, catch_up = _caught_up_by(answer, "full-text search", store)
    return SearchPlan(statement, decoded(answer.get("parameters") or {}), behind, catch_up)


def full_text_index_lookup(store: SharedStore, graph: str, label: str, properties: Sequence[str]) -> SearchPlan | None:
    """
    The statement that finds what the graph's catalog records of the full-text index on `label`'s `properties`, as the
    shared module writes it: on Postgres a row where its trigram index is made, on Oracle the table its Oracle Text
    index is over, on SQLite its FTS5 table, and no row where none is made. None on a store that keeps no record of it,
    as SQLite was to the module before it made an FTS5 table (liberation-data/drivine-cypher-spec#834).
    """
    answer = _search_answer(store, graph, {"searchIndex": {"label": label, "properties": list(properties)}})
    sql = answer.get("sql")
    return SearchPlan(sql, decoded(answer.get("parameters") or {})) if isinstance(sql, str) else None


@dataclass(frozen=True)
class VectorIndexFound:
    """
    What a SQLite store's catalog records of the vector index over a label's property, as the module's vector request
    gives it (`index`): the size of the embeddings it was made for, and, where the record names its side table of
    packed embeddings and the table and its queue are there, the table (liberation-data/drivine-cypher-spec#834). An
    index made by an earlier version is its record alone, `table` None, and a search of it measures each node's JSON.
    """

    dimensions: int | None = None
    table: str | None = None

    def written(self) -> dict[str, Any]:
        """The index as the request has it: what was found, and nothing that wasn't."""
        found = {"dimensions": self.dimensions, "table": self.table}
        return {key: it for key, it in found.items() if it is not None}


@dataclass(frozen=True)
class VectorSearchPlan:
    """
    A nearest search as the module writes it on a SQL store (its README, "Vector search"): one query of the candidates,
    each node's `nid`, `labels`, `props`, `stamp` and `score`, nearest first, which the library filters and trims
    without reading the node table again. `vector` names the parameter the query vector is bound under, which the
    caller binds beside `parameters`. On SQLite, where the statement reads the index's side table, `behind` and
    `catch_up` bring the table up to date first, as a full-text search's do its FTS5 table (see SearchPlan). `request`
    is the request asked, as sent.
    """

    statement: str
    parameters: dict[str, Any]
    vector: str
    request: str
    behind: str | None = None
    catch_up: tuple[str, ...] = ()


def vector_search(
    store: SearchStore,
    graph: str,
    labels: Sequence[str],
    property: str,
    similarity: str,
    size: int,
    top_k: int,
    search_k: int | None = None,
    partition_label: str | None = None,
    index: VectorIndexFound | None = None,
) -> VectorSearchPlan:
    """
    The nearest search the module's `vector` request asks of `store`, over the graph named `graph`: drivine4j's
    statement, byte for byte. `labels` are the root's, `size` the length of the vector searched for, `top_k` how many
    the search keeps, and `search_k`, where given, how many the index is asked for before the filters. A partition's
    search gives its label as `partition_label`. What the module warns of is logged; a request it refuses is a
    DrivineError of its refusal.
    """
    vector: dict[str, Any] = {
        "labels": list(labels),
        "property": property,
        "similarity": similarity,
        "size": size,
        "topK": top_k,
    }
    if search_k is not None:
        vector["searchK"] = search_k
    if partition_label is not None:
        vector["partitionLabel"] = partition_label
    if index is not None and index.written():
        vector["index"] = index.written()
    request = _search_request(store, graph, {"vector": vector})
    answer = _answered(store, request, "vector search")
    warnings: list[str] = answer.get("warnings") or []
    for warning in warnings:
        logger.debug(warning)
    statement, named = answer.get("sql"), answer.get("vector")
    if not isinstance(statement, str) or not isinstance(named, str):
        raise DrivineError(f"The vector search on {store.lower()} gave no statement.")
    behind, catch_up = _caught_up_by(answer, "vector search", store)
    return VectorSearchPlan(statement, decoded(answer.get("parameters") or {}), named, request, behind, catch_up)


def module_answer(request: Mapping[str, Any], store: str) -> dict[str, Any]:
    """
    The module's answer to a request of its JSON entry that is no statement's: the store's own statements, a layout's
    verdict, a value written or read. Where the compiler isn't installed, a DrivineError says how to install it for
    `store`, one of the SQL stores, as the module's other requests are asked only for them.
    """
    answer: dict[str, Any] = json.loads(module_text(request, store))
    return answer


def module_text(request: Mapping[str, Any], store: str) -> str:
    """The module's answer to a request of its JSON entry, as the text it gives: see `module_answer`."""
    named = cast(SharedStore, store.upper())
    entry = _compiler(lambda: not_installed(named))
    return entry(json.dumps(request, ensure_ascii=False, separators=(",", ":")))


IdSqlHelper = Literal["hasId", "planKey", "property", "hasProperty"]
"""
What the module's `idSql` request writes (its `IdSql`): `hasId`, whether the node's id is the id whose JSON, as the node
holds it, is `json`; `planKey`, the id held as the key a write plan keys a node by (see `plan_key_of`); `property`, the
property read as text, which a range index is made over; and `hasProperty`, whether the node has the property at all.
"""


def plan_key_of(store: str, json_text: str) -> str:
    """
    The key a write plan on `store` keys a node by, within the plan, of the id whose JSON, as the store's layout holds
    it, is `json_text`, as the module writes it (its `idSql` helper `planKeyOf`), and as the store reads a stored
    target's id back (`planKey`): a text marked apart, as `t:` and its text, from a temporal value or a number that
    reads alike (liberation-data/drivine-cypher-spec#391); a temporal value's tag as its text `v`; a number on Postgres
    as `numeric` writes it, with no exponent, and on SQLite as its JSON; a truth value as its word.
    """
    answer = module_answer({"idSql": {"store": store, "helper": "planKeyOf", "json": json_text}}, store)
    key = answer.get("key")
    if not isinstance(key, str):
        raise DrivineError(f"The shared module keyed no id {json_text} for {store}: {answer.get('error', 'no key')}")
    return key


_id_sql_written: dict[tuple[str, str, str, str, str | None], str] = {}
"""The SQL the module wrote for each request asked of `id_sql`, by the request: it is the same every time."""


def id_sql(store: str, helper: IdSqlHelper, alias: str, key: str, json_sql: str | None = None) -> str:
    """
    The SQL of `helper` over the property `key` of the node row `alias` on `store` ("postgres", "oracle" or "sqlite"),
    as the shared module writes it, each comparison of an id written over the expressions the store's range index and
    uniqueness constraint are made over, so the index answers it, and a temporal id's tag is equal only to the same
    value's (liberation-data/drivine-cypher-spec#107). `key` is given as the node holds it (see value_layout.held_key).
    `json_sql`, for `hasId`, is the SQL of the id's JSON as it is bound, written in as given: on Oracle and SQLite more
    than once, so it is bound by name. Cached, since the SQL is static.
    """
    request = (store, helper, alias, key, json_sql)
    sql = _id_sql_written.get(request)
    if sql is None:
        asked: dict[str, Any] = {"store": store, "helper": helper, "alias": alias, "key": key}
        if json_sql is not None:
            asked["json"] = json_sql
        answer = module_answer({"idSql": asked}, store)
        written_sql = answer.get("sql")
        if not isinstance(written_sql, str):
            raise DrivineError(f"The shared module wrote no {helper} for {store}: {answer.get('error', 'no SQL')}")
        sql = written_sql
        _id_sql_written[request] = sql
    return sql


def _search_answer(store: SearchStore, graph: str | None, asked: dict[str, Any]) -> dict[str, Any]:
    """The module's answer to a full-text request; its refusal, or its error, a DrivineError."""
    return _answered(store, _search_request(store, graph, asked), "full-text search")


def _search_request(store: SearchStore, graph: str | None, asked: dict[str, Any]) -> str:
    """A full-text or vector request of `store`, over the graph named `graph`, as the module's JSON entry reads it."""
    return json.dumps(
        {"store": store.lower(), **({"graph": {"name": graph}} if graph is not None else {}), **asked},
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _answered(store: SearchStore, request: str, what: str) -> dict[str, Any]:
    """The module's answer to a search's request; its refusal, or its error, a DrivineError."""
    answer: dict[str, Any] = json.loads(_compiler(lambda: search_not_installed(store))(request))
    if "refusal" in answer:
        raise DrivineError(answer["refusal"])
    if "error" in answer:
        raise DrivineError(f"The {what} can't be asked of the shared module: {answer['error']}")
    return answer


def _caught_up_by(answer: Mapping[str, Any], what: str, store: SearchStore) -> tuple[str | None, tuple[str, ...]]:
    """
    A search plan's check and catch-up, where it gives them: one without the other can't be run as the module means, a
    search that reads a table it can't catch up, and is a DrivineError.
    """
    behind = answer.get("behind")
    catch_up: list[str] = answer.get("catchUp") or []
    if (behind is None) != (not catch_up):
        raise DrivineError(f"The {what} on {store.lower()} gave a catch-up without its check, or one alone.")
    return behind, tuple(catch_up)


def _graph(
    store: SharedStore,
    graph: str,
    nulls_equal_stored: bool,
    era_stored: bool,
    indexed_properties: Sequence[tuple[str, str]] = (),
    temporal_arithmetic_stored: bool = True,
    fail_stored: bool = False,
    list_text_stored: bool = False,
    vector_indexes: Sequence[VectorIndexEntry] = (),
    casing_stored: bool = True,
) -> dict[str, Any]:
    """
    The graph as the request has it: Oracle's options only on Oracle, where they mean something, and `failStored` on
    Postgres and Oracle, where it is asked for. `indexed_properties`,
    each a label and a property its index is made over, is written where there are any: Oracle's indexes are a label's,
    so the module writes an equality with a value through that index only where it is told it is there (its README,
    "Fragments"); Postgres's and SQLite's answer it without being told. `vector_indexes` are written on every store
    where there are any, which is only for a statement that may search one (see vector_index_records), so every other
    request is byte for byte as it was, and on SQLite the side table of each that has one, as `vectorTables`.
    """
    written_graph = _store_graph(
        store,
        graph,
        nulls_equal_stored,
        era_stored,
        indexed_properties,
        temporal_arithmetic_stored,
        fail_stored,
        casing_stored,
    )
    if store == "POSTGRES" and list_text_stored:
        written_graph["listTextStored"] = True
    if vector_indexes:
        written_graph["vectorIndexes"] = [it.written() for it in vector_indexes]
        tables = {it.effective_name(): it.table for it in vector_indexes if it.table is not None}
        if tables:
            written_graph["vectorTables"] = tables
    return written_graph


def _store_graph(
    store: SharedStore,
    graph: str,
    nulls_equal_stored: bool,
    era_stored: bool,
    indexed_properties: Sequence[tuple[str, str]],
    temporal_arithmetic_stored: bool,
    fail_stored: bool,
    casing_stored: bool = True,
) -> dict[str, Any]:
    """The graph as the request has it, but for the options every store may be given (see `_graph`)."""
    if store != "ORACLE":
        # Only where it is asked for, so a request without it is as it was.
        return {"name": graph, **({"failStored": True} if fail_stored and store == "POSTGRES" else {})}
    # Each value a statement returns as its text in Oracle's extended JSON: a read's rows a CLOB each
    # (oracleReadsAsText), a write's all in one row (oracleRowsAsText), as Drivine for TypeScript asks. Oracle keeps a
    # document updated in place as OSON version 2, which python-oracledb's thin mode can't read (DPY-3021,
    # oracle/python-oracledb#622); encoded again (oracleReencodeJson) it still came back so on Oracle 23.26.4, and a
    # write that returned it failed after it was kept (#609). Text the driver never decodes. Each value is still
    # encoded again, so the text is of a document made anew.
    written_graph: dict[str, Any] = {
        "name": graph,
        "nullsEqualStored": nulls_equal_stored,
        "eraStored": era_stored,
        "temporalArithmeticStored": temporal_arithmetic_stored,
        **({"failStored": True} if fail_stored else {}),
        "casingStored": casing_stored,
        "oracleReencodeJson": True,
        "oracleRowsAsText": True,
        "oracleReadsAsText": True,
    }
    if indexed_properties:
        written_graph["indexedProperties"] = [[label, key] for label, key in indexed_properties]
    return written_graph


def decoded(value: Any) -> Any:
    """
    The values the answer binds, with its tags read: a float, `{"$float": "2.0"}`, the float; a decimal,
    `{"$decimal": "2.5"}`, the Decimal. Most are JSON text already, bound as such.
    """
    if isinstance(value, list):
        return [decoded(it) for it in value]  # pyright: ignore[reportUnknownVariableType]
    if isinstance(value, dict):
        if len(value) == 1 and "$float" in value:  # pyright: ignore[reportUnknownArgumentType]
            return float(value["$float"])  # pyright: ignore[reportUnknownArgumentType]
        if len(value) == 1 and "$decimal" in value:  # pyright: ignore[reportUnknownArgumentType]
            return Decimal(str(value["$decimal"]))  # pyright: ignore[reportUnknownArgumentType]
        return {key: decoded(it) for key, it in value.items()}  # pyright: ignore[reportUnknownVariableType]
    return value


def written(value: Any) -> Any:
    """
    A statement's parameters as the tagged JSON the shared compiler reads (its README, "drivine4j's own calls"), keeping
    what plain JSON loses of the kinds the compiled SQL depends on:

    - an int is an integer, however large, and a bool a boolean; a float with a fraction or an exponent is a JSON
      number, as Python writes every finite float (`2.0`, `1e-07`), and NaN and the infinities are
      `{"$float": "NaN"}`, `{"$float": "Infinity"}`, `{"$float": "-Infinity"}`;
    - a Decimal is an integer where it is whole and finite, otherwise the float nearest it, as Drivine bound one before;
    - a datetime is `{"$temporal": "DATE_TIME"}` with its ISO 8601 text where it has an offset, `LOCAL_DATE_TIME` where
      it has none; a date `DATE`; a time `TIME` or `LOCAL_TIME` alike; a timedelta `DURATION`, as the Neo4j driver
      sends each; a datetime or time at an offset that isn't a whole number of minutes is refused (`_to_the_minute`);
    - bytes, a bytearray or a memoryview are `{"$bytes": "<base64>"}`;
    - an Enum is its value;
    - a list, tuple, set, frozenset or iterator is the list of its items; a map is its entries, wrapped as
      `{"$map": {...}}` where a key starts with `$`, so no map a caller binds is read as a tag.

    A temporal value's text a row gave (value_layout.TagText) is that value again, of the kind its tag was: a node
    loaded and saved back keeps it as the store held it, and a lookup by it finds the node (drivine-python#561).

    Any other value is refused, naming its type.
    """
    if isinstance(value, TagText):
        return {"$temporal": _TAG_KINDS[value.kind], "text": str(value)}
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, Enum):
        return written(value.value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return _float(value)
    if isinstance(value, Decimal):
        if value.is_nan():  # A signalling NaN too, which float() refuses.
            return {"$float": "NaN"}
        if value.is_finite() and value == value.to_integral_value():
            return int(value)
        return _float(float(value))
    if isinstance(value, datetime):
        kind = "DATE_TIME" if value.utcoffset() is not None else "LOCAL_DATE_TIME"
        return {"$temporal": kind, "text": _to_the_minute(value.isoformat(), value.utcoffset())}
    if isinstance(value, date):
        return {"$temporal": "DATE", "text": value.isoformat()}
    if isinstance(value, time):
        kind = "TIME" if value.utcoffset() is not None else "LOCAL_TIME"
        return {"$temporal": kind, "text": _to_the_minute(value.isoformat(), value.utcoffset())}
    if isinstance(value, timedelta):
        return {"$temporal": "DURATION", "text": duration(value)}
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"$bytes": base64.b64encode(bytes(value)).decode("ascii")}  # pyright: ignore[reportUnknownArgumentType]
    if isinstance(value, Mapping):
        entries = {str(key): written(it) for key, it in value.items()}  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
        return {"$map": entries} if any(key.startswith("$") for key in entries) else entries
    if isinstance(value, (list, tuple, set, frozenset, Iterator)):
        return [written(it) for it in value]  # pyright: ignore[reportUnknownVariableType]
    raise DrivineError(f"A parameter of type {type(value).__name__} can't be bound to a Cypher statement.")


_TAG_KINDS = {
    "date": "DATE",
    "datetime": "DATE_TIME",
    "localdatetime": "LOCAL_DATE_TIME",
    "time": "TIME",
    "localtime": "LOCAL_TIME",
    "duration": "DURATION",
}
"""Each kind of tag the module writes, as a parameter names the temporal value of it."""


def _to_the_minute(text: str, offset: timedelta | None) -> str:
    """
    `text`, a temporal value's ISO text, where its offset is a whole number of minutes; refused by name where it isn't,
    as a zone's local mean time is (`Africa/Monrovia` before 1972, `-00:44:30`), which `isoformat` writes with its
    seconds: the store layout holds an offset to the minute, and the module bound such a tag as a text
    (liberation-data/drivine-cypher-spec#357). Drivine for TypeScript refuses it alike (liberation-data/drivine#767).
    """
    if offset is not None and offset % timedelta(minutes=1):
        raise DrivineError(
            f"A temporal parameter at an offset with seconds ({text}) can't be bound on a SQL store, which holds an "
            "offset to the minute."
        )
    return text


def _float(value: float) -> Any:
    if math.isnan(value):
        return {"$float": "NaN"}
    if math.isinf(value):
        return {"$float": "Infinity" if value > 0 else "-Infinity"}
    return value


def duration(value: timedelta) -> str:
    """
    A timedelta as an ISO 8601 duration of its days and its time, as the Neo4j driver sends one, its days apart:
    `P1DT2H`, `P-1DT23H` for an hour less, `PT0S` for none.
    """
    if not value:
        return "PT0S"
    hours, rest = divmod(value.seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    fraction = Decimal(seconds) + Decimal(value.microseconds) / 1_000_000
    clock = "".join(
        f"{amount}{unit}"
        for amount, unit in ((hours, "H"), (minutes, "M"), (format(fraction.normalize(), "f"), "S"))
        if amount and amount != "0"
    )
    return f"P{f'{value.days}D' if value.days else ''}{f'T{clock}' if clock else ''}"


def drained(parameters: Mapping[str, Any]) -> dict[str, Any]:
    """
    The parameters, with each iterator in them, at any depth, the list of its items: an iterator gives its items only
    once, and a statement may be compiled more than once (on Oracle, again to call none of the graph's stored functions
    the session may not), so a later compile would bind it as empty.
    """
    return {key: _drained(it) for key, it in parameters.items()}


def _drained(value: Any) -> Any:
    if isinstance(value, Iterator):
        return [_drained(it) for it in value]  # pyright: ignore[reportUnknownVariableType]
    if isinstance(value, Mapping):
        return {key: _drained(it) for key, it in value.items()}  # pyright: ignore[reportUnknownVariableType]
    if isinstance(value, (list, tuple)) and not isinstance(value, str):
        items = [_drained(it) for it in value]  # pyright: ignore[reportUnknownVariableType]
        return items if any(a is not b for a, b in zip(items, value, strict=True)) else value  # pyright: ignore[reportUnknownArgumentType, reportUnknownVariableType]
    if isinstance(value, Iterable) and not isinstance(value, (str, bytes, bytearray, memoryview, set, frozenset)):
        return [_drained(it) for it in value]  # pyright: ignore[reportUnknownVariableType]
    return value  # pyright: ignore[reportUnknownVariableType]
