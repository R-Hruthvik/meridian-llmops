"""The explicit mock provider: deterministic, offline, and usable with zero keys."""

import json

import pytest
from fastapi.testclient import TestClient

from packages.core.errors import ProviderConfigError
from services.gateway.client import MOCK_REFUSAL_ANSWER, LiteLLMClient
from services.rag_engine import app as app_module
from services.rag_engine.agent.graph import build_rag_agent_graph
from tests.fakes import FakeEmbedder

AUTH = {"X-API-Key": "meridian-test-secret-key-2026"}
ADMIN_AUTH = {"X-API-Key": "meridian-test-admin-key-2026"}
MOCK_MODEL = "deterministic-mock-v1"
MOCK_ANSWER = "- Qdrant stores vectors. [1]\n- It also stores payloads. [2]"


def _messages() -> list[dict[str, str]]:
    return [
        {"role": "system", "content": "answer from the sources"},
        {
            "role": "user",
            "content": (
                "Question: what is stored?\n\nSources:\n"
                "[1] (file: a.md)\n<source_text>\nQdrant stores vectors.\n</source_text>\n\n"
                "[2] (file: b.md)\n<source_text>\nIt also stores payloads.\n</source_text>"
            ),
        },
    ]


def _ingest() -> None:
    embedder = FakeEmbedder(app_module.vector_store.dim)
    app_module.ingestion_pipeline.embedder = embedder
    app_module.retriever.embedder = embedder
    app_module.vector_store.ensure_collection()
    app_module.ingestion_pipeline.ingest_text(
        title="Mock Fixture",
        text="Qdrant is a vector database used for dense similarity search.",
        source="mock_fixture.md",
    )
    app_module.retriever.update_chunks(app_module.vector_store.get_all_chunks())


def _install_graph(**overrides):
    options = {
        "retriever": app_module.retriever,
        "llm_client": LiteLLMClient(),
        "llm_config_getter": lambda: {
            "provider": "mock",
            "model": MOCK_MODEL,
            "api_key": None,
            "base_url": "",
        },
        "min_dense_score": 0.0,
        "verify_mode": "citations",
    }
    options.update(overrides)
    app_module.agent_graph = build_rag_agent_graph(**options)
    return app_module.agent_graph


@pytest.mark.asyncio
async def test_mock_completion_is_deterministic_and_cites_numbered_sources():
    client = LiteLLMClient()
    first = await client.chat_completion(_messages(), model="anything", provider="mock")
    second = await client.chat_completion(_messages(), model="anything", provider="mock")

    assert first["choices"] == second["choices"]
    assert first["choices"][0]["message"]["content"] == MOCK_ANSWER
    assert first["provider"] == "mock"
    assert first["model"] == MOCK_MODEL
    assert client.served_snapshot() == (2, "mock", MOCK_MODEL, "anything", True)


@pytest.mark.asyncio
async def test_mock_stream_is_deterministic_and_matches_the_completion():
    client = LiteLLMClient()
    pieces = [piece async for piece in client.chat_completion_stream(_messages(), provider="mock")]

    assert len(pieces) > 1
    assert "".join(pieces) == MOCK_ANSWER
    assert client.served_snapshot() == (1, "mock", MOCK_MODEL, "gpt-4o-mini", True)


@pytest.mark.asyncio
async def test_mock_stream_records_served_state_before_first_chunk():
    client = LiteLLMClient()
    stream = client.chat_completion_stream(_messages(), provider="mock")

    assert await anext(stream)
    assert client.served_snapshot() == (1, "mock", MOCK_MODEL, "gpt-4o-mini", True)
    await stream.aclose()


@pytest.mark.asyncio
async def test_mock_answer_without_sources_returns_real_refusal():
    client = LiteLLMClient()
    response = await client.chat_completion(
        [{"role": "user", "content": "Question: anything?\n\nSources:"}], provider="mock"
    )

    assert response["choices"][0]["message"]["content"] == MOCK_REFUSAL_ANSWER


@pytest.mark.asyncio
async def test_mock_answer_with_empty_prompt_returns_real_refusal():
    client = LiteLLMClient()
    response = await client.chat_completion([], provider="mock")

    assert response["choices"][0]["message"]["content"] == MOCK_REFUSAL_ANSWER


@pytest.mark.asyncio
async def test_mock_answer_dedupes_repeated_source_markers():
    client = LiteLLMClient()
    messages = [
        {
            "role": "user",
            "content": (
                "Sources:\n"
                "[1] (file: a.md)\n<source_text>\nQdrant stores vectors.\n</source_text>\n\n"
                "[1] (file: a.md)\n<source_text>\nQdrant stores vectors again.\n</source_text>\n\n"
                "[2] (file: b.md)\n<source_text>\nIt also stores payloads.\n</source_text>"
            ),
        }
    ]
    response = await client.chat_completion(messages, provider="mock")

    assert response["choices"][0]["message"]["content"] == MOCK_ANSWER


@pytest.mark.asyncio
async def test_mock_answer_is_extractive_and_ignores_bracket_lines_inside_source_text():
    client = LiteLLMClient()
    messages = [
        {
            "role": "user",
            "content": (
                "Question: What is the evidence?\n\nSources:\n"
                "[1] (file: a.md)\n<source_text>\n"
                "First sentence is the evidence. [7] https://example.com/page\n"
                "[3] (not a source header)\n"
                "</source_text>"
            ),
        }
    ]
    response = await client.chat_completion(messages, provider="mock")

    assert response["choices"][0]["message"]["content"] == "- First sentence is the evidence. [1]"


def test_model_fetch_for_mock_needs_no_key_and_calls_no_network():
    response = TestClient(app_module.app).post(
        "/v1/settings/llm/test-and-fetch-models",
        headers=ADMIN_AUTH,
        json={"provider": "mock"},
    )

    assert response.status_code == 200, response.text
    data = response.json()
    assert data["success"] is True
    assert data["models"] == [MOCK_MODEL]


def test_query_with_mock_provider_needs_no_key():
    _ingest()
    _install_graph()

    response = TestClient(app_module.app).post(
        "/v1/query",
        headers=AUTH,
        json={"query": "What is Qdrant?", "top_k": 3, "max_cycles": 1},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["answer"].startswith("- ")
    assert "[1]" in data["answer"]
    assert "qdrant" in data["answer"].lower()
    assert data["serving_provider"] == "mock"
    assert data["serving_model"] == MOCK_MODEL
    assert data["preview_mode"] == "extractive_mock"
    assert data["degraded_reason"] is None
    assert data["verified"] is False
    assert data["verification"]["status"] == "citations_ok"
    assert data["verification"]["scope"] == "format_and_numeric_consistency"


def test_stream_with_mock_provider_reports_mock_serving_fields():
    _ingest()
    _install_graph()

    response = TestClient(app_module.app).post(
        "/v1/query/stream",
        headers=AUTH,
        json={"query": "What is Qdrant?", "top_k": 3, "max_cycles": 1},
    )

    assert response.status_code == 200
    done_frames = [
        json.loads(block.split("data: ", 1)[1].split("\n", 1)[0])
        for block in response.text.strip().split("\n\n")
        if block.startswith("event: done")
    ]
    assert len(done_frames) == 1
    payload = done_frames[0]
    assert payload["answer"].startswith("- ")
    assert "[1]" in payload["answer"]
    assert payload["serving_provider"] == "mock"
    assert payload["serving_model"] == MOCK_MODEL
    assert payload["preview_mode"] == "extractive_mock"
    assert payload["degraded_reason"] is None
    assert payload["verified"] is False
    assert payload["verification"]["status"] == "citations_ok"
    assert payload["verification"]["scope"] == "format_and_numeric_consistency"


@pytest.mark.asyncio
async def test_mock_extractive_answer_uses_top_source_sentences():
    client = LiteLLMClient()
    messages = [
        {
            "role": "user",
            "content": (
                "Question: explain setup?\n\nSources:\n"
                "[1] (file: a.md)\n<source_text>\nInstall the package first. Then run the init command.\n</source_text>\n\n"
                "[2] (file: b.md)\n<source_text>\nSet the API key in settings.\n</source_text>\n\n"
                "[3] (file: c.md)\n<source_text>\nRestart the service after saving.\n</source_text>"
            ),
        }
    ]
    response = await client.chat_completion(messages, provider="mock")
    answer = response["choices"][0]["message"]["content"]

    assert answer.splitlines() == [
        "- Install the package first. [1]",
        "- Set the API key in settings. [2]",
        "- Restart the service after saving. [3]",
    ]


def test_query_with_mock_provider_refuses_off_topic_question():
    _ingest()
    _install_graph()

    response = TestClient(app_module.app).post(
        "/v1/query",
        headers=AUTH,
        json={"query": "What is the capital of France?", "top_k": 3, "max_cycles": 1},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["answer"] == MOCK_REFUSAL_ANSWER
    assert data["answer_status"] in {"insufficient_context", "refused"}
    assert data["refusal"] is True or data["answer_status"] == "insufficient_context"
    assert data["verified"] is False
    assert "Deterministic mock answer" not in data["answer"]


def test_switching_active_provider_to_mock_resolves_the_mock_model():
    before = dict(app_module._runtime_llm_settings)
    try:
        app_module._runtime_llm_settings["active_provider"] = "openai"
        app_module._runtime_llm_settings.pop("default_model", None)
        app_module._runtime_llm_settings.pop("provider_models", None)

        response = TestClient(app_module.app).post(
            "/v1/settings/llm", headers=ADMIN_AUTH, json={"active_provider": "mock"}
        )

        assert response.status_code == 200, response.text
        config = app_module._resolve_active_llm_config_with_secrets()
        assert config["provider"] == "mock"
        assert config["model"] == MOCK_MODEL
    finally:
        app_module._runtime_llm_settings.clear()
        app_module._runtime_llm_settings.update(before)


def test_provider_config_failure_sets_degraded_reason():
    _ingest()

    class FailingClient:
        async def chat_completion(self, **kwargs):
            raise ProviderConfigError("openai", "API key is required for provider openai")

    _install_graph(
        llm_client=FailingClient(),
        llm_config_getter=lambda: {"provider": "openai", "model": "gpt-4o-mini"},
    )

    response = TestClient(app_module.app).post(
        "/v1/query",
        headers=AUTH,
        json={"query": "What is Qdrant?", "top_k": 3, "max_cycles": 1},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["degraded_reason"] == (
        "Generation unavailable via openai: API key is required for provider openai"
    )
    assert data["serving_provider"] is None
    assert data["serving_model"] is None
