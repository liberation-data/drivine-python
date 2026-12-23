"""
Retrieval for a RAG app in one SQLite file, as docs/16-rag-in-one-sqlite-file.md builds it: chunks with their documents,
a chunk's text searched by BM25 (`load_matching`) and its embedding by cosine (`load_nearest`), the two rankings fused
by rank in user code, and each hit's document loaded through a view. All of it, the graph and the schema, is in the
one file, and the file reopened gives the same hits. tests/docs/test_readme.py runs the page's own program.
"""

import math
import re
from pathlib import Path
from typing import Annotated

import pytest

from drivine import (
    DatabaseRegistry,
    DatabaseType,
    DrivineAssembly,
    DrivineError,
    FullTextIndex,
    GraphView,
    NodeFragment,
    NodeId,
    PersistenceManagerFactory,
    Relationship,
    Root,
    SchemaCatalog,
    SchemaOptions,
    Scored,
    StatelessGraphObjectManager,
    VectorIndex,
    refs,
)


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


GROWING = Document(id="d1", title="Growing tomatoes")
DISEASES = Document(id="d2", title="Tomato diseases")
COOKING = Document(id="d3", title="Cooking with tomatoes")


def chunk(id: str, text: str, embedding: list[float], document: Document) -> ChunkInDocument:
    return ChunkInDocument(chunk=Chunk(id=id, text=text, embedding=embedding), document=document)


# The page's library: four axes, by hand, for watering, disease, cooking and cleaning.
LIBRARY = [
    chunk("c1", "Pinch lower leaves off tomato plants.", [0.8, 0.3, 0.0, 0.0], GROWING),
    chunk("c2", "Brown rings on older foliage mean early blight, a fungus.", [0.1, 1.0, 0.0, 0.0], DISEASES),
    chunk("c3", "Roast tomato halves with garlic and olive oil.", [0.0, 0.0, 1.0, 0.1], COOKING),
    chunk("c4", "Wash the pan while it is still warm.", [0.0, 0.1, 0.3, 0.9], COOKING),
    chunk("c5", "Tomato leaves curl when the plant is short of water.", [0.5, 0.8, 0.0, 0.0], GROWING),
    chunk("c6", "Spray copper fungicide every ten days in damp weeks.", [0.1, 0.6, 0.0, 0.6], DISEASES),
]
QUESTION = "Why are my tomato leaves turning yellow?"
QUESTION_EMBEDDING = [0.2, 1.0, 0.0, 0.0]

LUCENE_OPERATORS = re.compile(r'[+\-&|!(){}\[\]^"~*?:\\/]')


def full_text_query(typed: str) -> str:
    return LUCENE_OPERATORS.sub(" ", typed).lower()


def fused(*rankings: list[Scored[Chunk]], k: int = 60) -> list[str]:
    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, hit in enumerate(ranking, start=1):
            scores[hit.value.id] = scores.get(hit.value.id, 0.0) + 1 / (k + rank)
    return sorted(scores, key=scores.__getitem__, reverse=True)


class Retrieved:
    """What a retrieval found: each search's candidates, and the fused hits, loaded through the view."""

    def __init__(
        self, matching: list[Scored[Chunk]], nearest: list[Scored[Chunk]], hits: list[ChunkInDocument]
    ) -> None:
        self.matching = matching
        self.nearest = nearest
        self.hits = hits


async def retrieve(
    gom: StatelessGraphObjectManager, question: str, embedding: list[float], *, top_k: int = 3, candidates: int = 4
) -> Retrieved:
    query = full_text_query(question)
    matching = await gom.load_matching(Chunk, query, top_k=candidates) if re.search(r"\w", query) else []
    nearest = await gom.load_nearest(Chunk, embedding, top_k=candidates)
    ids = fused(matching, nearest)[:top_k]
    views = await gom.load_all(ChunkInDocument, where=refs(ChunkInDocument).chunk.id.in_(ids))
    by_id = {it.chunk.id: it for it in views}
    return Retrieved(matching, nearest, [by_id[it] for it in ids if it in by_id])


def rag_drivine(path: str) -> DrivineAssembly:
    """The page's assembly, over the test's file."""

    class RagDrivine(DrivineAssembly):
        def register_databases(self, registry: DatabaseRegistry) -> None:
            registry.builder().database_type(DatabaseType.SQLITE).database_name(path).register()

        def schema_options(self) -> SchemaOptions:
            return SchemaOptions([SchemaCatalog.from_fragments(Chunk, Document)])

    return RagDrivine()


def cosine_score(a: list[float], b: list[float]) -> float:
    cos = sum(x * y for x, y in zip(a, b, strict=True)) / (math.hypot(*a) * math.hypot(*b))
    return (1 + cos) / 2


def ids(hits: list[Scored[Chunk]]) -> list[str]:
    return [it.value.id for it in hits]


async def test_the_searches_disagree_and_fusion_ranks_first_the_chunk_both_find_second(path: str):
    async with rag_drivine(path) as drivine:
        gom = drivine.graph_object_manager()
        await gom.save_all(LIBRARY)
        found = await retrieve(gom, QUESTION, QUESTION_EMBEDDING)
    # BM25 over "why are my tomato leaves turning yellow": c1 and c5 hold tomato and leaves, c1 the shorter; c3 tomato
    # alone. The best is scaled to 1.
    assert ids(found.matching) == ["c1", "c5", "c3"]
    assert found.matching[0].score == pytest.approx(1.0)
    assert 1.0 > found.matching[1].score > found.matching[2].score > 0
    # Cosine, every chunk measured: c2, which holds no word of the question, is nearest. Each score is (1 + cos) / 2.
    assert ids(found.nearest) == ["c2", "c5", "c6", "c1"]
    by_id = {it.chunk.id: it.chunk for it in LIBRARY}
    for hit in found.nearest:
        assert hit.score == pytest.approx(cosine_score(QUESTION_EMBEDDING, by_id[hit.value.id].embedding))
    # Reciprocal rank fusion, k = 60: c5, second in both (2 / 62), passes c1, first and fourth (1 / 61 + 1 / 64), and
    # c2, first in one (1 / 61).
    assert [it.chunk.id for it in found.hits] == ["c5", "c1", "c2"]
    assert [it.document.title for it in found.hits] == ["Growing tomatoes", "Growing tomatoes", "Tomato diseases"]
    assert found.hits[0].chunk == by_id["c5"]


async def test_the_graph_and_its_schema_are_in_the_one_file_and_the_file_reopened_gives_the_same_hits(path: str):
    async with rag_drivine(path) as drivine:
        gom = drivine.graph_object_manager()
        await gom.save_all(LIBRARY)
        before = await retrieve(gom, QUESTION, QUESTION_EMBEDDING)
    # A fresh registry over the file, with no schema of its own to apply: what it finds, the file holds.
    async with DatabaseRegistry() as registry:
        registry.builder().database_type(DatabaseType.SQLITE).database_name(path).register()
        gom = StatelessGraphObjectManager(PersistenceManagerFactory(registry).get())
        assert sorted((it.label, it.properties) for it in await gom.indexes.list("RANGE")) == [
            ("Chunk", ("id",)),
            ("Document", ("id",)),
        ]
        assert [(it.label, it.properties) for it in await gom.indexes.list("FULLTEXT")] == [("Chunk", ("text",))]
        assert [(it.label, it.properties, it.dimensions, it.similarity) for it in await gom.indexes.list("VECTOR")] == [
            ("Chunk", ("embedding",), 4, "COSINE")
        ]
        after = await retrieve(gom, QUESTION, QUESTION_EMBEDDING)
        assert await gom.count(Chunk) == 6
        assert await gom.count(ChunkInDocument) == 6
    assert ids(after.matching) == ids(before.matching)
    assert [it.score for it in after.matching] == pytest.approx([it.score for it in before.matching])
    assert ids(after.nearest) == ids(before.nearest)
    assert [it.score for it in after.nearest] == pytest.approx([it.score for it in before.nearest])
    assert after.hits == before.hits
    # Nothing beside the file but SQLite's log of it, while it is open.
    assert {it.name for it in Path(path).parent.iterdir()} <= {"graph.db", "graph.db-wal", "graph.db-shm"}


async def test_text_a_user_typed_is_searched_as_its_words_once_the_operators_are_taken_out(path: str):
    async with rag_drivine(path) as drivine:
        gom = drivine.graph_object_manager()
        await gom.save_all(LIBRARY)
        # As it is, the text is a query: -leaves leaves out each chunk with leaves, and a question of operators alone
        # is refused.
        assert ids(await gom.load_matching(Chunk, "tomato -leaves", top_k=10)) == ["c3"]
        with pytest.raises(DrivineError, match="needs a word to look for"):
            await gom.load_matching(Chunk, "?", top_k=10)
        with pytest.raises(DrivineError, match="needs a word to look for"):
            await gom.load_matching(Chunk, "NOT tomato", top_k=10)
        # Taken out, and the case lowered, each is words: NOT is the word not, which no chunk holds.
        assert full_text_query("tomato -leaves") == "tomato  leaves"
        assert ids(await gom.load_matching(Chunk, full_text_query("tomato -leaves"), top_k=10)) == ["c1", "c5", "c3"]
        assert ids(await gom.load_matching(Chunk, full_text_query("NOT tomato"), top_k=10)) == ["c1", "c3", "c5"]
        typed = 'tomato && (leaves "curl: ~2^3 \\ / { } [ ] ! *'
        assert ids(await gom.load_matching(Chunk, full_text_query(typed), top_k=10)) == ["c5", "c1", "c3"]
        # A question with no word left, operators or other punctuation alone, searches by its embedding alone.
        with pytest.raises(DrivineError, match="needs a word to look for"):
            await gom.load_matching(Chunk, full_text_query("…"), top_k=10)
        for typed in ["?", "…", "' -- ,."]:
            found = await retrieve(gom, typed, QUESTION_EMBEDDING)
            assert found.matching == []
            assert [it.chunk.id for it in found.hits] == ["c2", "c5", "c6"]
