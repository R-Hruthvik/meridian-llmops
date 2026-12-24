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
from tests.fakes import FakeEmbedder, make_vector_store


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
    monkeypatch.setattr(app_module, "vector_store", vector_store)
    monkeypatch.setattr(app_module, "ingestion_pipeline", pipeline)
    monkeypatch.setattr(app_module, "retriever", retriever)
    client = TestClient(app_module.app)
    yield client, pipeline, retriever
    vector_store.client.close()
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
