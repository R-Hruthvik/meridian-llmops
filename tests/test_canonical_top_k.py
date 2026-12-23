"""Canonical top_k: every backend default resolves from settings, never a literal."""

import pytest

from packages.core.models import Chunk, QueryRequest
from packages.core.settings import get_settings
from services.rag_engine.agent.graph import resolve_retrieval_breadth
from services.rag_engine.retrieval.bm25 import BM25Index
from services.rag_engine.retrieval.hybrid import HybridRetriever
from services.rag_engine.routers.query import RetrieveRequest
from tests.fakes import FakeEmbedder, make_vector_store


@pytest.fixture
def configured_top_k(monkeypatch):
    monkeypatch.setattr(get_settings(), "retrieval_default_top_k", 3)
    return 3


def test_graph_breadth_falls_back_to_configured_default(configured_top_k):
    assert resolve_retrieval_breadth(None) == (configured_top_k, configured_top_k)
    assert resolve_retrieval_breadth({"configurable": {}}) == (
        configured_top_k,
        configured_top_k,
    )
    assert resolve_retrieval_breadth({"configurable": {"top_k": "bad"}}) == (
        configured_top_k,
        configured_top_k,
    )


def test_graph_breadth_explicit_top_k_wins_over_configured_default(configured_top_k):
    assert resolve_retrieval_breadth({"configurable": {"top_k": 7}}) == (7, 7)


def test_request_models_default_to_configured_top_k(configured_top_k):
    assert QueryRequest(query="q").top_k == configured_top_k
    assert RetrieveRequest(query="q").top_k == configured_top_k


def test_hybrid_retrieve_defaults_to_configured_top_k(configured_top_k):
    chunks = [
        Chunk(
            id=f"c{i}",
            document_id="d1",
            text=f"Qdrant vector database chunk {i} for retrieval defaults.",
            section_heading="Storage",
        )
        for i in range(6)
    ]
    embedder = FakeEmbedder()
    vector_store = make_vector_store(embedder)
    vector_store.upsert_chunks(chunks, embedder.embed_passages([c.text for c in chunks]))
    retriever = HybridRetriever(
        embedder=embedder, vector_store=vector_store, bm25_index=BM25Index(chunks)
    )

    result = retriever.retrieve("Qdrant vector database")

    assert result.top_k == configured_top_k
    assert result.params["top_k"] == configured_top_k
    assert len(result.chunks) <= configured_top_k
