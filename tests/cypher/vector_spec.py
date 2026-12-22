"""
The Cypher spec's vector.yaml, in tests/cypher: the nodes a search of a vector index finds, and their scores, by Neo4j's
db.index.vector.queryNodes() and Cypher 25's SEARCH, and the vector.similarity functions, on each store. The three
Drivine libraries run the same file; README.md there describes it ("Vector search"). A step is one of queries.yaml's,
read by cypher_spec, with its `today`, which is not read: what it records is held in cypher_spec.HELD["vector.yaml"], or
listed in NOT_HELD where drivine-python passes it. Rows are compared as cypher_spec.check_rows compares a SCORED file's.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from drivine.backend.cypher import quote_name
from drivine.schema.schema_item import SchemaItem
from drivine.schema.vector_index_spec import SimilarityFunction
from tests.cypher.cypher_spec import GROUPS, HELD, Case, Hold, cases_of, read

FILE = "vector.yaml"

STORES = frozenset({"neo4j", "postgres", "oracle", "sqlite"})
"""
The stores the file runs on: `sql` names the last three. Memgraph and FalkorDB run none of it, as each has a vector
search procedure of its own, which Drivine is to refuse these statements there naming (drivine-cypher-spec#214).
"""


def named(names: Sequence[str], store: str) -> bool:
    """Whether `names`, stores or groups, take in `store`."""
    return any(it == store or store in GROUPS.get(it, set()) for it in names)


def _known(names: Sequence[str], where: str) -> None:
    """Fails where `names` has one that is no store the file runs on and no group, so that a typo is not passed over."""
    unknown = [it for it in names if it not in STORES and it != "sql"]
    if unknown:
        raise ValueError(f"{where} names {unknown}, no store or group of vector.yaml")


def _only(entries: Mapping[str, Any], keys: set[str], where: str) -> None:
    """Fails on a key the runner doesn't know, so that a spec tag's new key is read, not passed over."""
    unknown = set(entries) - keys
    if unknown:
        raise ValueError(f"{where} has keys the runner doesn't read: {sorted(unknown)}")


@dataclass(frozen=True)
class VectorIndex:
    """
    A vector index the file makes, a schema spec as store.yaml writes one, under the `name` its statements search by:
    the name Neo4j's schema DDL gives it, which a SQL store records as an alias of the schema API's own name for it.
    """

    label: str
    property: str
    name: str
    dimensions: int
    similarity: SimilarityFunction

    @staticmethod
    def of(entries: Mapping[str, Any]) -> VectorIndex:
        _only(entries, {"kind", "label", "properties", "name", "options"}, "An index of vector.yaml")
        if entries["kind"] != "VECTOR_INDEX":
            raise ValueError(f"vector.yaml makes vector indexes alone, not {entries['kind']}")
        options: Mapping[str, Any] = entries["options"]
        _only(options, {"dimensions", "similarity"}, f"The options of vector.yaml's index {entries['name']}")
        (prop,) = entries["properties"]
        similarity = options["similarity"]
        if similarity not in ("COSINE", "EUCLIDEAN"):
            raise ValueError(f"vector.yaml's index {entries['name']} scores by {similarity}, not COSINE or EUCLIDEAN")
        return VectorIndex(entries["label"], prop, entries["name"], options["dimensions"], similarity)

    def ddl(self) -> str:
        """
        Neo4j's DDL for the index under its name: on Neo4j the index's own name, and on a SQL store, whose schema
        commands ensure the spec as the schema API does, the name kept as an alias of the API's. `IF NOT EXISTS`, so
        that one a case made before is made again as nothing but its alias.
        """
        return (
            f"CREATE VECTOR INDEX {quote_name(self.name)} IF NOT EXISTS FOR (n:{quote_name(self.label)}) "
            f"ON n.{quote_name(self.property)} OPTIONS {{indexConfig: {{`vector.dimensions`: {self.dimensions}, "
            f"`vector.similarity_function`: '{self.similarity.lower()}'}}}}"
        )

    def held_as(self, item: SchemaItem) -> bool:
        """Whether a vector index the store lists is this one: of its label, property and shape, under its name."""
        return (item.label, item.properties[:1], item.dimensions, item.similarity) == (
            self.label,
            (self.property,),
            self.dimensions,
            self.similarity,
        ) and (item.name == self.name or self.name in item.aliases)


@dataclass(frozen=True)
class VectorSpec:
    graph: str
    """The Cypher that writes the graph each case searches."""
    indexes: tuple[VectorIndex, ...]
    """The vector indexes each case makes, before the graph is written."""
    cases: list[Case]

    def case(self, name: str) -> Case:
        return next(it for it in self.cases if it.name == name)


_STEP_KEYS = {"cypher", "parameters", "rows", "error", "only", "except", "note", "today"}
"""The keys of a step, as README.md's "Vector search" gives them: those of queries.yaml it names, and `today`."""


def load() -> VectorSpec:
    """tests/cypher/vector.yaml, every key of it known to the runner, and every store a step names one it runs on."""
    return of(read(FILE))


def of(content: Mapping[str, Any]) -> VectorSpec:
    """vector.yaml's content, as `read` gives it: a key the runner doesn't read, or a store it doesn't run, fails."""
    _only(content, {"graph", "indexes", "cases"}, FILE)
    for case in content["cases"]:
        _only(case, {"name", "description", "steps"}, f"Case {case.get('name')!r} of vector.yaml")
        for index, step in enumerate(case["steps"]):
            where = f"vector.yaml, {case['name']}, step {index + 1},"
            _only(step, _STEP_KEYS, where)
            _known([*step.get("only", ()), *step.get("except", ())], where)
            for today in step.get("today") or ():
                _only(today, {"stores", "rows", "error", "issue"}, f"{where} its today")
                _known(today["stores"], f"{where} its today")
    return VectorSpec(content["graph"], tuple(VectorIndex.of(it) for it in content["indexes"]), cases_of(content))


NOT_HELD: dict[str, list[Hold]] = {}
"""
The steps vector.yaml's `today` says a store fails that drivine-python passes, and why: they are checked as any other
step is. With cypher_spec.HELD["vector.yaml"], they are every step `today` names.
"""


def check_holds(spec: VectorSpec, held: Mapping[str, Sequence[Hold]] | None = None) -> None:
    """Each hold names a case and steps the file has, and stores or groups it runs on."""
    for name, holds in (HELD.get(FILE, {}) if held is None else held).items():
        case = next((it for it in spec.cases if it.name == name), None)
        if case is None:
            raise ValueError(f'vector.yaml has no case "{name}" to hold')
        missing = [it for hold in holds for it in hold.steps or () if not 1 <= it <= len(case.steps)]
        if missing:
            raise ValueError(f"vector.yaml, {name} has no step {missing} to hold: it has {len(case.steps)}")
        for hold in holds:
            _known(hold.on, f"vector.yaml, {name}: a hold")
