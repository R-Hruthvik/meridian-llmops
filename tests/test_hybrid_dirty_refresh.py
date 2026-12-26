"""Dirty-tenant lazy BM25 refresh (#264): ingest marks, retrieve flushes."""

from packages.core.models import Chunk
from services.rag_engine.retrieval.bm25 import BM25Index
from services.rag_engine.retrieval.hybrid import HybridRetriever
from tests.fakes import FakeEmbedder, make_vector_store


def _chunk(cid: str, text: str) -> Chunk:
    return Chunk(id=cid, document_id="d1", text=text, section_heading="S")


def test_mark_dirty_flushes_on_retrieve():
    embedder = FakeEmbedder()
    vector_store = make_vector_store(embedder)
    chunks = [_chunk("c1", "harbor ledger calibration markerone")]
    vector_store.upsert_chunks(chunks, embedder.embed_passages([c.text for c in chunks]))

    # BM25 starts empty: without a flush the new chunk is lexically invisible.
    retriever = HybridRetriever(embedder=embedder, vector_store=vector_store, bm25_index=BM25Index())
    retriever.mark_tenant_dirty("default")

    result = retriever.retrieve("harbor ledger calibration markerone", top_k=5)
    assert retriever._dirty_tenants == set()
    assert retriever.bm25_index.chunk_of("c1") is not None
    assert any(hit.chunk_id == "c1" for hit in result.chunks)


def test_update_chunks_clears_dirty_flag():
    embedder = FakeEmbedder()
    vector_store = make_vector_store(embedder)
    retriever = HybridRetriever(embedder=embedder, vector_store=vector_store, bm25_index=BM25Index())
    retriever.mark_tenant_dirty("default")
    retriever.update_chunks([_chunk("c1", "alpha beta")], tenant_id="default")
    assert retriever._dirty_tenants == set()
