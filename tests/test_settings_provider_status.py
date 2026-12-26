"""GET /v1/settings/llm reports active-provider and LiteLLM proxy status separately."""

import pytest
from fastapi.testclient import TestClient

HDR = {"X-API-Key": "meridian-test-admin-key-2026"}


@pytest.fixture()
def runtime_state():
    from services.rag_engine import app as rag_app

    snapshot = dict(rag_app._runtime_llm_settings)
    yield rag_app._runtime_llm_settings
    rag_app._runtime_llm_settings.clear()
    rag_app._runtime_llm_settings.update(snapshot)


@pytest.fixture()
def client(monkeypatch):
    from services.rag_engine.app import app

    monkeypatch.setattr(
        app.state,
        "service_status",
        {
            "litellm": {
                "status": "reachable",
                "reachable": True,
                "endpoint": "http://localhost:4000/health",
            }
        },
    )
    return TestClient(app)


def test_custom_active_provider_does_not_borrow_litellm_verdict(client, runtime_state):
    runtime_state.update(
        {
            "active_provider": "custom",
            "custom_base_url": "https://user:secretpass@custom.example/v1",
            "custom_api_key": "test-custom-key",
            "default_model": "custom-model",
        }
    )

    res = client.get("/v1/settings/llm", headers=HDR)

    assert res.status_code == 200
    body = res.json()
    assert body["active_provider"] == "custom"
    # LiteLLM proxy is not on the active path for a direct custom provider.
    # Do not report a stale/degraded proxy probe as an error.
    assert body["litellm_proxy_reachable"] is None
    assert body["litellm_proxy_status"] == "not_applicable"
    assert body["active_provider_reachable"] is None
    assert body["active_provider_status"] == "not_checked"
    assert body["active_provider_via_litellm_proxy"] is False
    assert body["provider_status"]["active_provider"] == "custom"
    assert body["provider_status"]["litellm_proxy_status"] == "not_applicable"
    # URL credentials never leak.
    assert "secretpass" not in res.text
    assert "user:" not in body["base_url"]
    assert body["base_url"] == "https://custom.example/v1"
    assert body["custom_base_url"] == "https://custom.example/v1"


def test_litellm_active_provider_follows_proxy_verdict(client, monkeypatch, runtime_state):
    from services.rag_engine.app import app

    monkeypatch.setattr(
        app.state,
        "service_status",
        {"litellm": {"status": "degraded", "reachable": False, "endpoint": "http://localhost:4000/health"}},
    )
    runtime_state.update({"active_provider": "litellm", "default_model": "gpt-4o-mini"})

    res = client.get("/v1/settings/llm", headers=HDR)

    assert res.status_code == 200
    body = res.json()
    assert body["active_provider"] == "litellm"
    assert body["active_provider_via_litellm_proxy"] is True
    assert body["active_provider_reachable"] is False
    assert body["active_provider_status"] == "unreachable"
    assert body["litellm_proxy_reachable"] is False


def test_unconfigured_active_provider_reports_not_configured(client, runtime_state):
    runtime_state.update({"active_provider": None, "default_model": None})

    res = client.get("/v1/settings/llm", headers=HDR)

    assert res.status_code == 200
    body = res.json()
    assert body["configured"] is False
    assert body["active_provider"] is None
    assert body["default_model"] is None
    assert body["base_url"] is None
    assert body["active_provider_reachable"] is None
    assert body["active_provider_status"] == "not_configured"
    assert body["litellm_proxy_status"] == "not_applicable"
    assert body["litellm_proxy_reachable"] is None


def test_legacy_mock_provider_normalizes_to_unconfigured(client, runtime_state):
    runtime_state.update(
        {"active_provider": "mock", "default_model": "deterministic-mock-v1"}
    )

    res = client.get("/v1/settings/llm", headers=HDR)

    assert res.status_code == 200
    body = res.json()
    assert body["configured"] is False
    assert body["active_provider"] is None
    assert body["default_model"] is None
    assert body["legacy_provider_removed"] == "mock"
    assert body["llm_config_warning"] == (
        "Removed legacy provider 'mock' ignored; configure a real LLM provider in Settings."
    )


def test_unprobed_litellm_status_is_not_checked(client, monkeypatch, runtime_state):
    from services.rag_engine.app import app

    monkeypatch.setattr(
        app.state,
        "service_status",
        {"litellm": {"status": "unknown", "reachable": False, "endpoint": ""}},
    )
    runtime_state.update({"active_provider": "litellm", "default_model": "gpt-4o-mini"})

    res = client.get("/v1/settings/llm", headers=HDR)

    assert res.status_code == 200
    body = res.json()
    assert body["litellm_proxy_reachable"] is None
    assert body["litellm_proxy_status"] == "not_checked"
    assert body["active_provider_reachable"] is None


def test_llm_summary_visible_to_non_admin_without_secrets(client, runtime_state):
    runtime_state.update(
        {
            "active_provider": "custom",
            "custom_base_url": "https://user:secretpass@custom.example/v1",
            "custom_api_key": "test-custom-key",
            "default_model": "custom-model",
        }
    )
    user_hdr = {"X-API-Key": "meridian-test-secret-key-2026"}

    res = client.get("/v1/settings/llm/summary", headers=user_hdr)
    assert res.status_code == 200
    body = res.json()
    assert body["configured"] is True
    assert body["provider"] == "custom"
    assert body["model"] == "custom-model"
    assert "base_url" not in body
    assert "custom_base_url" not in body
    assert "api_key" not in body
    # Full settings stay admin-only for non-admin keys.
    assert client.get("/v1/settings/llm", headers=user_hdr).status_code == 403


def test_llm_summary_respects_expose_model_info_off(client, runtime_state, monkeypatch):
    from packages.core.settings import get_settings

    runtime_state.update(
        {
            "active_provider": "custom",
            "custom_base_url": "https://custom.example/v1",
            "custom_api_key": "test-custom-key",
            "default_model": "custom-model",
        }
    )
    monkeypatch.setenv("EXPOSE_MODEL_INFO", "false")
    get_settings.cache_clear()
    try:
        res = client.get("/v1/settings/llm/summary", headers=HDR)
        assert res.status_code == 200
        assert res.json() == {"configured": True}
    finally:
        get_settings.cache_clear()
