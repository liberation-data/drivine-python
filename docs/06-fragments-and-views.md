## Fragments and views

Map a node with a `NodeFragment`, and compose fragments and relationships into a `GraphView`, which loads in one
statement:

```python
from typing import Annotated

from drivine import GraphView, NodeFragment, NodeId, Relationship, RelationshipFragment, Root, TargetNode


class Person(NodeFragment, labels=["Person"]):
    uuid: Annotated[str, NodeId()]
    name: str
    bio: str | None = None


class Organization(NodeFragment, labels=["Organization"]):
    uuid: Annotated[str, NodeId()]
    name: str


class WorkHistory(RelationshipFragment):     # a relationship's properties, and the node it leads to
    start_date: str
    role: str
    target: Annotated[Organization, TargetNode()]


class PersonCareer(GraphView):
    person: Annotated[Person, Root()]
    employment_history: Annotated[list[WorkHistory], Relationship("WORKS_FOR")] = []
```

```python
gom = drivine.graph_object_manager()        # from DrivineAssembly, or StatelessGraphObjectManager(pm)

career = await gom.load(PersonCareer, uuid)
leads = await gom.load_all(PersonCareer, "n.bio CONTAINS $text", {"text": "Lead"})   # Cypher over the root, n
total = await gom.count(Person)
```

On Oracle, Postgres and SQLite a node is found by its id as the store's range index and uniqueness constraint over the
id are made, so a lookup by id reads that index, and a `date` id is one node however often it is saved. On every
store, Neo4j, Memgraph and FalkorDB too, an id given as text to `load`, `update`, `patch`, `delete` or `edges` is read
as the NodeId field's annotated type, and bound as a save writes the field, as drivine4j reads it: `"6"` finds the
node whose `int` id is 6, ISO 8601 text the node whose `date`, `datetime` or `time` id is that value (in the extended
form a save writes, of a real day and an hour before 24), `"true"` the node whose `bool` id is true, and a UUID's text
the node whose `UUID` id it is. A `str` id is the text given, so `"6"` doesn't find a node of the same labels whose id
is the number 6. Text that is no value of the type, such as `"abc"` for an `int` id, or `"6.0"`, which isn't a whole
number's text, finds no node: nothing is run, and a DEBUG line on the `drivine.node_ids` logger says why. A `None` id
finds none either, and runs nothing. Before, Neo4j, Memgraph and FalkorDB compared the id as it was given, so `"5"`
never found a node whose `int` id is 5.

A node whose id Oracle, Postgres or SQLite holds as a temporal value, such as a date another library or a Cypher
`date(...)` wrote, is refused by name when it is loaded by a class that declares the id a `str`, a number or any other
type that isn't temporal, or a union that would load the id's text as text: one with a `str` member (`str | date`), or
one with no temporal member (`int | None`). Its id would load as its text, which no lookup by the id finds, so saving it
back would make a second node. The message says what to declare instead: `Event's NodeId id is declared a str, but the
node whose id is '2026-01-05' holds it as a date: declare id as a date to load it.` A temporal id, or a union whose
temporal member loads it (`date | None`, `int | date`), loads the value, unless saving that value back would write a
different one: a `date` id over a stored `datetime` or `localdatetime`, a `datetime` id over a `date`, a time below
the microsecond, which Python can't hold, or a `timedelta` id over a duration of months or one written another way
(`P1M`, `PT24H`). Those are refused by name too, and the message names the type to declare. An
id declared `Any` loads as the text of the temporal value the store holds, and a save writes it back as that value, so
the node stays one node while the id is unchanged. A property declared `Any` is saved back the same way.

### Queries

A query is built from a class's **references**, which mirror its fields:

```python
from drivine import any_of, not_, refs

q = refs(PersonCareer)
leads = await gom.load_all(
    PersonCareer,
    where=q.person.bio.contains("Lead"),
    order_by=q.person.name.asc(),
    limit=20,
)

await gom.load_all(PersonCareer, where=[                                 # a list: all must hold
    q.employment_history.target.name.eq("Acme"),                         # across a relationship
    any_of(q.person.name.eq("Ada"), q.person.name.eq("Grace")),
    not_(q.person.bio.is_null()),
])

# one relationship that meets both, rather than each met by any
q.employment_history.any(lambda it: [it.role.eq("Engineer"), it.target.name.eq("Acme")])
q.employment_history.none(lambda it: it.role.eq("Lead"))
```

- **Operators:** `eq`, `neq`, `gt`, `gte`, `lt`, `lte`, `in_`, `not_in`, `contains`, `starts_with`, `ends_with`,
  `matches`, `contains_ignore_case`, `eq_ignore_case`, `has_item`, `is_null`, `is_not_null`. On a node:
  `instance_of(Type)`, `has_any_label(...)`, and `property(name)` or `predicate(name, operator, value)` for a property
  named at run time by its stored name.
- **Fields go by their Python names**, `q.start_date`, and Drivine writes the stored names. A field the class doesn't
  have fails as the query is written, naming it and the class. `q.x == 1` raises: write `q.x.eq(1)`.
- **Order and pages:** `order_by` takes terms, `asc()` or `desc()`, then `nulls_first()` or `nulls_last()`; `limit`
  and `skip` apply in the database. An order on a list relationship's property sorts that list in each object.
- **Keyset pages:** `seek=[q.released.after(last.released), q.uuid.after(last.uuid)]`, one value for each term of
  `order_by`, ending with a unique key.
- **An order by an expression:** `plus`, `minus`, `times`, `div`, `negate`, `exp`, `floor`, `coalesce`, `case_of`
  with `above`, `below`, `at_least`, `at_most`, `equal_to`, `has_value` and the rest, all computed in the database.
- **On SQLite, Postgres and Oracle the DSL is the shared module's SQL** for the Cypher it writes for Neo4j
  ([drivine-cypher-spec#235](https://github.com/liberation-data/drivine-cypher-spec/issues/235)), so a filter, an
  order, a seek, a patch's `where` and a grouped read give the rows Neo4j does. Dates, moments and times compare as
  Cypher compares them: a moment by its instant, then its offset, so the same instant at two offsets is two values,
  unequal; a time by its time in UTC, so `time(9, tzinfo=+01:00)` is before `time(8, 30, tzinfo=UTC)`. A value is
  equal only to a saved value of its own kind, and neither before nor after another kind: a date is never a moment, a
  local moment never a moment, a local time never a time with an offset, and a text never any of them, though it names
  one. A time of a `ZoneInfo` has no offset, and is saved and compared as a local time. `not_in([])` holds for a node
  that lacks the property, as `NOT (null IN [])` does in Cypher; with values in the list it doesn't. A property whose
  stored name begins with `$` is read as the store holds it. Text is compared and ordered by its code points, as Neo4j
  orders it: on Postgres that is a **behaviour change**, as the DSL's SQL is in the `C` collation (`COLLATE "C"`) where
  it used the database's collation before, so `a, B, b` sorts as `B, a, b`, as on SQLite and Oracle. A date, a moment
  or a time is compared and ordered as Cypher compares it on every store.
- `count`, `delete`, `delete_all` and `patch` take conditions too.
- `eq_ignore_case` and `contains_ignore_case` lowercase the property and the value in the statement, by the store's
  `toLower()`, so both sides lower alike, as Neo4j does. No index reads a lowered property: on a `CaseInsensitive`
  field whose index ignores case, they compare with a lowercased copy instead, which the index serves: see below.
- **Dates and times:** a comparison with a `date`, `datetime` or `time`, a cursor after one, and an order by one are
  the shared module's SQL on Oracle, Postgres and SQLite
  ([drivine-cypher-spec#235](https://github.com/liberation-data/drivine-cypher-spec/issues/235)), which compares them
  as the values they are. A `JsonPacked` field is compared by its packed text on every store.

### Lookups that ignore case

Logging in by email whatever its case is a lookup by `eq_ignore_case` alone, and on its own it reads every node of the
label. Mark the field `CaseInsensitive()` and give it an index that ignores case:

```python
class Account(NodeFragment, labels=["Account"]):
    id: Annotated[str, NodeId()]
    email: Annotated[str, CaseInsensitive(), Unique(ignore_case=True)]

await gom.load_all(Account, where=refs(Account).email.eq_ignore_case("Ada@Example.com"))
```

- **The copy.** Every `save`, `create`, `update`, `save_all`, `patch` and `patch_all`, and the save of a view's root
  and related nodes, writes a lowercased copy of the property beside it, under `__drivine.lower.<property>` (the name it
  is stored under, after `GraphProperty`); on a SQL store, which holds a property named `$mail` as `$$mail`, the copy
  is still `__drivine.lower.$mail`. It is lowercased as Cypher's `toLower()` lowercases the value a lookup compares
  with, as Neo4j's does, not by a SQL store's own `lower`: by the graph's `<graph>_lower` on Oracle and Postgres and by
  `drivine_lower` on SQLite, the shared module's. So drivine-python, drivine4j and TypeScript's Drivine store and match
  the same thing. A property with no value has no copy. A load doesn't read it, and a flat `PropertyBag` never holds
  it. The copy is no part of whether a save changed the node, so a save that only fills one in keeps the node's stamp.
  Cypher you send yourself doesn't: see [below](#cypher-of-your-own).
- **The index.** `RangeIndex(ignore_case=True)`, `Unique(ignore_case=True)`, `range_index(label, property,
  ignore_case=True)` and `uniqueness_constraint(label, property, ignore_case=True)` are made over the copy, under their
  own names, `<Label>_<property>_ci_range` and `_ci_unique`. One that ignores case is refused on a field that isn't
  `CaseInsensitive`, since no save would keep its copy. A uniqueness constraint that ignores case refuses `A@x.com`
  beside `a@x.com`. FalkorDB can't make one: `GRAPH.CONSTRAINT` takes no property name with a dot in it
  ([FalkorDB#551](https://github.com/FalkorDB/FalkorDB/issues/551)), so it is refused there; its range index works.
- **Filling it in.** Ensuring an item that ignores case first fills the copy in on every node of the label that lacks
  it, 10,000 nodes a statement, and records that every node has it: on the store's `DrivineStore` node on the graph
  engines, in the graph's catalog on Oracle, Postgres and SQLite. An item made anew, or recreated, fills the copies in
  again. A SQL store's record holds the version of the lowering the copies were filled in by: an ensure fills in again,
  once, copies recorded by another or by none, as an earlier version recorded them (on Oracle and Postgres it lowered
  them by the store's own `lower`)
  ([drivine-cypher-spec#960](https://github.com/liberation-data/drivine-cypher-spec/issues/960)), and until then a
  lookup lowercases the property, as below.
  On Oracle, Postgres and SQLite every ensure also fills in again the copy of a property named with a `$`, though
  recorded: an earlier version wrote none, or wrote it under the held name, `__drivine.lower.$$mail`, which no lookup
  reads, so a node it saved is missed by a lookup until an ensure has run.
- **The lookup.** Once the copy is recorded, `eq_ignore_case` and `contains_ignore_case` on the field compare with the
  copy: in a load, a count, a `delete_all`, a grouped read and a patch's condition, on the root's own fields. Until
  then, and for an empty value or a related node's field, they lowercase the property, as for any field: the same
  answer, without the index. A manager knows at once what it recorded, and reads what another recorded once a minute.
- **A long text.** On Oracle the copy is written whole, as a `CLOB`, however long the text, but an index over it holds
  no copy past 4,000 bytes. So a lookup by a value that lowercases past that compares the copy as a `CLOB` on every node
  of the label instead of reading the index; a shorter one, however many characters, reads the index. Neo4j refuses to
  save a text too large for its range index over the copy.
- <a id="cypher-of-your-own"></a>**Cypher of your own keeps no copy, on any store.** Drivine runs a statement you send
  as written on the graph engines, and on Postgres, Oracle and SQLite compiles it to SQL and adds nothing to it. So a
  `SET`, `CREATE`, `MERGE` or `REMOVE` of the property leaves the copy as it was, or leaves the node without one, and so
  does SQL of your own. Once the copy is recorded, a lookup misses a node so written, or finds it by its old value. A
  node saved by a process whose fragment isn't yet `CaseInsensitive`, as while an upgrade rolls out, is missed the same
  way. Set the copy in the same statement, in a `SET` of its own after the one that writes the property, since an
  engine may read every value of one `SET` before it writes any. The same `SET` after a `REMOVE` of the property
  removes the copy.

  ```cypher
  MATCH (a:Account {id: $id})
  SET a.email = $email
  SET a.`__drivine.lower.email` = toLower(a.email)
  ```

  `lower_copies.set_clause("a", "email")` gives that last item. Or, after the writes, `recreate` the index that ignores
  case, which fills the copy in again on every node of the label:

  ```python
  await gom.indexes.recreate(range_index("Account", "email", ignore_case=True))
  ```

  A constraint that ignores case has no `recreate`: `drop` it and `ensure` it again, which fills the copies in again as
  it makes the constraint anew.

### Typed references

`refs` is untyped: Python can't derive a reference type for each field from a class, as TypeScript does. A
misspelt field still fails, but when the query is written. To have pyright or mypy check each query, and an editor
complete its fields, write typed references for your models:

```
python -m drivine.stubs myapp.models                 # writes myapp/models_refs.py and models_refs.pyi
python -m drivine.stubs myapp.models --check         # in CI: fails when the models changed since
```

Then import `refs` from the module written:

```python
from myapp.models_refs import refs

q = refs(PersonCareer)                  # PersonCareerRefs
q.person.bio.contains("Lead")           # StringRef
q.person.born.gt("1815")                # error: born is ComparableRef[int]
q.person.nmae                           # error: PersonNodes has no attribute nmae
```

Each field's reference follows from its type: text is a `StringRef`; numbers, dates and times are a
`ComparableRef`; booleans and enums a `ValueRef`; lists and sets a `ListRef`; a property bag gives any entry; and a
relationship leads to the fields of the nodes it reaches, with `any` and `none`. At run time the module is drivine's
`refs`, so nothing changes but what the checker knows. Several modules can share one: `python -m drivine.stubs
myapp.models myapp.billing --out myapp/query_refs.py`.

### The model file

The same step writes `.drivine/model.json` beside your `pyproject.toml`: your fragments, relationship fragments and
views, and how each is stored, in the [format](https://github.com/liberation-data/drivine-cypher-spec/tree/main/model)
drivine4j and Drivine (TypeScript) write too. [Drivine Studio](https://github.com/liberation-data/drivine-studio)
reads it to browse your model and load it, with the Cypher a load runs, without your application running.

It is read from the models ModelRegistry builds of your classes, so it says what a load does: each class's id is its
module and name (`myapp.models.Person`), each field's stored name is the one a save writes (`created_at` as
`createdAt`), and its type is read from its annotation. A class the registry refuses is named, and left out.

Keep the file in source control, as you would a lock file: a change to the model shows in review, and `--check` in CI
fails when it is stale. A class you remove stays in the file, marked `"removed": true`, as the store may still hold
its nodes; delete the entry by hand once it doesn't. The file is written only when it changes. `--no-model`, or
`model = false` under `[tool.drivine]` in `pyproject.toml`, writes none; a module in no project, with no
`pyproject.toml` above it, gets none either.

The sample's file is [`sample/.drivine/model.json`](../sample/.drivine/model.json).

### Grouped reads

Group a fragment's nodes by keys, with numbers about each group, in one statement:

```python
from drivine import avg, count, hop, key, path_key, refs

q = refs(Review)
top = await gom.groups.load(
    Review,
    keys={"page": key(q.page)},                                  # or path_key(Page, [hop("REVIEWS")]): the node
    aggregates={"votes": count(q.helpful.eq(True)), "rating": avg(q.rating)},
    where=q.published.is_not_null(),
    having=[("votes", "gte", 3)],
    order_by=[("votes", "desc")],
    limit=10,
)
# [{"page": "/pricing", "votes": 12, "rating": 4.5}, ...]

await gom.groups.count_by(Review, "page")                       # {"/pricing": 14, ...}
```

Aggregates are `count`, `sum_`, `avg`, `min_` and `max_`, each with an optional filter. Ties in an order are broken by
the keys, so a page of groups is the same every time. A path key's groups are ordered by its node's id, so a path key to
a class with no `NodeId` field is refused, before anything is run, on every store. On the SQL stores a key is ordered as Cypher orders it (a text,
then a boolean, then a number, no value last), a date by its
moment, and `min_` and `max_` take a value of any kind, a text or a date as well as a number, read back as the type its
field declares. A text stored as `""` is kept by `min_` and `max_`, as Cypher keeps it, on Oracle too.

- **Models are Pydantic.** A loaded fragment is validated, so a bad value fails at the load.
- **The annotation says what a relationship holds**: a fragment, a relationship fragment or a view, one or a list. A
  single relationship typed without `None` is required, so only roots that have it load; `Person | None` is
  optional. A list is required with `Relationship(..., required=True)`.
- **Properties are stored in camel case**, as TypeScript and JVM models store them: `start_date` as `startDate`.
  `GraphProperty("name")` names one, and `property_names="as_written"` keeps a class's fields as they are written.
- **A subclass is loaded as itself.** A fragment's labels are inherited, and a node loads as the most specific
  subclass whose labels it carries.
- **Recursion:** `Relationship("HAS_LOCATION", max_depth=3)` on a list of the view's own class expands three levels;
  `depth={"sub_locations": 5}` overrides it for one load.
- **More markers:** `GraphPath([hop(...), ...])` for the nodes at the end of several hops, `Count` and `Aggregate`
  computed in the query, `SortedBy`, `ReadOnly`, `Transient`, `NodeStamp`, `NodeLabels`, `PropertyBag`,
  `JsonPacked`, `NullAsDefault` and `EmptyWhenAbsent`, as in TypeScript's Drivine.
- **A path in an order:** one hop of a `GraphPath` may name an order, a property of the node it reaches by its stored
  name (`sentAt` for a field `sent_at`), lowest first unless `ascending` is `False`: `hop("HAS_MESSAGE",
  Direction.OUTGOING, "Message", "sentAt")`. A list then holds its targets in the order of the first node of that hop
  that leads to each, and a single field holds the target the first such node leads to. A node of the ordered hop
  without the property comes last, whichever way the path is read. Targets whose first nodes hold equal values come in
  no set order. A text of digits such as `'0100'` is ordered as text, and an empty text as a text, the lowest one. On
  Neo4j and the SQL stores a date is ordered by its moment, an offset's included, not by its text. Where the property
  holds values of several kinds, Neo4j, Memgraph and the SQL stores order them by kind as Cypher's ORDER BY does: lowest
  first a map, a list, a temporal value, a text, a boolean, then a number, and the other way highest first. On Neo4j and
  Memgraph the path is sorted by the engine's own ORDER BY. FalkorDB orders them as its own ORDER BY does. A group key's path names no
  order: `path_key` refuses one.
- **A set field** is stored as a list of its items, sorted where they order (as the set iterates where they don't), and
  a `JsonPacked` one packed so: a set is written alike in every process, whatever order it iterates in. `patch` writes
  one so too, and `edges.relate` writes a set property so. One that 0.1.0 wrote, in the order it iterated in, loads and
  `update` saves it, but until a save writes it again a `where` that compares the whole set, which it writes sorted,
  doesn't find it on the graph engines (on Postgres and Oracle a whole-set `where` on a set that isn't `JsonPacked`
  doesn't find it either way), and on Neo4j a save given `from_` of a `JsonPacked` one is refused.
- **A flat `PropertyBag(flat=True)`** stores each entry under its bare key and loads every property no field or other
  bag is stored under. A save refuses, before it writes anything, an entry whose key a field (the id among them) is
  stored under, one under another bag's prefix, or one beginning `__drivine.`, Drivine's own, such as the stamp.

The statements are TypeScript's, character for character: the tests check them against those TypeScript's Drivine
writes for the same models.

### Saving

```python
saved = await gom.save(career)                                       # fields that aren't None; relationships added
await gom.save(career, replace=["employment_history"])               # this list is the whole list
await gom.save(person, only=["name"])                                # or except_=["embedding"]
await gom.save(person, null_policy=NullPolicy.CLEAR)                 # a field assigned None clears its property
await gom.save(edited, from_=loaded)                                 # checked against the object as it was loaded
created = await gom.create(person)                                   # only if absent; None when it was there
updated = await gom.update(Person, uuid, lambda it: it.model_copy(update={"name": "Ada"}))
await gom.delete(PersonCareer, uuid, cascade=CascadeType.DELETE_ORPHAN)
await gom.delete_all(Person, "n.name = $name", {"name": "Ada"})

await gom.save_all(chunks)                                           # fragments in one statement per 1,000
result = await gom.patch(Session, session_id, set={"last_activity_at": now},
                         where="n.lastActivityAt IS NULL OR n.lastActivityAt < $now", bindings={"now": now})
results = await gom.patch_all(chunks, only=["embedding"])            # named fields, where each node is there

await gom.edges.relate(node_ref(Issue, a), node_ref(Person, b), "ASSIGNED_TO")
await gom.edges.unrelate(node_ref(Issue, a), node_ref(Person, b), "ASSIGNED_TO")
people = await gom.edges.load_related(node_ref(Issue, a), "ASSIGNED_TO", Person)
```

- **A save is one statement**, applied whole or not at all: the root, the relationships it drops, each related node
  and the relationship to it.
- **A save adds and removes nothing**, unless a field is named in `replace`. `removed_targets=DELETE_UNREFERENCED`
  also deletes a removed node that nothing else refers to.
- **Stamps refuse a stale save.** On a class with a `NodeStamp` field, a save of an object loaded before another
  writer changed the node raises `StaleObjectError` and writes nothing. Use the object a save returns: it carries the
  new stamp. `update` loads, applies your change and saves what it altered, again if the node changed meanwhile.
- **On Neo4j a load can be handed a stamp newer than its data.** Neo4j reads under read committed, without a snapshot,
  so a load that runs while another writer commits can find that writer's stamp and the data from before its write.
  `update` therefore compares each field of the root as it loaded it too, under the node's lock, and loads again if
  one differs: a field's value (a set field's items, in any order and each once or more, and a `JsonPacked` field's as
  the text the node held), a `PropertyBag`'s keys and their values, and the labels a `NodeLabels` field reads. A
  `save` checks the same when you give it the object as loaded, as `from_`. Without `from_` it has only the stamp to
  go on, and in that moment it can write over the other writer's change: hold on to what you loaded and pass it, or
  change the node with `update`. Where only the stamp makes the round trip, as through a web form, the stamp is all
  there is. Memgraph reads from a snapshot, FalkorDB runs no read beside a write, and Oracle and Postgres read a
  statement whole, so on them the stamp is what was read.
- **`from_` is the object as you loaded it**, when what you save is a changed copy of it. The save is then checked
  against the stamp `from_` carries, whatever stamp the copy carries, as `update` checks against what it loaded, and on
  Neo4j against each field of `from_`'s root too. A `JsonPacked` field is compared as a save packs it: `from_` holds the
  value, not the text the node held, so where another writer packed the same value with other spacing the save is
  refused, and `update`, which compares the text, is the way to change the node. A `from_` of another class, with
  another id, or with no stamp is refused before anything is written, and so is the object saved itself. A copy may
  share an unchanged root with `from_`, as a view copied to change only a relationship does; change the root through a
  copy (`model_copy`), not in place.

  ```python
  loaded = await gom.load(Person, uuid)
  # ... later, from what the user changed:
  await gom.save(loaded.model_copy(update={"email": form.email}), from_=loaded)
  ```
- **`save_all`** runs its statements in one transaction, or in yours, so a failure leaves nothing written. It writes
  the fragments' classes in the order of their names and the fragments of each in the order of their ids, so two
  batches over the same nodes take their locks in the same order. The objects come back in the order given.
- **`patch`** writes named fields of one node by id, if it meets a condition, without loading it, and says whether it
  found the node, applied the patch and changed anything. It never makes a node.
- **Edges** relate and unrelate stored nodes by id, marking both ends' stamps.
- **A cascading delete** of a view follows the relationships a save of it writes, through nested views. It leaves what
  a read-only field loads (a `ReadOnly()` field, a `GraphPath`, and a list of fragments read over several hops): other
  code writes those nodes. `DELETE_ALL` deletes every node the view reaches, and `DELETE_ORPHAN` each one that nothing
  outside the view still needs. That keeps a node something outside the view refers to, at any level, with everything
  the view holds below it: a bookmarked message keeps its attachments, and a pinned sub-session its messages and
  sub-sessions. The rest goes, the session that held a kept message among it. `DELETE_ORPHAN` isn't available on
  Memgraph. A cascading delete returns how many nodes it deleted: the root and every node the cascade took, on every
  store, as drivine4j counts them. Before #375 it counted the root alone. A view that contains itself
  (`parts: list["SessionTree"]`, with a `max_depth`) deletes what a load of it reads, every level and what each holds
  through the relationships a save writes; one that reaches below its `max_depth` is refused with a `DrivineError`
  before anything is written, saying how deep the view reads: raise the `max_depth` to cover the deepest level.
- **Outside a transaction**, a save the engine turns away because another writer held the node is run again after a
  pause. Inside one, it joins the transaction, and fails for its owner to decide.
- A save that lost its connection, or whose authorization expired, is not run again, though the Neo4j driver calls that
  retryable: it may have been applied, and a second run would find its own stamp and report a save that was applied as
  refused.

The store format, stamps included, is TypeScript's and drivine4j's, so the three can share a store.
