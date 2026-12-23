"""POST /v1/retrieve — retrieval-only endpoint with per-stage scores and timings."""

import json

import pytest
from fastapi.testclient import TestClient

from services.rag_engine.app import app

RETRIEVE_API_KEY = "retrieve-test-key"
HEADERS = {"X-API-Key": RETRIEVE_API_KEY, "X-Tenant-Id": "retrieve-tenant"}


@pytest.fixture
def seeded_retriever(monkeypatch):
    # FakeEmbedder cosine scores sit far below the production 0.60 floor;
    # disable it by default (as the query fixtures do) so these tests
    # exercise retrieval, then opt into floors explicitly where tested.
    from packages.core.settings import get_settings

    monkeypatch.setattr(get_settings(), "min_dense_score", 0.0)
    monkeypatch.setenv(
        "API_KEYS", json.dumps({RETRIEVE_API_KEY: {"tenant": "retrieve-tenant", "role": "user"}})
    )
    from services.rag_engine import app as app_module
    from tests.fakes import FakeEmbedder

    embedder = FakeEmbedder(app_module.vector_store.dim)
    app_module.ingestion_pipeline.embedder = embedder
    app_module.retriever.embedder = embedder
    app_module.vector_store.ensure_collection()
    app_module.ingestion_pipeline.ingest_text(
        title="Retrieve Fixture",
        text=(
            "Qdrant is a vector database used for dense similarity search. "
            "It stores embeddings and supports filtered payload queries. "
            "Neo4j is a graph database used for entity relationships."
        ),
        source="retrieve_fixture.md",
        tenant_id="retrieve-tenant",
    )
    app_module.retriever.update_chunks(app_module.vector_store.get_all_chunks())


@pytest.fixture
def client(seeded_retriever):
    return TestClient(app)


def test_retrieve_returns_ranked_chunks_with_scores_and_timings(client):
    resp = client.post(
        "/v1/retrieve",
        headers=HEADERS,
        json={"query": "What is Qdrant?", "top_k": 3},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["query"] == "What is Qdrant?"
    assert data["top_k"] == 3
    assert data["chunks"], "endpoint must return ranked chunks"
    first = data["chunks"][0]
    assert first["rank"] == 1
    assert first["chunk_id"]
    assert first["text"]
    assert "Qdrant" in first["text"]
    assert {"dense", "bm25", "rrf", "final", "rerank"} <= set(first["scores"])
    assert isinstance(first["score"], (int, float))
    assert first["score"] == first["scores"]["final"]
    assert first["retrieval_method"] == "hybrid"
    assert set(data["timings_ms"]) >= {"embed", "dense", "bm25", "fusion", "rerank", "total"}


def test_retrieve_respects_top_k(client):
    resp = client.post(
        "/v1/retrieve",
        headers=HEADERS,
        json={"query": "vector database embeddings", "top_k": 1},
    )
    assert resp.status_code == 200
    assert len(resp.json()["chunks"]) == 1


def test_retrieve_requires_auth():
    client = TestClient(app)
    resp = client.post("/v1/retrieve", json={"query": "What is Qdrant?", "top_k": 3})
    assert resp.status_code == 401


def test_retrieve_ignores_spoofed_tenant_header(client):
    resp = client.post(
        "/v1/retrieve",
        headers={"X-API-Key": RETRIEVE_API_KEY, "X-Tenant-Id": "other-tenant"},
        json={"query": "What is Qdrant?", "top_k": 5},
    )
    assert resp.status_code == 200
    assert resp.json()["chunks"]


def _params(resp):
    assert resp.status_code == 200
    return resp.json()["params"]


def test_retrieve_reports_effective_parameters(client):
    from packages.core.settings import get_settings

    params = _params(
        client.post(
            "/v1/retrieve",
            headers=HEADERS,
            json={"query": "What is Qdrant?", "top_k": 3},
        )
    )
    assert params["top_k"] == 3
    assert params["pool"] == 20
    assert params["rrf_k"] == 60
    assert params["min_dense_score"] == pytest.approx(get_settings().min_dense_score)
    assert params["rerank"] is False
    assert params["review_penalty"] == pytest.approx(0.5)
    assert params["expand_adjacent"] is False
    assert params["adjacent_window"] == 0


def test_retrieve_default_top_k_matches_configured_default(client):
    from packages.core.settings import get_settings

    params = _params(
        client.post("/v1/retrieve", headers=HEADERS, json={"query": "Qdrant"})
    )
    expected = get_settings().retrieval_default_top_k
    assert params["top_k"] == expected
    assert params["pool"] == max(20, 4 * expected)


def test_retrieve_applies_optional_overrides(client):
    params = _params(
        client.post(
            "/v1/retrieve",
            headers=HEADERS,
            json={
                "query": "Qdrant vector database",
                "top_k": 2,
                "expand": True,
                "adjacent_window": 2,
                "rerank": False,
            },
        )
    )
    assert params["top_k"] == 2
    assert params["expand_adjacent"] is True
    assert params["adjacent_window"] == 2
    assert params["rerank"] is False


def test_retrieve_min_dense_score_applies_settings_floor_and_override(client, monkeypatch):
    from packages.core.settings import get_settings

    monkeypatch.setattr(get_settings(), "min_dense_score", 0.99)

    floored = client.post(
        "/v1/retrieve",
        headers=HEADERS,
        json={"query": "What is Qdrant?", "top_k": 3},
    )
    assert floored.status_code == 200
    assert floored.json()["chunks"] == []
    assert floored.json()["params"]["min_dense_score"] == pytest.approx(0.99)

    overridden = client.post(
        "/v1/retrieve",
        headers=HEADERS,
        json={"query": "What is Qdrant?", "top_k": 3, "min_dense_score": 0.0},
    )
    assert overridden.status_code == 200
    assert overridden.json()["chunks"]
    assert overridden.json()["params"]["min_dense_score"] == pytest.approx(0.0)


@pytest.mark.parametrize(
    "body",
    [
        {"query": "x", "top_k": 0},
        {"query": "x", "min_dense_score": -0.1},
        {"query": "x", "min_dense_score": 1.5},
        {"query": "x", "top_k": 21},
        {"query": "x", "expand": True, "adjacent_window": 0},
        {"query": "x", "expand": True, "adjacent_window": 6},
        {"query": "x", "adjacent_window": 2},
    ],
)
def test_retrieve_rejects_invalid_parameters(client, body):
    assert client.post("/v1/retrieve", headers=HEADERS, json=body).status_code == 422
