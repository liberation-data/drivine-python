## Testing

`pip install "drivine[testing]"` adds a pytest plugin. With

```toml
[tool.pytest.ini_options]
drivine_test_containers = true
```

it starts a container for each datasource the environment configures, Neo4j, Memgraph, FalkorDB, Postgres (pgvector's
image, with user `drivine`, password `drivine-test` and database `drivine`) or Oracle, before the tests run, and points
the datasource at it. Datasources of one type share a container. `USE_LOCAL_NEO4J=true` (or `_MEMGRAPH`, `_FALKORDB`,
`_POSTGRES`, `_ORACLE`) leaves that type's datasources as they are, to test against your own instance, and
`NEO4J_TEST_IMAGE` (or `MEMGRAPH_TEST_IMAGE`, `FALKORDB_TEST_IMAGE`, ...) picks another image. The plugin's own images
are `memgraph/memgraph:latest` and `falkordb/falkordb:latest`, as drivine4j's are, so a new engine release reaches your
tests as soon as it is out; pin one with its `<TYPE>_TEST_IMAGE` to hold it back. Neo4j's is `neo4j:2026.10.2` for now,
the last release the Cypher spec passes on, until the spec moves to 2026.11.0
([#633](https://github.com/liberation-data/drivine-python/issues/633)); `NEO4J_TEST_IMAGE=neo4j:latest`
runs the newest. Oracle's,
`gvenzl/oracle-free:23-faststart`, is held at a digest: the image republished on 2026-11-17 writes OSON version 2, which
python-oracledb 26.0.1 can't read (DPY-3021). `ORACLE_TEST_IMAGE=gvenzl/oracle-free:23-faststart` runs the current one.

Drivine's own tests run on Oracle only with `ORACLE_TESTS=true`: its image is large, and the database wants two
gigabytes. A run without it ends with the line `Oracle tests skipped: set ORACLE_TESTS=true to run them`. CI runs the
Oracle tests in jobs of their own, with `pytest -k oracle`. CI splits each run over parallel jobs, `pytest --shard i/n`
(tests/shards.py), a pull request's run takes the database suite on Python 3.11 and 3.14 alone (3.12 and 3.13 run `tests/unit`), and it
leaves out the tests marked `nightly`: the timings, Oracle's plans, and the
texts past 32 KB. Those, and the database suite on every Python, run each night (`.github/workflows/nightly.yml`, which opens an issue labelled `nightly` when
they fail), on each push to main, in a release's gate, and on a pull request labelled `full-ci`. A local `pytest` runs
them all. The tests run on the plugin's own images, the latest Memgraph
and FalkorDB, so that an engine release that changes what Drivine reads or writes shows up at once, and Neo4j 2026.10.2. CI holds
FalkorDB at a release that passes, with `FALKORDB_TEST_IMAGE` in `.github/workflows/ci.yml`: Docker Hub's
`falkordb/falkordb:latest` is sometimes a 4.x patch release
([FalkorDB/FalkorDB#3551](https://github.com/FalkorDB/FalkorDB/issues/3551)). The nightly run leaves the pin out, so
it shows when the pin can move or go, and runs `ghcr.io/falkordb/falkordb:latest` in place of Docker Hub's `latest`:
Docker Hub's is whichever release FalkorDB pushed last, and that can be an older line's backport, as `v4.22.3` took it
after `6.0.3`, while ghcr.io's is FalkorDB's newest release. Once Docker Hub's `latest` follows FalkorDB's newest line
again, the nightly can go back to it.
