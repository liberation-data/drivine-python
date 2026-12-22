"""
The Cypher spec's search.yaml, in tests/cypher: the nodes a full-text search (`load_matching`) finds on each store, and
how closely each store ranks a corpus's nodes as Neo4j's full-text index does. The three Drivine libraries run the same
file; README.md there describes it ("Full-text search"). A step's `today` and `note`, and a bar's `target`, `measured`
and `note`, are not read: what `today` records is held here, in HELD, or listed in NOT_HELD where drivine-python passes
it. drivine4j's SearchSpec, ported.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any

from tests.cypher.cypher_spec import SPEC, read

STORES = frozenset({"neo4j", "memgraph", "falkordb", "postgres", "oracle", "oracle-text", "sqlite"})
"""The stores a search runs on: `oracle` is Oracle with no full-text index made, `oracle-text` with it made."""

GROUPS = {
    "graph": frozenset({"neo4j", "memgraph", "falkordb"}),
    "sql": frozenset({"postgres", "oracle", "oracle-text", "sqlite"}),
}
"""The groups a step may name for its stores: the graph engines (Neptune has no full-text search) and the SQL stores."""


def named(names: Sequence[str], store: str) -> bool:
    """Whether `names`, stores or groups, take in `store`."""
    return any(it == store or store in GROUPS.get(it, frozenset()) for it in names)


def _known(names: Sequence[str], where: str) -> None:
    """Fails where `names` has one that is no store or group, so that a typo or a new store is not passed over."""
    unknown = [it for it in names if it not in STORES and it not in GROUPS]
    if unknown:
        raise ValueError(f"{where} names {unknown}, no store or group")


def _only(entries: Mapping[str, Any], keys: set[str], where: str) -> None:
    """Fails on a key the runner doesn't know, so that a spec tag's new key is read, not passed over."""
    unknown = set(entries) - keys
    if unknown:
        raise ValueError(f"{where} has keys the runner doesn't read: {sorted(unknown)}")


@dataclass(frozen=True)
class Index:
    """A full-text index the file makes: search.yaml makes full-text indexes alone."""

    label: str
    properties: tuple[str, ...]

    @staticmethod
    def of(entries: Mapping[str, Any]) -> Index:
        _only(entries, {"kind", "label", "properties"}, "An index of search.yaml")
        if entries["kind"] != "FULLTEXT_INDEX":
            raise ValueError(f"search.yaml makes full-text indexes alone, not {entries['kind']}")
        return Index(entries["label"], tuple(entries["properties"]))


@dataclass(frozen=True)
class Search:
    """A search: a label, the properties of its full-text index, a query as a user writes it, and the most hits."""

    label: str
    properties: tuple[str, ...]
    query: str
    top_k: int

    @staticmethod
    def of(entries: Mapping[str, Any]) -> Search:
        _only(entries, {"label", "properties", "query", "topK"}, "A search of search.yaml")
        return Search(entries["label"], tuple(entries["properties"]), entries["query"], entries["topK"])


@dataclass(frozen=True)
class Step:
    search: Search
    ids: tuple[str, ...] | None = None
    """The hits, by `id`, in any order."""
    ranked: tuple[str, ...] | None = None
    """The hits, by `id`, best first."""
    error: str | None = None
    """The message the search is refused with."""
    only: tuple[str, ...] | None = None
    except_: tuple[str, ...] = ()

    @staticmethod
    def of(entries: Mapping[str, Any]) -> Step:
        _only(entries, {"search", "ids", "ranked", "error", "only", "except", "today", "note"}, "A step of search.yaml")
        step = Step(
            Search.of(entries["search"]),
            tuple(entries["ids"]) if "ids" in entries else None,
            tuple(entries["ranked"]) if "ranked" in entries else None,
            entries.get("error"),
            tuple(entries["only"]) if "only" in entries else None,
            tuple(entries.get("except", ())),
        )
        if sum(it is not None for it in (step.ids, step.ranked, step.error)) != 1:
            raise ValueError(f"A step of search.yaml gives one of ids, ranked and error: {step.search}")
        _known([*(step.only or ()), *step.except_], f"A step of search.yaml, {step.search},")
        return step

    def runs_on(self, store: str) -> bool:
        return (self.only is None or named(self.only, store)) and not named(self.except_, store)


@dataclass(frozen=True)
class Case:
    name: str
    steps: tuple[Step, ...]

    @staticmethod
    def of(entries: Mapping[str, Any]) -> Case:
        _only(entries, {"name", "description", "note", "steps"}, f"Case {entries.get('name')!r} of search.yaml")
        return Case(entries["name"], tuple(Step.of(it) for it in entries["steps"]))


@dataclass(frozen=True)
class WriteStep:
    """
    A step of search.yaml's `writes`: a `write`, Cypher; a `plain` write, SQL on SQLite (`{nodes}` the graph's node
    table), as a tool other than Drivine writes the store, and Cypher on every other store; or a `search`, which gives
    `ids`, in any order.
    """

    write: str | None = None
    plain: Mapping[str, str] | None = None
    search: Search | None = None
    ids: tuple[str, ...] = ()

    @staticmethod
    def of(entries: Mapping[str, Any]) -> WriteStep:
        _only(entries, {"write", "plain", "search", "ids", "note"}, "A step of search.yaml's writes")
        if sum(it in entries for it in ("write", "plain", "search")) != 1:
            raise ValueError(f"A step of search.yaml's writes is a write, a plain write or a search: {entries}")
        if "plain" in entries:
            _only(entries["plain"], {"sqlite", "cypher"}, "A plain write of search.yaml's writes")
        if ("search" in entries) != ("ids" in entries):
            raise ValueError(f"A search of search.yaml's writes gives its ids, and only a search does: {entries}")
        return WriteStep(
            entries.get("write"),
            entries.get("plain"),
            Search.of(entries["search"]) if "search" in entries else None,
            tuple(entries.get("ids", ())),
        )

    def written(self, store: str, nodes: str) -> tuple[str, bool]:
        """What a write step runs on `store`, and whether it is SQL: a plain write is SQLite's own, over `nodes`."""
        if self.write is not None:
            return self.write, False
        assert self.plain is not None, "A search writes nothing"
        if store == "sqlite":
            return self.plain["sqlite"].replace("{nodes}", nodes), True
        return self.plain["cypher"], False


@dataclass(frozen=True)
class Writes:
    """
    A full-text index kept as its nodes are written (liberation-data/drivine-cypher-spec#834): `index` made over the
    nodes `graph` writes, then each step in order.
    """

    graph: str
    index: Index
    steps: tuple[WriteStep, ...]

    @staticmethod
    def of(entries: Mapping[str, Any]) -> Writes:
        _only(entries, {"recorded", "graph", "index", "steps"}, "search.yaml's writes")
        return Writes(entries["graph"], Index.of(entries["index"]), tuple(WriteStep.of(it) for it in entries["steps"]))


@dataclass(frozen=True)
class Bar:
    """
    Over the queries Neo4j gives any hit for, at least `same_top` of them have Neo4j's top hit first, and the mean of
    how many of the top five are in Neo4j's top five, as sets, is at least `overlap`.
    """

    stores: tuple[str, ...]
    same_top: int
    overlap: float

    @staticmethod
    def of(entries: Mapping[str, Any]) -> Bar:
        _only(entries, {"stores", "sameTop", "overlap", "target", "measured", "note"}, "A bar of search.yaml")
        _known(entries["stores"], "A bar of search.yaml")
        return Bar(tuple(entries["stores"]), entries["sameTop"], float(entries["overlap"]))


@dataclass(frozen=True)
class Agreement:
    same_top: int
    overlap: float
    asked: int

    def __str__(self) -> str:
        return (
            f"the same top hit as Neo4j for {self.same_top} of {self.asked} queries, and a mean of "
            f"{self.overlap:.3f} of the top five in common"
        )


@dataclass(frozen=True)
class Ranking:
    """Neo4j's own ranking of a corpus, and the bar each store's must reach, Neo4j's own included."""

    corpus: str
    """The corpus, beside search.yaml: a node each, `{id, title, body}`."""
    write: str
    """The Cypher that writes the corpus, bound as `$rows`."""
    index: Index
    label: str
    properties: tuple[str, ...]
    top: int
    """The hits each query asks for."""
    bars: tuple[Bar, ...]
    queries: tuple[tuple[str, tuple[str, ...]], ...]
    """Each query, and Neo4j's hits for it, best first."""

    @staticmethod
    def of(entries: Mapping[str, Any]) -> Ranking:
        _only(
            entries,
            {"corpus", "write", "index", "search", "top", "recorded", "bars", "queries"},
            "search.yaml's ranking",
        )
        _only(entries["search"], {"label", "properties"}, "search.yaml's ranking's search")
        for query in entries["queries"]:
            _only(query, {"query", "neo4j"}, "A query of search.yaml's ranking")
        ranking = Ranking(
            entries["corpus"],
            entries["write"],
            Index.of(entries["index"]),
            entries["search"]["label"],
            tuple(entries["search"]["properties"]),
            entries["top"],
            tuple(Bar.of(it) for it in entries["bars"]),
            tuple((it["query"], tuple(it["neo4j"])) for it in entries["queries"]),
        )
        for store in STORES:
            if sum(named(it.stores, store) for it in ranking.bars) > 1:
                raise ValueError(f"search.yaml holds {store}'s ranking to more than one bar")
        return ranking

    def bar(self, store: str) -> Bar | None:
        """The bar `store` is held to, if one is: the file gives every store one, `neo4j` too, against its recording."""
        held = [it for it in self.bars if named(it.stores, store)]
        return held[0] if held else None

    def agreement(self, ranked: Mapping[str, Sequence[str]]) -> Agreement:
        """How closely `ranked`, each query's best `top` hits on a store, agrees with Neo4j's."""
        asked = [(query, neo4j) for query, neo4j in self.queries if neo4j]
        same_top = sum(1 for query, neo4j in asked if list(ranked[query][:1]) == [neo4j[0]])
        overlap = sum(len(set(ranked[query][: self.top]) & set(neo4j)) for query, neo4j in asked) / len(asked)
        return Agreement(same_top, overlap, len(asked))

    def rows(self) -> list[dict[str, Any]]:
        """The corpus: a section of Drivine's docs to a node, `{id, title, body}`."""
        return json.loads((SPEC / self.corpus).read_text(encoding="utf-8"))


@dataclass(frozen=True)
class SearchSpec:
    graph: str
    """The Cypher that writes the graph each case searches."""
    indexes: tuple[Index, ...]
    """The full-text indexes made before the graph is written, on every store but `oracle`."""
    cases: tuple[Case, ...]
    ranking: Ranking
    writes: Writes | None = None
    """The index kept as its nodes are written, where the file's tag has it (drivine-cypher-spec#834)."""

    def case(self, name: str) -> Case:
        return next(it for it in self.cases if it.name == name)


def load() -> SearchSpec:
    """tests/cypher/search.yaml, every key of it known to the runner."""
    content = read("search.yaml")
    _only(content, {"graph", "indexes", "cases", "writes", "ranking"}, "search.yaml")
    return SearchSpec(
        content["graph"],
        tuple(Index.of(it) for it in content["indexes"]),
        tuple(Case.of(it) for it in content["cases"]),
        Ranking.of(content["ranking"]),
        Writes.of(content["writes"]) if "writes" in content else None,
    )


@dataclass(frozen=True)
class Hold:
    """
    Steps held for `issue` on the stores or groups `on`: `steps` (from 1), or every step of the case where None. Each is
    run, and must fail as the store fails today; one that passes fails its case, so that the hold is taken out when the
    issue's fix lands.
    """

    issue: str
    on: tuple[str, ...]
    steps: tuple[int, ...] | None = None


_MEMGRAPH = "liberation-data/drivine4j#762"
_ORACLE_TEXT = "liberation-data/drivine4j#763"
_GRAPH_ENGINES = "liberation-data/drivine-cypher-spec#100: the graph engines are given the query as it is"

HELD: dict[str, list[Hold]] = {
    "A required word": [Hold(_MEMGRAPH, ("memgraph",), (1,))],
    "NOT": [Hold(_MEMGRAPH, ("memgraph",), (2,))],
    "AND": [
        Hold("liberation-data/drivine4j#760", ("sql", "falkordb"), (1, 2, 3)),
        Hold(_MEMGRAPH, ("memgraph",), (3,)),
    ],
    "A prefix": [Hold(_MEMGRAPH, ("memgraph",), (1, 2))],
    "A word inside a longer word": [
        Hold(_MEMGRAPH, ("memgraph",), (2,)),
        Hold(_ORACLE_TEXT, ("oracle-text",), (2,)),
    ],
    "Unicode letters and digits": [Hold(_ORACLE_TEXT, ("oracle-text",), (2,))],
    "A field": [
        Hold(_MEMGRAPH, ("memgraph",), (1, 2, 3, 4)),
        Hold("liberation-data/drivine4j#761", ("sql", "falkordb"), (2, 3, 4)),
    ],
    "Escapes": [Hold("liberation-data/drivine4j#765", ("sql", "memgraph", "falkordb"), (6,))],
    "No word to look for": [Hold(_GRAPH_ENGINES, ("neo4j", "memgraph"))],
    "An empty query": [Hold(_GRAPH_ENGINES, ("neo4j", "memgraph"))],
}
"""
The steps search.yaml's `today` says a store fails, by case, as drivine4j's SearchSpec.HELD holds them, but for those in
NOT_HELD: the steps (from 1), the stores or groups they are held on, and the issue that makes them pass. The runner
doesn't read `today`.
"""

NOT_HELD: dict[str, list[Hold]] = {
    # Memgraph indexes only the first property of a text index over several when another text index was made before
    # it, as search.yaml's Doc index is (memgraph/memgraph#5353, liberation-data/drivine4j#762), so drivine4j holds
    # these. drivine-python makes a full-text index over several properties on Memgraph over the whole label (see
    # schema_grammar's Memgraph `create_full_text`), which indexes every property, and passes them.
    "Several properties": [Hold(_MEMGRAPH, ("memgraph",), (1, 2, 3))],
}
"""
The steps search.yaml's `today` says a store fails that drivine-python passes, and why: they are checked as any other
step is. With HELD, they are every step `today` names.
"""


def check_holds(spec: SearchSpec, held: Mapping[str, Sequence[Hold]] = HELD) -> None:
    """Each hold names a case and steps the file has, and stores or groups it runs on."""
    for name, holds in held.items():
        case = next((it for it in spec.cases if it.name == name), None)
        if case is None:
            raise ValueError(f'search.yaml has no case "{name}" to hold')
        missing = [it for hold in holds for it in hold.steps or () if not 1 <= it <= len(case.steps)]
        if missing:
            raise ValueError(f"search.yaml, {name} has no step {missing} to hold: it has {len(case.steps)}")
        for hold in holds:
            _known(hold.on, f"search.yaml, {name}: a hold")


def held_for(case: Case, index: int, store: str, held: Mapping[str, Sequence[Hold]] = HELD) -> Hold | None:
    """The hold of the step at `index` (from 0) of `case` on `store`, if it is held there."""
    for hold in held.get(case.name, ()):
        if named(hold.on, store) and (hold.steps is None or index + 1 in hold.steps):
            return hold
    return None


class StoreFailed(Exception):
    """A search the store failed, kept apart from the runner's own crash, which a hold does not hide."""

    def __init__(self, failure: BaseException) -> None:
        super().__init__(str(failure))
        self.message = str(failure)


def checked(case: Case, index: int, store: str, hits: Callable[[], list[str]]) -> None:
    """
    Checks the step at `index` (from 0) of `case` on `store`: `hits` gives its search's hits, by id, best first, or
    raises StoreFailed as the store fails it.
    """
    step = case.steps[index]
    where = f"{case.name}, step {index + 1}, on {store}: {step.search}"
    if step.error is not None:
        try:
            found = hits()
        except StoreFailed as failed:
            assert failed.message == step.error, f"{where}\nexpected: {step.error}\nactual:   {failed.message}"
            return
        raise AssertionError(f"Expected a failure, but gave {found}: {where}")
    found = hits()
    if step.ranked is not None:
        assert found == list(step.ranked), f"{where}\nexpected: {list(step.ranked)}\nactual:   {found}"
    else:
        assert sorted(found) == sorted(step.ids or ()), (
            f"{where}\nexpected: {sorted(step.ids or ())}\nactual:   {found}"
        )


def check_case(
    case: Case, store: str, hits: Callable[[int], list[str]], held: Mapping[str, Sequence[Hold]] = HELD
) -> None:
    """
    Checks each step of `case` that runs on `store`: `hits` gives the hits of the step at an index (from 0), by id, best
    first, or raises StoreFailed as the store fails it. A held step must still fail, by an assertion (hits or a message
    not as the file says) or as the store fails; anything else raised is raised on, so a hold doesn't hide the runner's
    own crash. A held step that passes fails the case, naming it and its issue, so that its hold is taken out.
    """
    if store not in STORES:
        raise ValueError(f"search.yaml has no store {store}: it has {sorted(STORES)}")
    passing: list[str] = []
    for index, step in enumerate(case.steps):
        if not step.runs_on(store):
            continue
        hold = held_for(case, index, store, held)
        if hold is None:
            checked(case, index, store, partial(hits, index))
            continue
        try:
            checked(case, index, store, partial(hits, index))
        except (AssertionError, StoreFailed):
            continue
        passing.append(f"step {index + 1} ({hold.issue})")
    if passing:
        raise AssertionError(
            f"search.yaml, {case.name}: {', '.join(passing)} held on {store}, and passing: take them out of HELD."
        )
