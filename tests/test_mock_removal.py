"""Regression coverage: the shipped mock provider is gone and failures fail closed.

Every test here drives the real RAG/gateway code paths. LLM traffic in the
positive tests goes through a test-only httpx.MockTransport double
(``tests/fakes/llm_transport.py``), never through shipped mock logic.
"""

import json

import pytest
from fastapi.testclient import TestClient

from services.rag_engine.routers import _state
from tests.fakes.llm_transport import (
    TEST_API_KEY,
    TEST_BASE_URL,
    chat_response,
    handler_for,
    malformed_json_response,
    mock_client,
    null_content_response,
)

ADMIN = {"X-API-Key": "meridian-test-admin-key-2026"}
USER = {"X-API-Key": "meridian-test-secret-key-2026", "X-Tenant-Id": "test-tenant"}
NOT_CONFIGURED = "No LLM provider is configured. Connect a real model in Settings."
MOCK_WARNING = (
    "Removed legacy provider 'mock' ignored; configure a real LLM provider in Settings."
)


@pytest.fixture(autouse=True)
def _reset_legacy_warning():
    _state._legacy_provider_removed = None
    yield
    _state._legacy_provider_removed = None


@pytest.fixture()
def runtime_state():
    from services.rag_engine import app as rag_app

    snapshot = dict(rag_app._runtime_llm_settings)
    rag_app._runtime_llm_settings.clear()
    rag_app._runtime_llm_settings.update(snapshot)
    yield rag_app._runtime_llm_settings
    rag_app._runtime_llm_settings.clear()
    rag_app._runtime_llm_settings.update(snapshot)


@pytest.fixture()
def client(runtime_state, monkeypatch):
    from services.rag_engine import app as rag_app

    monkeypatch.setattr(
        rag_app.app.state,
        "service_status",
        {"litellm": {"status": "unknown", "reachable": False, "endpoint": ""}},
    )
    runtime_state.update({"active_provider": None, "default_model": None})
    return TestClient(rag_app.app)


def _configure_custom(runtime_state) -> None:
    runtime_state.update(
        {
            "active_provider": "custom",
            "custom_api_key": TEST_API_KEY,
            "custom_base_url": TEST_BASE_URL,
            "default_model": "test-model",
            "provider_models": {"custom": "test-model"},
        }
    )


class _FixedRetrieval:
    """Retrieval stub: replay one precomputed hybrid result, no store involved."""

    def __init__(self, result):
        self._result = result

    def retrieve(self, query, **kwargs):
        return self._result


def _graph_for(rag_app, llm_client, retriever=None):
    from packages.core.settings import get_settings
    from services.rag_engine.routers._state import _resolve_active_llm_config_with_secrets

    settings = get_settings()
    return rag_app.build_rag_agent_graph(
        retriever=retriever or rag_app.retriever,
        llm_client=llm_client,
        llm_config_getter=_resolve_active_llm_config_with_secrets,
        min_dense_score=0.0,
        debug_log_prompts=settings.debug_log_prompts,
    )


def _install_graph(monkeypatch, llm_client, retriever=None):
    from services.rag_engine import app as rag_app
    from services.rag_engine.routers import api as api_module

    graph = _graph_for(rag_app, llm_client, retriever=retriever)
    monkeypatch.setattr(api_module, "agent_graph", graph)
    monkeypatch.setattr(api_module, "llm_client", llm_client)
    monkeypatch.setattr(rag_app, "agent_graph", graph)
    monkeypatch.setattr(rag_app, "llm_client", llm_client)


QUERY_HEADERS = {"X-API-Key": "query-e2e-key", "X-Tenant-Id": "query-e2e-tenant"}


def _seed(runtime_state, llm_client, monkeypatch):
    """Index one fixture document and point the pipeline at a test-only client."""
    from services.rag_engine import app as rag_app
    from tests.fakes import FakeEmbedder

    monkeypatch.setenv(
        "API_KEYS",
        json.dumps({"query-e2e-key": {"tenant": "query-e2e-tenant", "role": "user"}}),
    )
    embedder = FakeEmbedder(rag_app.vector_store.dim)
    rag_app.ingestion_pipeline.embedder = embedder
    rag_app.retriever.embedder = embedder
    rag_app.vector_store.ensure_collection()
    rag_app.ingestion_pipeline.ingest_text(
        title="Query Fixture",
        text=(
            "Qdrant is a vector database used for dense similarity search. "
            "It stores embeddings and supports filtered payload queries."
        ),
        source="query_fixture.md",
        tenant_id="query-e2e-tenant",
    )
    retrieval = rag_app.retriever.retrieve(
        "Qdrant vector database", top_k=3, tenant_id="query-e2e-tenant"
    )
    assert retrieval.chunks, "fixture document must retrieve"
    _install_graph(monkeypatch, llm_client, retriever=_FixedRetrieval(retrieval))
    _configure_custom(runtime_state)


def _sse_frames(text: str) -> list[tuple[str, dict]]:
    frames: list[tuple[str, dict]] = []
    event: str | None = None
    data: list[str] = []
    for line in text.splitlines():
        if line.startswith("event: "):
            event = line[len("event: ") :]
        elif line.startswith("data: "):
            data.append(line[len("data: ") :])
        elif line == "":
            if event is not None and data:
                payload = json.loads("".join(data))
                frames.append((event, payload))
            event, data = None, []
    return frames


def test_unconfigured_query_returns_503_without_retrieval_or_generation(
    client, runtime_state, monkeypatch
):
    from services.rag_engine.routers import api as api_module

    calls: list[str] = []

    class _Exploding:
        def retrieve(self, *args, **kwargs):
            calls.append("retrieve")
            raise AssertionError("retrieval ran with no LLM configured")

        async def astream(self, *args, **kwargs):
            calls.append("astream")
            raise AssertionError("generation ran with no LLM configured")

    monkeypatch.setattr(api_module, "retriever", _Exploding())
    monkeypatch.setattr(api_module, "agent_graph", _Exploding())

    res = client.post("/v1/query", json={"query": "What stores vectors?"}, headers=USER)

    assert res.status_code == 503
    error = res.json()["error"]
    assert error["code"] == "provider_not_configured"
    assert error["message"] == NOT_CONFIGURED
    assert error["detail"] == NOT_CONFIGURED
    assert "answer" not in res.json()
    assert calls == []


def test_unconfigured_stream_returns_503_json_not_sse(client, runtime_state, monkeypatch):
    from services.rag_engine.routers import api as api_module

    class _Exploding:
        async def astream(self, *args, **kwargs):
            raise AssertionError("stream generation ran with no LLM configured")

    monkeypatch.setattr(api_module, "agent_graph", _Exploding())

    res = client.post("/v1/query/stream", json={"query": "What stores vectors?"}, headers=USER)

    assert res.status_code == 503
    assert res.headers["content-type"].startswith("application/json")
    assert res.json()["error"]["code"] == "provider_not_configured"


def test_unconfigured_supporting_endpoints_still_succeed(client):
    assert client.get("/health/live").status_code == 200
    assert client.get("/health/ready").status_code == 200
    assert client.get("/v1/settings/llm", headers=ADMIN).status_code == 200
    assert client.get("/v1/settings/providers", headers=ADMIN).status_code == 200
    retrieve = client.post("/v1/retrieve", json={"query": "vectors", "top_k": 3}, headers=USER)
    assert retrieve.status_code == 200
    assert isinstance(retrieve.json().get("chunks"), list)
    index_status = client.get("/v1/index/status", headers=ADMIN)
    assert index_status.status_code == 200
    assert index_status.json()["llm_configured"] is False


def test_post_settings_llm_mock_is_rejected(client):
    res = client.post("/v1/settings/llm", headers=ADMIN, json={"provider": "mock"})

    assert res.status_code == 400
    assert "Unsupported provider: mock" in res.json()["detail"]


def test_settings_providers_excludes_mock(client):
    body = client.get("/v1/settings/providers", headers=ADMIN).json()
    ids = {provider["id"] for provider in body["providers"]}
    assert "mock" not in ids
    assert {"openai", "anthropic", "groq", "openrouter", "deepseek", "ollama", "custom"} <= ids


def test_query_response_has_no_preview_mode(client, runtime_state, monkeypatch):
    _seed(
        runtime_state,
        mock_client(handler_for(chat_response("Qdrant stores vectors. [1]"))),
        monkeypatch,
    )

    res = client.post(
        "/v1/query", json={"query": "What stores vectors?"}, headers=QUERY_HEADERS
    )

    assert res.status_code == 200
    body = res.json()
    assert "preview_mode" not in body
    assert body["serving_provider"] == "custom"
    assert body["serving_model"] == "test-model"
    assert body["answer"]
    assert body["source_chunks"]


def test_stream_done_frame_has_no_preview_mode(client, runtime_state, monkeypatch):
    from tests.fakes.llm_transport import chat_response, sse_response

    _seed(
        runtime_state,
        mock_client(
            handler_for(
                chat_response("Qdrant stores vectors. [1]"),
                sse_response(["Qdrant ", "stores vectors."]),
            )
        ),
        monkeypatch,
    )

    res = client.post(
        "/v1/query/stream", json={"query": "What stores vectors?"}, headers=QUERY_HEADERS
    )

    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/event-stream")
    assert "preview_mode" not in res.text
    frames = dict(_sse_frames(res.text))
    assert "done" in frames
    assert frames["done"]["serving_provider"] == "custom"
    assert frames["done"]["serving_model"] == "test-model"


@pytest.mark.parametrize("upstream", ["null-content", "malformed-json"])
def test_real_shaped_502_returns_error_without_fabricated_answer(
    client, runtime_state, monkeypatch, upstream
):
    upstream_response = (
        null_content_response() if upstream == "null-content" else malformed_json_response()
    )
    _seed(runtime_state, mock_client(handler_for(upstream_response)), monkeypatch)

    res = client.post(
        "/v1/query", json={"query": "What stores vectors?"}, headers=QUERY_HEADERS
    )

    assert res.status_code == 502
    assert "error" in res.json()
    assert "answer" not in res.json()


def test_legacy_mock_settings_load_unconfigured_with_warning(
    client, runtime_state, monkeypatch, tmp_path
):
    storage = tmp_path / "storage"
    storage.mkdir()
    (storage / ".meridian_settings.json").write_text(
        json.dumps(
            {
                "active_provider": "mock",
                "default_model": "deterministic-mock-v1",
                "provider_models": {
                    "mock": "deterministic-mock-v1",
                    "openai": "gpt-4o-mini",
                },
                "custom_base_url": "http://localhost:3010/v1",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MERIDIAN_STORAGE_ROOT", str(storage))
    loaded = _state._load_persisted_settings()
    assert loaded["active_provider"] is None
    assert loaded["default_model"] is None
    assert "mock" not in loaded["provider_models"]
    assert (storage / ".meridian_settings.json").exists()

    runtime_state.clear()
    runtime_state.update(loaded)
    res = client.get("/v1/settings/llm", headers=ADMIN)

    assert res.status_code == 200
    body = res.json()
    assert body["configured"] is False
    assert body["active_provider"] is None
    assert body["default_model"] is None
    assert body["legacy_provider_removed"] == "mock"
    assert body["llm_config_warning"] == MOCK_WARNING
    assert "localhost:3010" not in json.dumps(body)


def test_client_unconfigured_provider_raises_typed_error():
    import asyncio

    import pytest as _pytest

    from packages.core.errors import ProviderNotConfiguredError
    from tests.fakes.llm_transport import TEST_API_KEY, TEST_BASE_URL, mock_client

    client = mock_client(handler_for(lambda request: None))
    with _pytest.raises(ProviderNotConfiguredError):
        asyncio.run(
            client.chat_completion(
                [{"role": "user", "content": "hi"}],
                provider="mock",
                api_key=TEST_API_KEY,
                base_url=TEST_BASE_URL,
            )
        )


