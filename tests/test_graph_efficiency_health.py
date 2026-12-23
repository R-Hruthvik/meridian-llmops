"""Graph extraction gating and graph backend health reporting."""

import pytest
from fastapi.testclient import TestClient

from services.ingestion.graph_store import KnowledgeGraphStore
from services.ingestion.pipeline import IngestionPipeline
from tests.fakes import FakeEmbedder, make_vector_store

DOC_TEXT = "FastAPI connects to Qdrant. Neo4j stores entity relationships."


def build_pipeline(tmp_path, graph_extraction_enabled: bool) -> IngestionPipeline:
    embedder = FakeEmbedder()
    return IngestionPipeline(
        vector_store=make_vector_store(embedder),
        embedder=embedder,
        storage_root=tmp_path / "storage",
        graph_extraction_enabled=graph_extraction_enabled,
    )


def test_ingest_skips_graph_extraction_when_disabled(tmp_path):
    pipeline = build_pipeline(tmp_path, graph_extraction_enabled=False)

    result = pipeline.ingest_text(text=DOC_TEXT, title="Graph Off")

    assert result.entities_extracted == 0
    assert result.relationships_extracted == 0
    assert pipeline.graph_store.entities == {}
    assert pipeline.graph_store.relationships == []


def test_ingest_extracts_graph_when_enabled(tmp_path):
    pipeline = build_pipeline(tmp_path, graph_extraction_enabled=True)

    result = pipeline.ingest_text(text=DOC_TEXT, title="Graph On")

    assert result.entities_extracted >= 1
    assert pipeline.graph_store.entities


def test_backend_status_distinguishes_disabled_from_offline():
    disabled = KnowledgeGraphStore(in_memory=True)
    assert disabled.backend_status == "disabled"

    fallback = KnowledgeGraphStore(in_memory=True)
    fallback._neo4j_fallback = True
    assert fallback.backend_status == "fallback"

    ok = KnowledgeGraphStore(in_memory=True)
    ok._neo4j_available = True
    assert ok.backend_status == "ok"

    degraded = KnowledgeGraphStore(in_memory=True)
    degraded.in_memory = False
    assert degraded.backend_status == "degraded"


@pytest.mark.parametrize(
    ("fallback", "available", "expected"),
    [
        (True, False, "fallback"),
        (False, True, "ok"),
        (False, False, "disabled"),
    ],
)
def test_health_endpoints_report_graph_state(
    monkeypatch, fallback: bool, available: bool, expected: str
):
    from services.rag_engine.app import app
    from services.rag_engine.routers import ops

    store = KnowledgeGraphStore(in_memory=True)
    store._neo4j_fallback = fallback
    store._neo4j_available = available
    monkeypatch.setattr(ops, "graph_store", store)

    with TestClient(app) as client:
        ready = client.get("/health/ready").json()
        health = client.get(
            "/health", headers={"X-API-Key": "meridian-test-secret-key-2026"}
        ).json()

    assert ready["graph"] == expected
    assert health["graph"] == expected
