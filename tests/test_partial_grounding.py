"""Partial grounding: answer supported sub-parts, refuse explicitly, retry boundedly."""

import pytest

from packages.core.models import Chunk
from services.ingestion.graph_store import KnowledgeGraphStore
from services.rag_engine.agent.graph import build_rag_agent_graph
from services.rag_engine.generation.prompt import SYSTEM_PROMPT
from services.rag_engine.retrieval.hybrid import RankedChunk, RetrievalResult
from tests.fakes import FakeLLM

INSUFFICIENT = "I don't have enough information in the provided documents to answer that."


def _state(query: str, max_cycles: int = 2) -> dict:
    return {
        "query": query,
        "current_search_query": query,
        "retrieved_chunks": [],
        "entities": [],
        "draft_answer": "",
        "cycle_count": 0,
        "max_cycles": max_cycles,
        "is_refusal": False,
        "tenant_id": "test",
    }


def _graph(chunks_with_scores, client):
    class Retriever:
        def retrieve(self, query, top_k=5, tenant_id="default", debug=False):
            return RetrievalResult(
                query,
                top_k,
                [
                    RankedChunk(chunk, index + 1, scores)
                    for index, (chunk, scores) in enumerate(chunks_with_scores[:top_k])
                ],
                timings_ms={"total": 1.0},
            )

    return build_rag_agent_graph(
        Retriever(), KnowledgeGraphStore(in_memory=True), llm_client=client
    )


def test_prompt_requires_partial_answers_instead_of_blanket_refusal():
    assert "answer only part of a multi-part question" in SYSTEM_PROMPT
    assert "state explicitly which parts the sources do not cover" in SYSTEM_PROMPT
    assert "do not refuse the whole question" in SYSTEM_PROMPT
    # The exact refusal sentence remains the no-support-at-all outcome.
    assert f'reply exactly: "{INSUFFICIENT}"' in SYSTEM_PROMPT
    # Numbered sub-part handling: enumerate, answer each supported one,
    # and use one explicit sentence for the unsupported ones.
    assert "first list its numbered sub-parts" in SYSTEM_PROMPT
    assert "check each numbered sub-part against the sources" in SYSTEM_PROMPT
    assert "answer every supported sub-part in order with citations" in SYSTEM_PROMPT
    assert "exactly one explicit sentence naming them" in SYSTEM_PROMPT


@pytest.mark.asyncio
async def test_partial_answer_is_answered_not_refused():
    chunk = Chunk(id="c1", document_id="d1", text="Qdrant stores vectors.")
    client = FakeLLM(
        content="The sources do not cover who founded Qdrant. Qdrant stores vectors [1]."
    )
    graph = _graph([(chunk, {"dense": 0.9, "bm25": 0.0, "final": 0.9})], client)

    result = await graph.ainvoke(
        _state("What does Qdrant store and who founded it?", max_cycles=1),
        config={"configurable": {"top_k": 1}},
    )

    assert result["answer_status"] == "answered"
    assert result["is_refusal"] is False
    assert "do not cover" in result["draft_answer"]
    assert result["verification_result"].status == "citations_ok"


@pytest.mark.asyncio
async def test_model_refusal_gets_explicit_refused_status():
    chunk = Chunk(id="c1", document_id="d1", text="Qdrant stores vectors.")
    client = FakeLLM(content=INSUFFICIENT)
    graph = _graph([(chunk, {"dense": 0.9, "bm25": 0.0, "final": 0.9})], client)

    result = await graph.ainvoke(
        _state("What does Qdrant store and who founded it?", max_cycles=1),
        config={"configurable": {"top_k": 1}},
    )

    assert result["answer_status"] == "refused"
    assert result["is_refusal"] is True
    assert result["draft_answer"] == INSUFFICIENT
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_weak_first_pass_retries_until_max_cycles():
    weak = Chunk(id="c-weak", document_id="d1", text="An unrelated operations note.")
    strong = Chunk(id="c-strong", document_id="d1", text="Qdrant stores vectors.")
    client = FakeLLM(content="Qdrant stores vectors [1].")

    class FlakyRetriever:
        def __init__(self):
            self.calls = 0

        def retrieve(self, query, top_k=5, tenant_id="default", debug=False):
            self.calls += 1
            if self.calls == 1:
                ranked = [RankedChunk(weak, 1, {"dense": 0.1, "bm25": 0.0, "final": 0.1})]
            else:
                ranked = [RankedChunk(strong, 1, {"dense": 0.9, "bm25": 0.0, "final": 0.9})]
            return RetrievalResult(query, top_k, ranked, timings_ms={"total": 1.0})

    graph = build_rag_agent_graph(
        FlakyRetriever(), KnowledgeGraphStore(in_memory=True), llm_client=client
    )

    result = await graph.ainvoke(
        _state("What does the Qdrant vector database store for similarity search?", max_cycles=2),
        config={"configurable": {"top_k": 1}},
    )

    assert result["cycle_count"] == 2
    assert result["answer_status"] == "answered"
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_persistent_insufficiency_exhausts_cycles_without_generation():
    weak = Chunk(id="c-weak", document_id="d1", text="An unrelated operations note.")
    client = FakeLLM(content="unused")
    graph = _graph([(weak, {"dense": 0.1, "bm25": 0.0, "final": 0.1})], client)

    result = await graph.ainvoke(
        _state("What does the Qdrant vector database store for similarity search?", max_cycles=2),
        config={"configurable": {"top_k": 1}},
    )

    assert result["cycle_count"] == 2
    assert result["answer_status"] == "insufficient_context"
    assert result["draft_answer"] == INSUFFICIENT
    assert client.calls == []


@pytest.mark.asyncio
async def test_partial_answer_is_terminal_not_retried_as_refusal():
    chunk = Chunk(id="c1", document_id="d1", text="Qdrant stores vectors.")
    client = FakeLLM(
        content="The sources do not cover who founded Qdrant. Qdrant stores vectors [1]."
    )
    graph = _graph([(chunk, {"dense": 0.9, "bm25": 0.0, "final": 0.9})], client)

    result = await graph.ainvoke(
        _state("What does Qdrant store and who founded it?", max_cycles=2),
        config={"configurable": {"top_k": 1}},
    )

    assert result["cycle_count"] == 1
    assert result["answer_status"] == "answered"
    assert result["is_refusal"] is False
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_model_refusal_retries_until_max_cycles_then_refused():
    chunk = Chunk(id="c1", document_id="d1", text="Qdrant stores vectors.")
    client = FakeLLM(content=INSUFFICIENT)
    graph = _graph([(chunk, {"dense": 0.9, "bm25": 0.0, "final": 0.9})], client)

    result = await graph.ainvoke(
        _state("What does Qdrant store and who founded it?", max_cycles=2),
        config={"configurable": {"top_k": 1}},
    )

    assert result["cycle_count"] == 2
    assert result["answer_status"] == "refused"
    assert result["is_refusal"] is True
    assert result["draft_answer"] == INSUFFICIENT
    assert len(client.calls) == 2
