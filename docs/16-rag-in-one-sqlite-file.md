## RAG in one SQLite file

A retrieval-augmented generation (RAG) app reads the passages it gives a language model from a store. Drivine can keep
that store in one SQLite file, with no server, and answer three kinds of read from it: the graph (a passage and the
document it belongs to), BM25 full-text search (`load_matching`) and cosine nearest-neighbour search (`load_nearest`).
This page builds the retrieval step of such an app: it declares the model, ensures the schema, saves documents and
their chunks with embeddings, and answers a question by merging both searches' candidates and loading each hit's
document. Its blocks, run in order, are one program, and the repository's tests run it as it is written here.

Drivine doesn't make embeddings: they come from your own model. The example uses vectors of four numbers, made by hand,
so that the results can be checked by eye.

### Install

```
pip install "drivine[sqlite]"
```

The `sqlite` extra installs [apsw](https://github.com/rogerbinns/apsw), with the SQLite it bundles, and
`drivine-cypher-compiler`, the shared compiler, which also writes the full-text search. Nothing else is needed for
either search on SQLite. The compiler has no wheel for an Intel Mac or musl Linux (Alpine): see
[Cypher on a relational database](03-cypher-on-a-relational-database.md).

### Declare the model

A `Chunk` is a passage of a document: its text, with a `FullTextIndex` for `load_matching`, and its embedding, with a
cosine `VectorIndex` for `load_nearest`. The index's `dimensions` is your embedding model's size (384, 768, 1536 …); it
is 4 here. A `Document` holds what a chunk is from, and `ChunkInDocument`, a view, loads a chunk with its document over
a `PART_OF` relationship:

```python
from typing import Annotated

from drivine import FullTextIndex, GraphView, NodeFragment, NodeId, Relationship, Root, VectorIndex


class Document(NodeFragment, labels=["Document"]):
    id: Annotated[str, NodeId()]
    title: str


class Chunk(NodeFragment, labels=["Chunk"]):
    id: Annotated[str, NodeId()]
    text: Annotated[str, FullTextIndex()]
    embedding: Annotated[list[float], VectorIndex(similarity="COSINE", dimensions=4)]


class ChunkInDocument(GraphView):
    chunk: Annotated[Chunk, Root()]
    document: Annotated[Document, Relationship("PART_OF")]
```

A single relationship typed without `None` is required, so a chunk loads through the view only with its document. See
[Fragments and views](06-fragments-and-views.md#fragments-and-views).

### Register the file and ensure the schema

An assembly names the file and the schema to hold on it. Entering it ensures the schema: the indexes over each
fragment's id, and the full-text and vector indexes the fields declare. It makes what is missing and leaves what is
there, so it runs on every start. See [Schema](07-schema.md#schema).

```python
from drivine import DatabaseRegistry, DatabaseType, DrivineAssembly, SchemaCatalog, SchemaOptions


class RagDrivine(DrivineAssembly):
    def register_databases(self, registry: DatabaseRegistry) -> None:
        registry.builder().database_type(DatabaseType.SQLITE).database_name("rag.db").register()

    def schema_options(self) -> SchemaOptions:
        return SchemaOptions([SchemaCatalog.from_fragments(Chunk, Document)])
```

The file, `rag.db` here, is made if it isn't there. The graph's tables, the schema Drivine records and any table an
index is kept in are all in it: a full-text or vector index is kept as the
[SQLite section of Connecting](02-connecting.md#sqlite) describes.

### Save documents and chunks

Saving a view saves its chunk, its document and the relationship between them. `save_all` saves them together, in one
transaction:

```python
growing = Document(id="d1", title="Growing tomatoes")
diseases = Document(id="d2", title="Tomato diseases")
cooking = Document(id="d3", title="Cooking with tomatoes")


def chunk(id: str, text: str, embedding: list[float], document: Document) -> ChunkInDocument:
    return ChunkInDocument(chunk=Chunk(id=id, text=text, embedding=embedding), document=document)


LIBRARY = [
    chunk("c1", "Pinch lower leaves off tomato plants.", [0.8, 0.3, 0.0, 0.0], growing),
    chunk("c2", "Brown rings on older foliage mean early blight, a fungus.", [0.1, 1.0, 0.0, 0.0], diseases),
    chunk("c3", "Roast tomato halves with garlic and olive oil.", [0.0, 0.0, 1.0, 0.1], cooking),
    chunk("c4", "Wash the pan while it is still warm.", [0.0, 0.1, 0.3, 0.9], cooking),
    chunk("c5", "Tomato leaves curl when the plant is short of water.", [0.5, 0.8, 0.0, 0.0], growing),
    chunk("c6", "Spray copper fungicide every ten days in damp weeks.", [0.1, 0.6, 0.0, 0.6], diseases),
]
```

A save merges on the id, so saving a chunk again updates it.

### Retrieve

A question is searched both ways. `load_matching` finds the chunks that hold its words, and `load_nearest` the chunks
whose embeddings are nearest the question's. Each gives its candidates, best first, each a `Scored` with the chunk as
its `value`. The two lists are merged by reciprocal rank fusion, and the chunks that come first are loaded through the
view, with their documents:

```python
import re

from drivine import Scored, StatelessGraphObjectManager, refs

LUCENE_OPERATORS = re.compile(r'[+\-&|!(){}\[\]^"~*?:\\/]')


def full_text_query(typed: str) -> str:
    """The words a user typed, as a full-text query that holds no operator."""
    return LUCENE_OPERATORS.sub(" ", typed).lower()


def fused(*rankings: list[Scored[Chunk]], k: int = 60) -> list[str]:
    """Reciprocal rank fusion: each chunk scores 1 / (k + its rank) in each list it is in."""
    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, hit in enumerate(ranking, start=1):
            scores[hit.value.id] = scores.get(hit.value.id, 0.0) + 1 / (k + rank)
    return sorted(scores, key=scores.__getitem__, reverse=True)


async def retrieve(
    gom: StatelessGraphObjectManager, question: str, embedding: list[float], *, top_k: int = 3, candidates: int = 4
) -> list[ChunkInDocument]:
    query = full_text_query(question)
    matching = await gom.load_matching(Chunk, query, top_k=candidates) if re.search(r"\w", query) else []
    nearest = await gom.load_nearest(Chunk, embedding, top_k=candidates)
    ids = fused(matching, nearest)[:top_k]
    views = await gom.load_all(ChunkInDocument, where=refs(ChunkInDocument).chunk.id.in_(ids))
    by_id = {it.chunk.id: it for it in views}
    return [by_id[it] for it in ids if it in by_id]
```

Then run it, with the question's embedding from the same model as the chunks':

```python
import asyncio


async def main() -> None:
    async with RagDrivine() as drivine:
        gom = drivine.graph_object_manager()
        await gom.save_all(LIBRARY)
        for hit in await retrieve(gom, "Why are my tomato leaves turning yellow?", [0.2, 1.0, 0.0, 0.0]):
            print(f"{hit.document.title}: {hit.chunk.text}")


asyncio.run(main())
```

It prints:

```
Growing tomatoes: Tomato leaves curl when the plant is short of water.
Growing tomatoes: Pinch lower leaves off tomato plants.
Tomato diseases: Brown rings on older foliage mean early blight, a fungus.
```

The searches disagree. `load_matching` ranks `c1` first, the shortest chunk with both `tomato` and `leaves`, then `c5`
and `c3`. `load_nearest` ranks `c2` first, which shares no word with the question, then `c5`, `c6` and `c1`. Fusion puts
`c5` first, second in both lists, ahead of each list's first.

- **Candidates.** Each search gives `candidates` chunks, and fusion keeps `top_k`. Four suits this six-chunk
  example; in a real corpus take more, a few times `top_k`, so that a chunk one search ranks low can still be found by
  the other.
- **Fusion is user code**, not part of Drivine: change `k`, weigh one list more, or keep only the chunks both lists
  hold. `k` = 60 is the value the method was published with; a larger `k` flattens the difference between ranks.
- **One view load.** `load_all` with `in_` loads every top hit's view in one statement, and the list is put back in
  fused order. A chunk deleted between the search and the load is left out.
- **A filter** narrows either search: `where=refs(Chunk).id.neq("c4")`, say, or a property of your own such as a user's
  id. It applies after the search, so a search can give fewer than `candidates`. See [Search](07-schema.md#search).
- **The sync API** is the same without `async` and `await`: import from `drivine.sync`. See [Sync](08-sync.md#sync).

### What the scores are

- **A matching score** is BM25, scaled so that the best hit of the query is 1. It says how a hit compares with the
  query's best, not how well it matches: the best hit of a poor query scores 1 too.
- **A nearest score** is a similarity, (1 + cos) / 2 for a cosine index: 1 for the same direction, 0.5 at right angles,
  0 for the opposite. How far apart related and unrelated texts fall depends on the embedding model.

The two are on different scales, so a sum of them would weigh one search more than the other by accident, and
differently for each query. Fusion by rank needs no scale: a chunk counts by where each search puts it. A score is
still of use within its own search, as a `threshold` that drops the far or weak hits before fusion.

### Text a user typed

`load_matching` takes the full-text query language as it is, Lucene's, as Neo4j reads it: words, and operators such as
`"phrase"`, `+must`, `-not`, `prefix*`, `AND`, `OR` and `NOT`. Text a user typed is read as a query, so
`tomato -leaves` leaves out every chunk with `leaves`, and a question with no word to look for, such as `?` or
`NOT tomato`, is refused with a `DrivineError`: "A full-text query needs a word to look for". Escape it first.
Drivine has no helper for this yet: `full_text_query` above replaces each character Lucene's syntax reads with a space
and lowers the case, so that `AND`, `OR` and `NOT` are words, and `retrieve` leaves the full-text search out when no
letter or digit is left, as in `?` or `…`, which would be refused too. A search ignores case, so lowering it finds the
same chunks.

### At scale

On SQLite, `load_nearest` measures the embedding of every chunk of the label, so it is exact, and its cost grows with
the number of chunks: there is no approximate index. The vector index keeps each embedding packed in a side table, so
a search reads 4 bytes a number rather than parsing JSON; the first search after a bulk load packs the chunks written
since, so search once before serving. That suits a personal or app-sized corpus. On
[Postgres](02-connecting.md#postgres) the vector index is a pgvector HNSW index, and on
[Oracle](02-connecting.md#connecting) a table of embeddings beside the nodes: `load_nearest` is approximate through
either. The same code runs there, with `register_databases` naming that store: the schema the assembly ensures is what
builds those indexes. A full-text index is kept on each store as its section of
[Connecting](02-connecting.md#connecting) describes.
