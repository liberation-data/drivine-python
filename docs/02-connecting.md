## Connecting

Python and TypeScript applications can share a `.env` file for Drivine. In Python, load the variables into
`os.environ` before registering a connection. These settings describe the default database.

```
DATABASE_TYPE=NEO4J
DATABASE_HOST=localhost
DATABASE_PORT=7687
DATABASE_USER=neo4j
DATABASE_PASSWORD=…
```

A second database takes a prefix, such as `ANALYTICS_DATABASE_TYPE` and `ANALYTICS_DATABASE_HOST`.
Register both databases in Python with `DatabaseRegistry`.

```python
from drivine import DatabaseRegistry, PersistenceManagerFactory

async with DatabaseRegistry() as registry:          # closes the drivers and pools on the way out
    registry.build_or_resolve_from_env()              # "default"
    registry.build_or_resolve_from_env("analytics")   # ANALYTICS_DATABASE_*

    pm = PersistenceManagerFactory(registry).get()    # the default database
    ...
```

In drivine4j, Spring Boot binds a named datasource under `database.datasources.<name>`. For the same `analytics`
database, set `database.datasources.analytics.type` or its environment variable `DATABASE_DATASOURCES_ANALYTICS_TYPE`.
The host follows the same pattern with `DATABASE_DATASOURCES_ANALYTICS_HOST`.

`DrivineAssembly` registers the default database alone; to register others, subclass it and override
`register_databases(registry)` (see [With pi-pilgrim](09-with-pi-pilgrim.md#with-pi-pilgrim)).

On FalkorDB, `DATABASE_NAME` names the graph, `graph` by default.

A `time` with an offset is saved and bound on each graph engine
([#565](https://github.com/liberation-data/drivine-python/issues/565)). Neo4j holds it as a Time of its offset, and
gives it back as a `time` of that offset. Memgraph, which has no Time, holds it as text of one width, as drivine4j
writes it, `10:11:12.000000000+02:00`, so the text sorts as the times do, and FalkorDB holds its ISO text,
`10:11:12+02:00`. A field declared `time` loads either back as the time, and a statement that returns it gives the text. A `time` without
an offset, or of a `ZoneInfo`, which gives none for a time alone, is a local time on each.

A `UUID` is saved and bound on each graph engine as its text, in lists and maps too, as drivine4j and Drivine for
TypeScript hold one ([#583](https://github.com/liberation-data/drivine-python/issues/583)): before, a save of one raised
on each. A field declared `UUID` loads the text back as the UUID, and a statement that returns it gives the text.

On Oracle, `DATABASE_NAME` is the service (`FREEPDB1`, say), and `DATABASE_DEFAULT_GRAPH_PATH` names the graph,
`drivine` by default. A graph is drivine4j's tables, `<graph>_node`, `<graph>_edge` and `<graph>_schema`, and a SQL
property graph over them, made on the first connection when they aren't there, so one store serves the JVM, Node and
Python. `<graph>_schema` records the indexes and constraints Drivine made as drivine4j records them, so each library
sees and drops the indexes the others made, and makes none beside them. A range index is two indexes, as drivine4j
makes it: one over the property whatever the label, and one over the label's nodes alone, which a filter is read
through. A uniqueness constraint comes with a range index over its properties, which stays when the constraint is
dropped. The object manager writes SQL for it, and the query DSL, grouped reads, search and schema management work as on
the graph engines. A raw `where` is SQL over the node's row, `n`: its `labels`, `props` (a JSON object keyed by stored
name) and `stamp`, say `JSON_VALUE(n.props, '$.name') = $name`, read over the row a statement calls it by, `n_` (the row
the shared module's fragments read). A property of the node may be written as Cypher writes it, `n.name = $name` (or
``n.`a name` ``), and is read as that property, one whose stored name begins with `$`, ``n.`$score` ``, by the name the
store holds it by; a property compared with `true` or `false`, or with a parameter bound to `True` or `False`, is
compared with the text a JSON boolean is read as, and to compare one with a number, read it as a number in SQL:
``CAST(n.`$score` AS NUMERIC) > $least``. Your own statements are SQL too, unless written as Cypher (see [Cypher on
Postgres, Oracle and SQLite](04-statements.md#cypher-on-postgres-oracle-and-sqlite)), and a `$name` in quoted text or a
comment, such as the JSON path `'$."$t"'`, is no parameter. The query DSL's conditions, orders, seeks and grouped reads
are the shared module's SQL for the Cypher the DSL writes for Neo4j
([drivine-cypher-spec#235](https://github.com/liberation-data/drivine-cypher-spec/issues/235)), as in compiled Cypher: a
date is compared by its moment, text is compared and ordered by its code points (`B, a, b`), and an equality of a
property with a range index or a uniqueness constraint is read through layout 2's index of the label. Each statement
carries the optimizer hints that SQL asks for. `matches` takes a regular expression as compiled Cypher's `=~` does,
matched against the whole value, in Oracle's POSIX dialect. A leading `(?i)` ignores case. A backreference is read as
Java reads it only where it is `\1` to `\8`, to a simple group; the shared module refuses any other, with why. A vector
index is a table of embeddings beside the nodes, holding those of the index's size: a node written with another size is
left out, not refused. `load_nearest` is approximate through it. With no index made, or one of another size than the
vector's, it measures every node of the label whose embedding is of the vector's size, and is exact.

Each session of Drivine's Oracle pool makes no adaptive plan (`ALTER SESSION SET OPTIMIZER_ADAPTIVE_PLANS = FALSE`, run
as the pool opens it; a session it fails in is dropped from the pool, not given out). Once a graph's tables had grown
and shrunk without statistics, Oracle's adaptive join plan gave no rows for a read that filters a node by a label and a
property, where the same plan, fixed, gave them all ([#146](https://github.com/liberation-data/drivine-python/issues/146)).
A statement of yours that relies on an adaptive plan can ask for one with the hint
`/*+ OPT_PARAM('optimizer_adaptive_plans' 'true') */`. To have the sessions left as Oracle opens them, register a
provider made in code with `sets_no_adaptive_plans=False`: `registry.register(OracleConnectionProvider("default",
"localhost:1521/FREEPDB1", user, password, sets_no_adaptive_plans=False))`, its class from
`drivine.connection.oracle.oracle_connection_provider` (`drivine.sync.connection.oracle.oracle_connection_provider` for
the sync API). It is on by default because, without it, a read can come back with no rows and no
error; if you turn it off, run that statement in each session yourself.

Before that, each session runs the statement the shared module states for it, `ALTER SESSION SET NLS_COMP = BINARY
NLS_SORT = BINARY`, so compiled Cypher compares, orders, groups and finds text by its code points whatever `NLS_COMP` and
`NLS_SORT` the database or a logon trigger gave the session
([#566](https://github.com/liberation-data/drivine-python/issues/566)). Under a linguistic sort such as `BINARY_CI`,
`'B' < 'a'` would be false and `'a' = 'A'` true, with no error. `sets_no_adaptive_plans=False` leaves this one in place.

Each session of the pool keeps the statements it runs prepared, 20 of them (python-oracledb's `stmtcachesize`), so a
save, the same block each time, is neither sent nor parsed again. A Cypher statement compiled to SQL is not kept: Oracle
holds a kept statement's memory for as long as the driver keeps it, from about 4 MB for a compiled statement to over
20 MB for one that reads a long text, and a few dozen of them ran the instance out of memory (ORA-04036,
[#218](https://github.com/liberation-data/drivine-python/issues/218)). So it is prepared again each time it runs: about
0.3 ms more for a short statement (Oracle reuses its plan; it doesn't parse it again from scratch). The object manager's
statements are kept, so where the object manager does what you need, it is the faster way to Oracle.

Beside the tables an Oracle graph is made with functions: `<graph>_nulls_equal`, by which a compiled Cypher statement
compares two lists or maps that may hold a null (see
[Cypher on Postgres, Oracle and SQLite](04-statements.md#cypher-on-postgres-oracle-and-sqlite)), `<graph>_era` and
`<graph>_era_date`, by which it renumbers a year before 1 between Cypher's numbering and Oracle's as it reads and writes
a date or a moment, `<graph>_temporal_arith`, which works out `+`, `-`, `*` and `/` of a temporal value read from
the store, and `<graph>_list_text`, by which `toString()` writes a list whose kind the statement leaves open, such as a
property's, as Neo4j writes it (`[1, a]`), `<graph>_text_float`, which reads a text for `toFloat()` as Neo4j does
(`'1_000'`, `'0x10'`, `'1.5F'`), and `<graph>_fail`, which fails a statement refused only as a row reaches the refusal
(`keys()` of a list, arithmetic of a truth value, a read of a node the statement deleted) with `ORA-20419` and the
refusal's own message, and `<graph>_lower`, `<graph>_lower_short`, `<graph>_upper` and `<graph>_upper_short`, by which
`toLower()` and `toUpper()` lower and upper a text as Neo4j does, and a save and an ensure lower a
[`CaseInsensitive`](06-fragments-and-views.md#lookups-that-ignore-case) field's copy. drivine4j and Drivine for
TypeScript make them byte for byte alike. Making them takes `CREATE PROCEDURE`, which the `RESOURCE` role grants, as
well as the `CREATE TABLE` the tables take. A store an earlier version made gains those it lacks the next time a pool
first connects to the graph. Where the user that makes the graph may not make a function, the graph is made without
them, and Drivine logs a warning once for the graph when a statement would call one, and looks for it again a minute
later. Until then, without `<graph>_nulls_equal`, a statement that
writes, or the step of a `reduce`, compares two lists or maps that hold a null and differ as JSON as false, where Cypher
may give null (`a = b`, of `[null] AS a, [1] AS b`), and a read declares the function itself. `<graph>_text_float` is
looked for with it: without one of them, a read declares those it calls, and a statement that writes, or a `reduce`'s
step, reads `'1_000'` or `'0x10'` in `toFloat()` as null. Without the era
functions, a statement gives the same rows, renumbering a year inline, but Oracle takes longer to plan one of temporal
arithmetic: seconds, and over a minute for a moment two `CALL`s deep. Without `<graph>_temporal_arith` or
`<graph>_list_text`, which are looked for together, a statement works temporal arithmetic out, and writes a list's text,
inline, but arithmetic on a temporal value read from the store, of a kind the statement doesn't know, fails by name
([drivine4j#418](https://github.com/liberation-data/drivine4j/issues/418)). Without `<graph>_fail`, such a refusal fails
the same statements at the same rows by reading its message as a number: `ORA-01722`, which names only the message's
first character ([drivine-cypher-spec#400](https://github.com/liberation-data/drivine-cypher-spec/issues/400)); ensure
the graph once to have the message. Without the functions of casing, which are looked for together, `toLower()` and
`toUpper()`, in compiled Cypher and in the query DSL's `eq_ignore_case` and `contains_ignore_case` alike, write the
casing out where they are read, and a save and an ensure lower a copy so: the same text, but Oracle may run out of
memory parsing a statement that groups and orders by one (`ORA-04036`)
([drivine-cypher-spec#919](https://github.com/liberation-data/drivine-cypher-spec/issues/919)). A statement of the
query DSL that would call one of the others the session may not call (a comparison of a list or a map that holds a null
with another, or an order by arithmetic of a property, which may hold a date) is refused with a `DrivineError` that
names it, where compiled Cypher is compiled again without a comparison's function.

On Postgres, `DATABASE_NAME` is the database, and `DATABASE_DEFAULT_GRAPH_PATH` names the graph, `drivine` by default:
see [Postgres](#postgres). On either, Cypher you write is compiled to SQL: see
[Cypher on a relational database](03-cypher-on-a-relational-database.md#cypher-on-a-relational-database).

**Store layout.** Oracle, Postgres and SQLite hold a graph in store layout 2, as drivine4j and Drivine for TypeScript
do: a temporal value is kept as a tagged map, a map key that begins with `$` gains one more, and bytes are kept as the
list of their signed values. A float is held as a Cypher `CREATE` holds it: on Oracle as a binary double, NaN and the
infinities too, on Postgres a whole one with its fraction (`2.0`), and on SQLite an infinity as `9e999`; Postgres's NaN
and infinities, and SQLite's NaN, which their JSON holds as no number, are refused with a `DrivineError` before anything
is written. A `NodeId` that is a float is found by a load, a delete, `edges.relate` and `edges.load_related` as the store
holds it, as a save finds it. The store's stamp records the layout. On a provider's first connection, before anything is
made, the shared module judges the graph: a new one is made in this layout, and one in an earlier layout, or none, that
holds none of your nodes is made this layout's (what the earlier layout left is dropped; nothing is migrated). A graph
in an earlier layout that holds nodes, or one a later Drivine wrote, is refused on that connection and every one after
it with a `StoreLayoutError`, from `drivine` and `drivine.sync`, whose message says what to do (reload it with this
version, or upgrade) and whose `graph` names the graph.

**Migrating a graph from layout 1 to layout 2.** `StoreLayoutMigration`, in `drivine.migration`
(and `drivine.sync.migration`), moves a graph on Oracle, Postgres or SQLite from layout 1, which
0.8.0 and earlier wrote, to layout 2 in place, by the shared compiler's migrator, which drivine4j and Drivine for
TypeScript run alike: [Migrating a graph from store layout 1 to layout 2](15-migrating-a-store-layout.md) gives the
steps. Run it while nothing else uses the graph, with a backup taken first; it runs on connections of its own from the provider's
pool, never one of an application's transaction. Layout 1 can't tell which texts are dates or moments, which whole
numbers are floats and which texts are bytes, so it is told by declarations, a label's property and its kind each:
`declarations_of(Person)` derives them from a node fragment's fields of type `date`, `datetime` (naive or aware) or
`AwareDatetime`, `timedelta` or `float`, or a list, a tuple or a set of one (under each of its labels, inherited ones
too), by the name each is stored under (pass `registry=` the `ModelRegistry` the application's managers are given,
where it names properties otherwise than in camel case), and `declarations_of(Knows, "KNOWS")` from a relationship
fragment's; `with_declared(derived, by_hand)` replaces or adds declarations by hand. A field 0.8.0 saved in another
form than its kind's is not declared, as the migration would read it as no value of its kind and refuse the graph, and
is kept as it is: a `NaiveDatetime`, saved as a UTC moment with a `Z`, no local datetime; a `time`, saved with its
offset where it had one, which its type can't tell; `bytes`, saved as their UTF-8 text; and a `JsonPacked` field, saved
as a JSON text.
`migrate(declarations, dry_run=True)` writes nothing, and reports what would change, the values that are
no value of their declared kind, the properties whose values all read as one kind (candidates to declare), and the
uniqueness constraints' keys that may collide. A migration gives back its report, whose `status` says how it ended:
`migrated`, `current` or `empty` (nothing to do), `dryRun` (a dry run's), `inProgress` (a dry run of a graph part way
through a migration, which only resuming it goes on with), `invalid` (a value not of its kind: declare it otherwise, or
pass `keep_invalid=True`), `collisions` (keys a uniqueness constraint holds once that layout 2 reads as one: correct them
with plain SQL and run it again), `refused` (a graph of another layout, or one changed since its migration began, or
resumed, before every row is written, with other declarations or `keep_invalid`), or `failed` (the store's error). One
stopped at any moment, or by `collisions`, is resumed by running it again with the same declarations. It makes no index
or constraint, which the application's schema plan makes at its next start, and leaves the count store unseeded.

```python
from drivine.migration import StoreLayoutMigration, declarations_of

declarations = [*declarations_of(Person), *declarations_of(Knows, "KNOWS")]
migration = StoreLayoutMigration(registry.connection_provider("graph"))
report = await migration.migrate(declarations, dry_run=True)
if report["status"] == "dryRun":
    report = await migration.migrate(declarations)
```

Or in code:

```python
registry.builder().database_type(DatabaseType.MEMGRAPH).host("localhost").register("graph")
```

### Postgres

Postgres 14 or later (tested on 16), as drivine4j states, keeps a graph in two tables, as Oracle does, read with joins
and written through a function the store keeps. No extension is needed but pgvector, for vector search, which Drivine
makes where the server has it. Models, the query DSL and the object manager are the same as on the graph engines; the
persistence manager runs plain SQL, with cursors and transactions, and Cypher compiled to SQL: see
[Cypher on a relational database](03-cypher-on-a-relational-database.md#cypher-on-a-relational-database).

```
DATABASE_TYPE=POSTGRES
DATABASE_HOST=localhost
DATABASE_PORT=5432
DATABASE_NAME=app
DATABASE_USER=app
DATABASE_PASSWORD=…
DATABASE_DEFAULT_GRAPH_PATH=drivine   # names the graph's tables; this is the default
```

The graph's name names tables, so it is letters, digits and underscores, begins with a letter, and is at most 47
characters; Postgres folds it to lower case. The tables are made on the first connection when they aren't there, as on
Oracle, whatever is sent first: Cypher or SQL through the persistence manager, a statement of the object manager, or a
schema change. A user who may read the tables but not make them works once they are made. A store an earlier version
made is brought up to date as a pool first connects, by a user who may make tables and functions: until then a user who
may only read it gets a `DrivineError` from `toFloat()` of a text naming the function it calls, `<graph>_to_float`,
which came with store layout `drivine:18` (see [drivine.org/store-layout/18](https://drivine.org/store-layout/18/)). A
statement of the object manager's says so too: an order of the query DSL by `div()` calls `<graph>_to_float`. So does a
statement that calls one of the functions that came with `drivine:23`: `<graph>_key_text`, which `toString()` of a map
calls, or `<graph>_lower`, by which a save and an ensure lower a
[`CaseInsensitive`](06-fragments-and-views.md#lookups-that-ignore-case) field's copy.
`toString()` of a list calls `<graph>_list_text`, which came with `drivine:17`, only where a pool's first connection
finds it there and Postgres's JIT won't fire on it (`jit` off, no JIT in the server, or `jit_above_cost` negative or at
least 10,000,000), since Postgres plans that function on every call; otherwise it writes the list's text where it is
read, which needs no function and gives the same text. A statement refused only as a row
reaches the refusal (`keys()` of a list, arithmetic of a truth value, a read of a node the statement deleted) fails with
the refusal's own message once the store has `<graph>_fail`, which ensuring the graph makes where the user may make a
function; a store without it, made before it and not ensured since, or a user without `EXECUTE` on it, fails the same
statements at the same rows with `invalid input syntax for type integer: "<message> …"`, the message cast to a number
([drivine-cypher-spec#400](https://github.com/liberation-data/drivine-cypher-spec/issues/400)). Postgres is a graph store
like the others, so a schema catalog that names no database applies to it too, and makes its indexes at startup.

Postgres JIT-compiles no statement of Drivine's (`jit_above_cost` at -1;
[drivine-cypher-spec#697](https://github.com/liberation-data/drivine-cypher-spec/issues/697),
[#841](https://github.com/liberation-data/drivine-cypher-spec/issues/841)). At Postgres's default, 100,000, it compiled
the compiled statements over tens of thousands of rows for no gain, about 17 ms a call, and no threshold is safe, as a
compiled statement's planned cost says little of its work. A pool of Drivine's opens each connection with
`-c jit_above_cost=-1` as a startup option, before the `options` you give a `PostgresConnectionProvider` (`PGOPTIONS`
where you give none, as libpq reads it), so a setting of your own wins: `options="-c jit_above_cost=500"`. PgBouncer
refuses a connection whose startup carries options (`unsupported startup parameter`): on the first refusal Drivine says
so, once, and from then on connects with your own options alone, and runs no `SET` in their place, which behind a
pooler in transaction mode would reach other clients' statements. There, set the threshold on the database:
`ALTER ROLE <user> SET jit_above_cost = -1`. `options` in PgBouncer's `ignore_startup_parameters` stops the refusal, but
PgBouncer then drops the options, JIT's and your own alike.

**How a graph is stored.** drivine4j's store, byte for byte, so the JVM, Node and Python read and write one graph:
`<graph>_node (nid, labels, props, stamp, words)` and `<graph>_edge (eid, src, dst, type, props)`, with `labels` and
`props` as `jsonb` and a GIN index over the labels, so a node carries any number of them; `<graph>_schema`, the indexes
and constraints Drivine made; and `<graph>_write`, the function a save's steps are carried out by, as one statement that
is applied whole or not at all.

- A statement you write yourself is SQL, unless written as Cypher (see
  [Cypher on Postgres, Oracle and SQLite](04-statements.md#cypher-on-postgres-oracle-and-sqlite)). Parameters are named `$name`, as in Cypher, and a
  statement is bound only the ones it names outside quoted text and comments: the `$t` of `'$t'` or `$q$ $t $q$` is
  none. A row comes back as a dict of its columns, a `jsonb` column as Python values.
- A raw `where`, for a load or a delete, is SQL over the root's row `n`: its `props`, `labels` and `stamp`, say
  `(n.props ->> 'name') = $name`, read over the row a statement calls it by, `n_` (the row the shared module's
  fragments read). A property of the root may be written as Cypher writes it, `n.name = $name` (or ``n.`a name` ``),
  and is read as that property, as text, and one whose stored name begins with `$`, ``n.`$score` ``, by the name the
  store holds it by; a property compared with `true` or `false`, or with a parameter bound to `True` or `False`, is
  compared with the text a JSON boolean is read as. To compare one with a number, read it as a number in SQL:
  ``CAST(n.`$score` AS NUMERIC) > $least``. A date in a raw `where` is compared with the property's JSON text, the tag
  a save holds it as, so `(n.props ->> 'at') = $when` finds nothing: compare dates in the query DSL.
- A number is compared as a number only where one is stored: `'7'` is not `7`, as on the graph engines.
- **Behaviour change:** text is compared and ordered by its code points, as Neo4j orders it, in the query DSL's
  conditions (`gt`, `lt` and the rest on text), orders, seeks and grouped reads, as in compiled Cypher
  ([Cypher on Postgres, Oracle and SQLite](04-statements.md#cypher-on-postgres-oracle-and-sqlite)): their SQL is the
  shared module's ([drivine-cypher-spec#235](https://github.com/liberation-data/drivine-cypher-spec/issues/235)), in
  the `C` collation (`COLLATE "C"`), where the DSL used the database's collation before. So `a, B, b` sorts as
  `B, a, b`, as on SQLite and Neo4j, where it sorted `a, b, B`.
- A save checks the stamp, as on the graph engines. A save turned away by a serialization failure (`40001`) or a
  deadlock (`40P01`) is run again.
- Index the id of each class you save: a range index or a uniqueness constraint is a partial index over the label's
  nodes, which finds a node by its id.
- `matches` takes a Postgres regular expression, matched against the whole value.
- A vector index is a pgvector HNSW index over the embeddings of the label's nodes of its size; `load_nearest` is
  approximate through it, and exact with no index made. A full-text index is a trigram index over the text a search
  reads, which narrows the search; `load_matching` scores the same with it and without it, and reads words, a
  `"phrase"`, `+must`, `-not` and a `prefix*`. A word is a run of letters as Unicode's Alphabetic holds them (with the
  vowel signs of Indic scripts), decimal digits and underscores, as the text's `[[:alnum:]_]` reads it: `m²x` is the
  phrase `m x`. In a phrase a `*` is text, as on Neo4j: `"of sou*"` is the phrase `of sou`. It scores by BM25, as
  Lucene and so Neo4j's full-text index do (`k1` 1.2, `b` 0.75): a term weighs as it is rare among the label's nodes,
  and a text's counts against its length, in characters, beside the label's average. A term written again at once,
  `kiwi kiwi kiwi`, is counted each time. A `prefix*` adds the same to every node that holds it, however often and
  however rare, as Lucene's prefix query does: in `kiw* melon`, a node with `kiwi` and no `melon` scores about 0.54 of
  one with both, as on Neo4j. Oracle without Oracle Text scores the same way. A dotted name, as `org.example.models`,
  is words here, split at each dot, as it is on Oracle and SQLite: `example models` finds it, and the name itself is
  the phrase of its words. Neo4j's default analyzer keeps such a name one token, which the whole name finds and
  `example models` doesn't. drivine4j's `FullTextIndexSpec` picks another analyzer there; drivine-python doesn't take
  one yet.
- An index or a uniqueness constraint, a vector index's HNSW index among them, is built with no parallel workers
  (`max_parallel_maintenance_workers` 0), and the session's own setting is put back after, whether the build passed or
  failed. A session that builds an index in parallel keeps a shared memory segment in `/dev/shm` for as long as it
  lives, and the pool keeps it alive: in a container's 64 MB, Docker's default, enough of them leave too little for a
  later HNSW build, which asks for nearly all of `maintenance_work_mem` at once and fails with `could not resize shared
  memory segment ... No space left on device`. A large build takes longer for it. drivine4j closes the session after
  the build instead, and keeps its parallel workers; psycopg_pool would log a warning for each connection given back
  closed.

### SQLite

SQLite keeps a graph in a file, with no server: drivine4j's store, in the same tables as Postgres, so a file one library
wrote, drivine4j, Drivine for TypeScript or this one, the others read and write as it is. `pip install "drivine[sqlite]"`
installs what it takes: [apsw](https://github.com/rogerbinns/apsw), whose wheels bundle a SQLite of their own (3.53.2 or
later). So the store runs on the same SQLite whatever SQLite Python was built
with, as drivine4j's and Drivine for TypeScript's run on the one their drivers bundle. Models, the query DSL and the
object manager are the same as on the other stores; the persistence manager runs plain SQL, with cursors and
transactions, and Cypher you write is compiled to SQLite's SQL, as on Postgres and Oracle: see
[Cypher on Postgres, Oracle and SQLite](04-statements.md#cypher-on-postgres-oracle-and-sqlite). SQLite 3.53.2 writes a
float as text to 17 significant digits (3.53.0 and 3.53.1 still write 15), so a float compiled Cypher gives is the one a graph engine gives, and it runs
a `CALL { … }` that groups by a variable it imports. A SQLite older than 3.53.2, as an apsw built against an older
SQLite of the system runs, is refused as a connection opens.

**Breaking change.** SQLite now goes through apsw and the SQLite it bundles: `pip install "drivine[sqlite]"` brings
it, and `pip install drivine` alone no longer opens a SQLite store. Python's own `sqlite3` module and `pysqlite3` are no
longer used, and Drivine no longer warns that floats may lose their last digits, as no SQLite it runs on does. A
failure inside a function Drivine registers, such as a regular expression that doesn't compile, is raised as itself,
and SQLite's own failures are apsw's (`apsw.Error`, `apsw.ConstraintError`, `apsw.BusyError` …), not `sqlite3.Error`.
A named parameter given no value, or a text of more than one statement, is refused with `DrivineError`, not
`sqlite3.ProgrammingError`. The SQLite file is the same: one written before reads and writes as it did (#376).

```
DATABASE_TYPE=SQLITE
DATABASE_NAME=/var/lib/app/graph.db   # the file's path: there is no host, port, user or password
DATABASE_DEFAULT_GRAPH_PATH=drivine   # names the graph's tables; this is the default
```

Or in code, `registry.builder().database_type(DatabaseType.SQLITE).database_name("graph.db").register("graph")`. The
file is made if it isn't there, and the graph's tables on the first connection, as on Postgres. `:memory:` is refused:
each pooled connection would open a database of its own. Each connection's calls run on a thread of the connection's
own, in both APIs, started with a 64 MB stack, so a regular expression is answered as deep whichever thread asks; in the
async API one waiting for the file's lock holds up neither the event loop nor another connection.

**How a graph is stored.** `<graph>_node (nid INTEGER PRIMARY KEY AUTOINCREMENT, labels TEXT, props TEXT, stamp
TEXT, words TEXT)`, `<graph>_edge (eid INTEGER PRIMARY KEY AUTOINCREMENT, src, dst REFERENCES <graph>_node ON DELETE
CASCADE, type, props TEXT)` and `<graph>_schema`, the indexes and constraints Drivine made, with the shared module's
tables of counts and its lock (`<graph>_count2`, `<graph>_count2_delta`, `<graph>_lock2`). Labels and properties are
JSON text, not SQLite's binary `jsonb`, and labels are written sorted, with nothing escaped that JSON does not require:
a label is found by its text. The stamp is a column. In the query DSL a moment compares and orders as Cypher's does:
by its instant, and equal only to one at the same offset.

The id of a node or relationship that is deleted is never given to another, within a statement, a transaction or after
it, as on Oracle and Postgres: an element id an application holds names the element it was read from or nothing.
SQLite keeps the greatest id each table has given in its own table, `sqlite_sequence`; deleting every row, as a test's
cleanup does, leaves it, so ids go on from there. A file whose graph tables an earlier Drivine made, with `INTEGER
PRIMARY KEY` alone, which gives a new row the id of the last one deleted, is refused on the provider's first
connection and on every one after it, with a `ReusedIdsError`, from `drivine` and `drivine.sync`, that names the
graph and the file. Its `graph` is the graph's name, as the provider was given it, and its `path` the file, `None` for a
database in memory or in a temporary file. There is no migration: make a new file and save the graph into it again.

- A save is the plan of steps Postgres's write function carries out, carried out by a function Drivine registers on
  each connection, `drivine_write`, under a savepoint: applied whole or not at all, in a transaction or not. The other
  functions a statement calls are registered too: `drivine_delete` and `drivine_regexp_count`, and the shared
  module's, loaded from its SQLite extension in the `drivine-cypher-compiler` wheel, `REGEXP`, `drivine_similarity`
  (scoring a vector search as the graph engines do), `drivine_vector_pack` (packing an embedding as a vector index
  holds it), and `drivine_lower` and `drivine_upper` among them (the lower and upper case of Java's `toLowerCase(Locale.ROOT)` and
  `toUpperCase(Locale.ROOT)`, as Neo4j's `toLower()` and `toUpper()` give them, by the Unicode tables of Neo4j's JVM,
  where SQLite's lower and upper ASCII). A statement of yours may call them; a connection you open yourself has none of
  them.
- A statement Drivine writes that gives back documents opens with `/* drivine:json */`, and its text values are read
  as JSON. One you write is read as it is: a row is a dict of its columns, and `labels` and `props` are text.
- A raw `where` is SQL over the root's row `n`, as on Postgres, read over the row a statement calls it by, `n_` (the
  row the shared module's fragments read); a property written as Cypher writes it, `n.name`, is read as that property,
  as text, and one whose stored name begins with `$`, ``n.`$score` ``, by the name the store holds it by; one compared
  with `true` or `false`, or with a parameter bound to `True` or `False`, is compared with the text a JSON boolean is
  read as, while SQL of your own over `n.props` reads one as SQLite does, `1` or `0`, as the parameter is bound. To
  compare one with a number, read it as a number in SQL: ``CAST(n.`$score` AS NUMERIC) > $least``. A date in a
  raw `where` is compared with the property's JSON, the tag a save holds it as, so `n.at = $when` finds nothing: compare
  dates in the query DSL.
- A range index or a uniqueness constraint is a partial index over the property as a statement reads it, for the
  label's nodes. A vector index is a side table of each node's embedding packed as 32-bit floats, with a queue of the
  nodes written since it was caught up, kept by the node table's triggers. `load_nearest`, which the shared module
  plans, measures each node of the label that holds an embedding of the vector's size: the nodes the table holds by
  their packed embeddings, and each node queued since by its JSON, so it is right whatever the queue holds. It catches
  the table up first, in one snapshot with the search as a full-text search does (below), and where it can't, it runs
  as it is, only slower. A vector of another size than the index's measures every node's JSON, as does an index made
  by an earlier version, a record alone, which the next `ensure` builds in place, keeping its name, queueing every
  node of the label. A compiled `db.index.vector.queryNodes` reads the side table too, and each queued node's JSON
  beside it. A full-text index is an FTS5 table of the label's nodes' words, which the node table's triggers queue each
  node written for, so a tool other than Drivine may write the file too; `load_matching` catches the table up before
  it reads it, and scores by BM25, as Postgres does. The check of whether the table is behind, its catch-up and the
  search read one snapshot of the file, in a transaction of the search's own or a savepoint in yours, so a write
  another connection makes meanwhile is found by the next search, never half read by this one. Where the catch-up
  can't write, on a connection that may only read, a file another connection keeps locked, or one written since the
  search's snapshot began, the search reads every node of the label instead, in the same snapshot, slower and never
  stale, without waiting for the lock; your transaction goes on. Where SQLite itself ends the transaction as the
  catch-up is turned away, a search outside a transaction of yours reads every node in a new one, and one within yours,
  which is then gone, raises the failure. After a bulk load, ensure the index or run one search
  before serving: the first search catches the table up with every node written since, at about 37 µs a node. A
  full-text index made by an earlier version is a record alone, and its search reads every node
  of the label until it is made again: ensuring it keeps it, saying so once in a warning, and the index manager's
  `recreate` or SchemaManager's `recreate_all` makes its FTS5 table.
- `matches` takes a regular expression in Java's dialect, as on drivine4j, matched against the whole value: a
  `REGEXP`, the shared module's, reads it as Java does, and refuses what it can't read so, such as a look-behind.
- **The write floor.** A moment in a time zone by name (`2020-06-01T12:00+02:00[Europe/Stockholm]`, as Cypher's
  `datetime()` makes it or a row gives it back) is kept with its zone. An earlier Drivine would write one back at its
  offset alone, its zone lost, so each statement or save that may write one raises the store's
  write floor just before, in the same transaction ([drivine-cypher-spec#255](https://github.com/liberation-data/drivine-cypher-spec/issues/255)):
  a table, `<graph>_floor`, and a trigger on each update of the node and relationship tables that calls a function of
  the write level, `drivine_writes_1`, which this Drivine registers on each connection. From then on, a Drivine earlier
  than this one, and a connection you open yourself, is refused each update of the graph's nodes and relationships
  (`no such function: drivine_writes_1`); reads, inserts and deletes go on. A store a later Drivine raised the floor of
  refuses this one's updates so, with a `DrivineError` that says to upgrade Drivine. A Python `datetime` with a
  `ZoneInfo` is still written at its offset alone, and raises no floor. A store layout migration that rewrites a row
  holding such a moment raises the floor too. Postgres and Oracle refuse a moment in a time zone by name.

**What a transaction gives.** Each connection writes ahead to a log, enforces foreign keys and waits for a locked file
for up to its busy timeout, 30 seconds by default.

- There is one writer at a time. A transaction takes the file's write lock as it begins (`BEGIN IMMEDIATE`), so even a
  transaction that only reads waits for the lock, for up to the busy timeout. One that holds it longer than 5 seconds
  is logged as a warning when it ends, committed, rolled back or released.
- Reads outside a transaction don't wait for a writer: each reads the file as it last was.
- Saves, patches and deletes outside a transaction are run again when SQLite turns them away as contended
  (`SQLITE_BUSY`).
- A transaction SQLite rolls back itself, as it does on a full disk, an I/O error, running out of memory, an
  interrupted statement or a trigger's `RAISE(ROLLBACK, …)`, is over: each statement after it, a search, a cursor's
  next read and the commit are refused with a `DrivineError` naming the failure, until it is rolled back. A unit of
  work that catches the failure and goes on fails, and keeps none of its writes.
- A commit that fails with SQLite still in the transaction, as one a deferred foreign key left unsatisfied refuses,
  leaves it open to be rolled back, as a unit of work does. A connection is never given back to the pool inside a
  transaction: release rolls back one still open, and closes a connection whose rollback fails.
- Each statement Drivine writes applies whole or not at all.
- A connection you open yourself, with `sqlite3.connect`, has none of this: no foreign keys, no write lock taken as a
  transaction begins, no warning, Python's wait of 5 seconds for a locked file rather than 30, and none of Drivine's
  functions, so on a store whose write floor is raised (above) it may not update the graph's nodes or relationships.
  It does write ahead to the log, as the file keeps that mode once Drivine has set it.

Drivine reads `os.environ`, and doesn't load `.env` files itself: use python-dotenv, pydantic-settings, or your
platform's way.
