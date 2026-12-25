"""Lane 1 regressions: ops truth, DB redaction, mock parity, config isolation."""

import json

import pytest
from fastapi.testclient import TestClient

from services.rag_engine.app import app

ADMIN = {"X-API-Key": "meridian-test-admin-key-2026"}


def test_index_status_redacts_sqlite_path_and_reports_embedded_qdrant():
    """Index status must not leak raw filesystem paths and must name embedded qdrant."""
    client = TestClient(app)

    res = client.get("/v1/index/status", headers=ADMIN)
    assert res.status_code == 200
    body = res.json()

    # DB endpoint is redacted (no raw filesystem path / no credentials).
    relational_endpoint = body["backends"]["relational"]["endpoint"]
    assert relational_endpoint == "sqlite (local)"
    assert "sqlite+aiosqlite:///" not in relational_endpoint
    assert "/tmp/" not in relational_endpoint
    assert "verified_rag.db" not in relational_endpoint

    # Embedded qdrant_local is reported honestly.
    vector_backend = body["backends"]["vector"]
    assert vector_backend["endpoint"] == "embedded (qdrant_local)"
    assert body["storage"]["vector_backend"] == "qdrant_local"



def test_check_docker_services_qdrant_local_and_mock_litellm_not_applicable(monkeypatch):
    from packages.core.settings import Settings
    from services.rag_engine.routers.api import _check_docker_services

    settings = Settings(vector_backend="qdrant_local")
    status = _check_docker_services(settings=settings, active_provider="openai")

    qdrant = status["qdrant"]
    assert qdrant["endpoint"] == "embedded (qdrant_local)"
    assert qdrant["reachable"] is True
    assert qdrant["status"] == "reachable"

    litellm = status["litellm"]
    assert litellm["status"] == "not_applicable"
    assert litellm["reachable"] is False
    assert "not used" in litellm.get("detail", "").lower()


def test_check_docker_services_probes_litellm_only_when_active(monkeypatch):
    from packages.core.settings import Settings
    from services.rag_engine.routers.api import _check_docker_services

    calls = []

    def fake_probe(url, timeout=2.0):
        calls.append(url)
        return False

    monkeypatch.setattr("services.rag_engine.routers.api._probe_http", fake_probe)
    settings = Settings(vector_backend="qdrant_local")
    status = _check_docker_services(settings=settings, active_provider="litellm")

    # Qdrant local must not be HTTP-probed; litellm must be probed.
    assert not any("6333" in c for c in calls)
    assert any("4000" in c for c in calls)
    assert status["litellm"]["status"] == "degraded"
    assert status["litellm"]["reachable"] is False


def test_settings_llm_unconfigured_is_honest(runtime_client_and_state):
    client, runtime_state = runtime_client_and_state
    runtime_state.update(
        {
            "active_provider": None,
            "default_model": None,
            "custom_base_url": "http://localhost:3010/v1",  # stale leak
        }
    )

    res = client.get("/v1/settings/llm", headers=ADMIN)
    assert res.status_code == 200
    body = res.json()

    assert body["configured"] is False
    assert body["active_provider"] is None
    assert body["default_model"] is None
    assert body["base_url"] is None
    assert body["active_provider_status"] == "not_configured"
    assert body["active_provider_reachable"] is None

    # LiteLLM is not on the path when no provider is active.
    assert body["litellm_proxy_status"] == "not_applicable"
    assert body["litellm_proxy_reachable"] is None
    assert "localhost:3010" not in json.dumps(body)


def test_legacy_mock_settings_are_ignored_without_crash(runtime_client_and_state, monkeypatch, tmp_path):
    from services.rag_engine.routers import _state

    storage = tmp_path / "storage"
    storage.mkdir()
    (storage / ".meridian_settings.json").write_text(
        json.dumps(
            {
                "active_provider": "mock",
                "default_model": "deterministic-mock-v1",
                "provider_models": {"mock": "deterministic-mock-v1", "openai": "gpt-4o-mini"},
                "custom_base_url": "http://localhost:3010/v1",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MERIDIAN_STORAGE_ROOT", str(storage))
    loaded = _state._load_persisted_settings()

    client, runtime_state = runtime_client_and_state
    runtime_state.clear()
    runtime_state.update(loaded)
    res = client.get("/v1/settings/llm", headers=ADMIN)
    assert res.status_code == 200
    body = res.json()
    assert body["configured"] is False
    assert body["active_provider"] is None
    assert body["default_model"] is None
    assert body["legacy_provider_removed"] == "mock"
    assert body["llm_config_warning"] == _state.LEGACY_PROVIDER_REMOVED_MESSAGE
    assert "localhost:3010" not in json.dumps(body)


@pytest.fixture()
def runtime_client_and_state(monkeypatch):
    from services.rag_engine import app as rag_app

    snapshot = dict(rag_app._runtime_llm_settings)
    monkeypatch.setattr(
        rag_app.app.state,
        "service_status",
        {
            "litellm": {
                "status": "degraded",
                "reachable": False,
                "endpoint": "http://localhost:4000/health",
                "detail": "stale probe",
            }
        },
    )
    yield TestClient(rag_app.app), rag_app._runtime_llm_settings
    rag_app._runtime_llm_settings.clear()
    rag_app._runtime_llm_settings.update(snapshot)


def test_settings_file_scoped_under_meridian_storage_root(monkeypatch, tmp_path):
    """Isolated runs must not read/mutate repo-root settings/secrets."""
    from services.rag_engine.routers import _state

    storage_root = tmp_path / "isolated-storage"
    monkeypatch.setenv("MERIDIAN_STORAGE_ROOT", str(storage_root))
    # Simulate non-testing resolution path by ensuring function reads override.
    settings_file = _state._get_settings_file()
    secrets_file = _state._get_secrets_file()

    assert settings_file == storage_root / ".meridian_settings.json"
    assert secrets_file == storage_root / "secrets.json"
    # Paths are isolated under the storage root (repo-root settings not targeted).
    assert storage_root in settings_file.parents
    assert storage_root in secrets_file.parents

def test_redact_database_url_helper():
    from services.rag_engine.index_inspector import _redact_database_url

    assert _redact_database_url("sqlite+aiosqlite:////tmp/secret.db") == "sqlite (local)"
    assert _redact_database_url("sqlite+aiosqlite:///./verified_rag.db") == "sqlite (local)"
    assert (
        _redact_database_url("postgresql+psycopg://user:pass@db.example.com:5432/meridian")
        == "postgresql+psycopg://db.example.com:5432/meridian"
    )
    assert _redact_database_url("postgresql://db.internal/mydb") == "postgresql://db.internal/mydb"

