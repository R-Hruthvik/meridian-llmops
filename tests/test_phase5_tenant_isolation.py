"""Two-tenant regressions for document, lexical, and graph isolation."""

import json

import pytest
from fastapi.testclient import TestClient

from packages.core.models import Chunk
from packages.core.settings import get_settings
from services.gateway import auth
from services.ingestion.pipeline import IngestionPipeline
from services.rag_engine import app as app_module
from services.rag_engine.retrieval.bm25 import BM25Index
from services.rag_engine.retrieval.hybrid import HybridRetriever
from tests.fakes import FakeEmbedder, FakeLLM, make_vector_store


@pytest.fixture
def tenant_client(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ENV", "testing")
    monkeypatch.setenv(
        "API_KEYS",
        json.dumps(
            {
                "tenant-a-key": {"tenant": "tenant-a", "role": "user"},
                "tenant-b-key": {"tenant": "tenant-b", "role": "user"},
                "operator-key": {"tenant": "operations", "role": "admin"},
            }
        ),
    )
    monkeypatch.setenv("ADMIN_API_KEY", "operator-key")
    get_settings.cache_clear()
    auth._rate_limits.clear()

    embedder = FakeEmbedder()
    vector_store = make_vector_store(embedder)
    pipeline = IngestionPipeline(vector_store, embedder=embedder, storage_root=tmp_path)
    retriever = HybridRetriever(embedder, vector_store)
    llm = FakeLLM()
    monkeypatch.setattr(app_module, "vector_store", vector_store)
    monkeypatch.setattr(app_module, "ingestion_pipeline", pipeline)
    monkeypatch.setattr(app_module, "retriever", retriever)
    monkeypatch.setattr(app_module, "llm_client", llm)
    settings = app_module._core_get_settings()
    monkeypatch.setattr(
        app_module,
        "agent_graph",
        app_module.build_rag_agent_graph(
            retriever=retriever,
            llm_client=llm,
            llm_config_getter=app_module._resolve_active_llm_config_with_secrets,
            min_dense_score=settings.min_dense_score,
            debug_log_prompts=settings.debug_log_prompts,
        ),
    )
    llm_snapshot = dict(app_module._runtime_llm_settings)
    app_module._runtime_llm_settings.update(
        {"active_provider": "openai", "openai_api_key": "test-key-not-real", "default_model": "gpt-4o-mini"}
    )
    client = TestClient(app_module.app)
    yield client, pipeline, retriever
    vector_store.client.close()
    app_module._runtime_llm_settings.clear()
    app_module._runtime_llm_settings.update(llm_snapshot)
    get_settings.cache_clear()


def test_document_catalog_and_ids_are_scoped_to_api_key_tenant(tenant_client):
    client, pipeline, _ = tenant_client
    tenant_a = pipeline.ingest_text(
        "Tenant A confidential phrase.", "Tenant A", tenant_id="tenant-a"
    ).document_id
    tenant_b = pipeline.ingest_text(
        "Tenant B confidential phrase.", "Tenant B", tenant_id="tenant-b"
    ).document_id
    headers_a = {"X-API-Key": "tenant-a-key", "X-Tenant-Id": "tenant-b"}
    headers_b = {"X-API-Key": "tenant-b-key"}

    catalog_a = client.get("/v1/documents", headers=headers_a).json()
    catalog_b = client.get("/v1/documents", headers=headers_b).json()
    assert [doc["id"] for doc in catalog_a["documents"]] == [tenant_a]
    assert [doc["id"] for doc in catalog_b["documents"]] == [tenant_b]
    assert client.get(f"/v1/documents/{tenant_b}", headers=headers_a).status_code == 404
    assert client.get(f"/v1/documents/{tenant_b}/chunks", headers=headers_a).status_code == 404
    assert client.delete(f"/v1/documents/{tenant_b}", headers=headers_a).status_code == 404
    assert pipeline.get_document(tenant_b) is not None


def test_user_cannot_clear_global_documents(tenant_client):
    client, pipeline, _ = tenant_client
    pipeline.ingest_text("Tenant A data.", "Tenant A", tenant_id="tenant-a")
    pipeline.ingest_text("Tenant B data.", "Tenant B", tenant_id="tenant-b")

    response = client.delete("/v1/documents", headers={"X-API-Key": "tenant-a-key"})

    assert response.status_code == 403
    assert {doc["tenant_id"] for doc in pipeline.get_documents()} == {"tenant-a", "tenant-b"}


def test_bm25_filters_tenant_corpus_before_top_k():
    chunks = [
        Chunk(
            id=f"b-{index}",
            document_id=f"doc-b-{index}",
            text="needle " * 8,
            metadata={"tenant_id": "tenant-b"},
        )
        for index in range(25)
    ]
    chunks.append(
        Chunk(
            id="a-hit",
            document_id="doc-a",
            text="needle",
            metadata={"tenant_id": "tenant-a"},
        )
    )
    chunks.append(
        Chunk(
            id="a-other",
            document_id="doc-a",
            text="different terms",
            metadata={"tenant_id": "tenant-a"},
        )
    )
    chunks.append(
        Chunk(
            id="a-other-2",
            document_id="doc-a",
            text="more distinct words",
            metadata={"tenant_id": "tenant-a"},
        )
    )
    index = BM25Index(chunks)

    result = index.search("needle", top_k=1, tenant_id="tenant-a")

    assert [hit.chunk_id for hit in result] == ["a-hit"]



def test_index_diagnostics_are_reserved_for_platform_admin(tenant_client):
    client, _, _ = tenant_client
    assert client.get("/v1/index/status", headers={"X-API-Key": "tenant-a-key"}).status_code == 403
    assert client.get("/v1/index/status", headers={"X-API-Key": "operator-key"}).status_code == 200


def test_query_endpoints_are_tenant_isolated(tenant_client):
    client, pipeline, retriever = tenant_client
    pipeline.ingest_text("Tenant B secret: ALPHA-999.", "B doc", source="b.md", tenant_id="tenant-b")
    pipeline.ingest_text("Tenant A public: BETA-111.", "A doc", source="a.md", tenant_id="tenant-a")
    retriever.update_chunks(pipeline.vector_store.get_all_chunks("tenant-a"), tenant_id="tenant-a")
    retriever.update_chunks(pipeline.vector_store.get_all_chunks("tenant-b"), tenant_id="tenant-b")
    consistency = type("C", (), {"ok": True, "reason": "ok"})()
    app_module.app.state.index_consistency = consistency
    app_module._index_consistency = consistency

    headers_a = {"X-API-Key": "tenant-a-key"}
    payload = {"query": "secret ALPHA BETA", "top_k": 5}

    res = client.post("/v1/query", json=payload, headers=headers_a)
    assert res.status_code == 200
    body = json.dumps(res.json())
    assert "ALPHA-999" not in body
    assert "tenant-b" not in body.lower()

    with client.stream("POST", "/v1/query/stream", json=payload, headers=headers_a) as stream_res:
        assert stream_res.status_code == 200
        streamed = "".join(stream_res.iter_text())
    assert "ALPHA-999" not in streamed
    assert '"tenant-b"' not in streamed.lower()
