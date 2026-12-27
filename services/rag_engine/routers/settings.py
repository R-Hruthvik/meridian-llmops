"""LLM settings router: provider config, connectivity tests, and model listing.

Split out of :mod:`services.rag_engine.routers.api`. Shared service singletons
and helpers are resolved through the aggregation module at call time via
:class:`LiveRef`, so the test suite's monkeypatches on ``routers.api`` keep
taking effect.
"""

import asyncio
import time
from typing import Any
from urllib.parse import urlparse, urlunparse

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from packages.core.errors import ProviderError
from packages.core.models import UpdateLLMSettingsRequest
from services.gateway.client import LiteLLMClient
from services.gateway.safe_http import (
    PinnedAsyncHTTPTransport as _PinnedAsyncHTTPTransport,
)
from services.rag_engine.agent.graph import build_rag_agent_graph
from services.rag_engine.deps import require_admin, require_user
from services.rag_engine.routers._state import (
    LEGACY_PROVIDER_REMOVED_MESSAGE,
    _active_services,
    _merge_preserving_saved,
    _model_fetch_get,
    _resolve_active_llm_config_with_secrets,
    _save_persisted_settings,
    _settings,
    _settings_lock,
    get_legacy_provider_removed,
    llm_client_ref,
    logger,
    masked_llm_view,
    normalize_legacy_provider,
    retriever_ref,
    runtime_llm_settings_ref,
    tracer_ref,
)

router = APIRouter()

# Resolve shared services through the aggregation module at call time so tests
# that rebind ``routers.api.<name>`` are honoured.
retriever: Any = retriever_ref
llm_client: Any = llm_client_ref
tracer: Any = tracer_ref
_runtime_llm_settings = runtime_llm_settings_ref

_SUPPORTED_PROVIDERS = {
    "openai",
    "anthropic",
    "groq",
    "openrouter",
    "deepseek",
    "ollama",
    "custom",
    "openai_compatible",
    "litellm",
}


class TestAndFetchModelsRequest(BaseModel):
    provider: str = Field(
        "openai", description="openai, anthropic, groq, openrouter, deepseek, ollama, or custom"
    )
    api_key: str | None = None
    base_url: str | None = None
    organization_id: str | None = None
    project_id: str | None = None
    model: str | None = None


def _sanitize_url(value: Any) -> Any:
    """Strip userinfo credentials from a URL for display; other values pass through."""
    if not isinstance(value, str) or not value:
        return value
    try:
        parsed = urlparse(value)
    except ValueError:
        return value
    if not parsed.username and not parsed.password:
        return value
    netloc = parsed.netloc.rsplit("@", 1)[-1]
    return urlunparse(parsed._replace(netloc=netloc))


def _model_ids_from_response(data: Any, *, field: str = "id", container: str = "data") -> list[str]:
    if not isinstance(data, dict):
        return []
    items = data.get(container)
    if not isinstance(items, list):
        return []
    ids: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        value = item.get(field)
        if isinstance(value, str) and value:
            ids.append(value)
    return ids


def _provider_reachability(
    resolved: dict[str, Any], service_status: Any
) -> dict[str, Any]:
    """Separate active-provider reachability from the LiteLLM proxy verdict.

    Settings reads never probe a provider (the llm/test endpoint does that
    live), so a non-LiteLLM active provider reports ``not_checked`` rather
    than borrowing the proxy's startup-probe result. The proxy entry comes
    from the startup service_status probe; an unprobed entry is also
    ``not_checked``.
    """
    litellm_entry: dict[str, Any] = {}
    if isinstance(service_status, dict):
        entry = service_status.get("litellm")
        if isinstance(entry, dict):
            litellm_entry = entry
    litellm_reachable: bool | None = None
    if litellm_entry.get("status") not in (None, "unknown", "not_applicable") and isinstance(
        litellm_entry.get("reachable"), bool
    ):
        litellm_reachable = litellm_entry["reachable"]

    provider = str(resolved.get("provider") or "").lower()
    if not provider:
        active_reachable: bool | None = None
        active_status = "not_configured"
    elif provider == "litellm":
        active_reachable = litellm_reachable
        active_status = (
            "not_checked"
            if litellm_reachable is None
            else ("reachable" if litellm_reachable else "unreachable")
        )
    else:
        active_reachable = None
        active_status = "not_checked"

    if provider == "litellm":
        litellm_status = (
            "not_checked"
            if litellm_reachable is None
            else ("reachable" if litellm_reachable else "unreachable")
        )
    else:
        # LiteLLM is not on the active path; don't report a stale probe as failure.
        litellm_reachable = None
        litellm_status = "not_applicable"
        detail = "LiteLLM proxy not used for the active provider."
        litellm_entry = {**litellm_entry, "status": "not_applicable", "detail": detail}

    return {
        "active_provider": provider,
        "active_provider_reachable": active_reachable,
        "active_provider_status": active_status,
        "active_provider_via_litellm_proxy": provider == "litellm",
        "litellm_proxy_reachable": litellm_reachable,
        "litellm_proxy_status": litellm_status,
        "litellm_proxy_detail": litellm_entry.get("detail"),
    }


@router.get("/v1/settings/llm")
async def get_llm_settings(request: Request, tenant_id: str = Depends(require_admin)):
    """Returns the current LLM configuration (keys never exposed).

    Reachability is reported per component: ``active_provider_*`` describes
    the provider actually in use, ``litellm_proxy_*`` describes the local
    LiteLLM proxy from the startup probe, and the two are never conflated.
    URLs are returned with any userinfo credentials stripped.
    """
    resolved = _resolve_active_llm_config_with_secrets()
    provider_names = ("openai", "anthropic", "groq", "openrouter", "deepseek", "ollama", "custom")
    provider_flags = {
        name: bool(
            getattr(_settings, f"{name}_api_key")
            or _runtime_llm_settings.get(f"{name}_api_key")
            or name == "ollama"
        )
        for name in provider_names
    }
    if resolved["provider"] in provider_flags and resolved.get("api_key"):
        provider_flags[resolved["provider"]] = True
    app_state = getattr(getattr(request, "app", None), "state", None)
    reachability = _provider_reachability(
        resolved, getattr(app_state, "service_status", None)
    )
    # Return all settings EXCEPT api keys - never expose any key information
    active_provider = str(resolved.get("provider") or "").lower()
    configured = active_provider != ""
    display_base_url = _sanitize_url(resolved.get("base_url")) if configured else None
    display_model = resolved.get("model") if configured else None
    display_custom_base_url = (
        _sanitize_url(_runtime_llm_settings.get("custom_base_url")) if configured else None
    )
    legacy_removed = get_legacy_provider_removed()

    safe_settings = {
        "active_provider": active_provider or None,
        "default_model": display_model,
        "configured": configured,
        "llm_config_warning": LEGACY_PROVIDER_REMOVED_MESSAGE if legacy_removed else None,
        "legacy_provider_removed": legacy_removed,
        "base_url": display_base_url,
        "litellm_base_url": _sanitize_url(_runtime_llm_settings.get("litellm_base_url")),
        "custom_base_url": display_custom_base_url,
        "provider_models": _runtime_llm_settings.get("provider_models"),
        "provider_available_models": _runtime_llm_settings.get("provider_available_models"),
        # Add configured status for each provider (True/False, no key info)
        "providers_configured": provider_flags,
        # Active-provider reachability, kept separate from LiteLLM proxy status.
        "active_provider_reachable": reachability["active_provider_reachable"],
        "active_provider_status": reachability["active_provider_status"],
        "active_provider_via_litellm_proxy": reachability[
            "active_provider_via_litellm_proxy"
        ],
        "litellm_proxy_reachable": reachability["litellm_proxy_reachable"],
        "litellm_proxy_status": reachability["litellm_proxy_status"],
        "provider_status": reachability,
    }
    return safe_settings


@router.get("/v1/settings/llm/summary")
async def get_llm_summary(tenant_id: str = Depends(require_user)):
    """Non-sensitive serving-model summary for any authenticated user.

    Deliberately separate from the admin-only full settings view: carries
    only configured/provider/model visibility (already exposed per-answer
    as serving_provider/serving_model), never URLs, keys, or provider lists.
    ``EXPOSE_MODEL_INFO=false`` downgrades to ``{"configured": ...}`` only.
    """
    resolved = _resolve_active_llm_config_with_secrets()
    provider = str(resolved.get("provider") or "").lower()
    summary: dict[str, Any] = {"configured": provider != ""}
    if _settings.expose_model_info:
        summary["provider"] = provider or None
        summary["model"] = resolved.get("model") if provider else None
        summary["pinned_by_env"] = bool(_settings.provider or _settings.model)
    return summary


@router.get("/v1/settings/providers")
async def get_providers_status(tenant_id: str = Depends(require_admin)):
    """Returns status and details for all configured and supported LLM providers."""
    active_config = _resolve_active_llm_config_with_secrets()
    active = str(active_config.get("provider") or "").lower()
    provider_configured = {
        name: bool(
            getattr(_settings, f"{name}_api_key")
            or _runtime_llm_settings.get(f"{name}_api_key")
            or name == "ollama"
        )
        for name in ("openai", "anthropic", "groq", "openrouter", "deepseek", "ollama", "custom")
    }
    if active in provider_configured and active_config.get("api_key"):
        provider_configured[active] = True
    provider_urls = {
        "openai": _runtime_llm_settings.get("openai_base_url") or "https://api.openai.com/v1",
        "anthropic": _runtime_llm_settings.get("anthropic_base_url") or "https://api.anthropic.com",
        "groq": _runtime_llm_settings.get("groq_base_url") or "https://api.groq.com/openai/v1",
        "openrouter": _runtime_llm_settings.get("openrouter_base_url")
        or "https://openrouter.ai/api/v1",
        "deepseek": _runtime_llm_settings.get("deepseek_base_url") or "https://api.deepseek.com/v1",
        "ollama": _runtime_llm_settings.get("ollama_base_url") or "http://localhost:11434/v1",
        "custom": _runtime_llm_settings.get("custom_base_url") or "",
    }
    if active in provider_urls:
        provider_urls[active] = active_config["base_url"]
    provider_urls = {name: _sanitize_url(url) for name, url in provider_urls.items()}
    prov_models = _runtime_llm_settings.get("provider_models", {})

    providers_info = [
        {
            "id": "openai",
            "name": "OpenAI",
            "description": "GPT-4o, GPT-4o-mini, o1, o3-mini",
            "configured": provider_configured["openai"],
            "is_active": active == "openai",
            "base_url": provider_urls["openai"],
            "current_model": active_config["model"]
            if active == "openai"
            else prov_models.get("openai", "gpt-4o-mini"),
            "models": ["gpt-4o-mini", "gpt-4o", "o3-mini", "o1"],
            "type": "cloud",
        },
        {
            "id": "anthropic",
            "name": "Anthropic",
            "description": "Claude 3.7 Sonnet, Claude 3.5 Sonnet & Haiku",
            "configured": provider_configured["anthropic"],
            "is_active": active == "anthropic",
            "base_url": provider_urls["anthropic"],
            "current_model": active_config["model"]
            if active == "anthropic"
            else prov_models.get("anthropic", "claude-3-5-sonnet-20241022"),
            "models": [
                "claude-3-7-sonnet-20250219",
                "claude-3-5-sonnet-20241022",
                "claude-3-5-haiku-20241022",
            ],
            "type": "cloud",
        },
        {
            "id": "groq",
            "name": "Groq Cloud",
            "description": "Ultra-fast LPU inference (Llama 3.3, Mixtral)",
            "configured": provider_configured["groq"],
            "is_active": active == "groq",
            "base_url": provider_urls["groq"],
            "current_model": active_config["model"]
            if active == "groq"
            else prov_models.get("groq", "llama-3.3-70b-versatile"),
            "models": ["llama-3.3-70b-versatile", "llama-3.1-8b-instant", "mixtral-8x7b-32768"],
            "type": "cloud",
        },
        {
            "id": "openrouter",
            "name": "OpenRouter",
            "description": "Unified routing across 200+ models",
            "configured": provider_configured["openrouter"],
            "is_active": active == "openrouter",
            "base_url": provider_urls["openrouter"],
            "current_model": active_config["model"]
            if active == "openrouter"
            else prov_models.get("openrouter", "meta-llama/llama-3.3-70b-instruct"),
            "models": [
                "meta-llama/llama-3.3-70b-instruct",
                "openai/gpt-4o",
                "anthropic/claude-3.5-sonnet",
                "deepseek/deepseek-chat",
            ],
            "type": "cloud",
        },
        {
            "id": "deepseek",
            "name": "DeepSeek",
            "description": "DeepSeek-V3 & DeepSeek-R1 reasoning models",
            "configured": provider_configured["deepseek"],
            "is_active": active == "deepseek",
            "base_url": provider_urls["deepseek"],
            "current_model": active_config["model"]
            if active == "deepseek"
            else prov_models.get("deepseek", "deepseek-chat"),
            "models": ["deepseek-chat", "deepseek-reasoner"],
            "type": "cloud",
        },
        {
            "id": "ollama",
            "name": "Local Ollama",
            "description": "Local offline model execution via Ollama daemon",
            "configured": provider_configured["ollama"],
            "is_active": active == "ollama",
            "base_url": provider_urls["ollama"],
            "current_model": active_config["model"]
            if active == "ollama"
            else prov_models.get("ollama", "llama3"),
            "models": ["llama3:latest", "mistral:latest", "qwen2.5:latest"],
            "type": "local",
        },
        {
            "id": "custom",
            "name": "Custom OpenAI-Compatible / Local vLLM",
            "description": "Custom API endpoint (vLLM, LMStudio, TGI, SGLang)",
            "configured": bool(
                provider_configured["custom"]
                or (active == "custom" and active_config.get("base_url"))
            ),
            "is_active": active in ["custom", "openai_compatible"],
            "base_url": provider_urls["custom"],
            "current_model": active_config["model"]
            if active == "custom"
            else prov_models.get("custom", "llama-3.3-70b-versatile"),
            "models": ["llama-3.3-70b-versatile", "deepseek-chat", "gpt-4o-mini"],
            "type": "custom",
        },
    ]

    return {
        "active_provider": active,
        "providers": providers_info,
    }


@router.post("/v1/settings/llm")
async def update_llm_settings(
    payload: UpdateLLMSettingsRequest,
    request: Request,
    tenant_id: str = Depends(require_admin),
):
    """Updates runtime LLM API keys and default model and persists to disk safely."""
    updates = payload.model_dump(exclude_none=True)
    submitted_provider = updates.pop("provider", None)
    submitted_model = updates.pop("model", None)

    old_client = None
    async with _settings_lock:
        normalize_legacy_provider()
        if submitted_provider is not None:
            candidate = str(submitted_provider).lower()
            if candidate not in _SUPPORTED_PROVIDERS:
                raise HTTPException(status_code=400, detail=f"Unsupported provider: {candidate}")
            submitted_provider = candidate
        if "active_provider" in updates and updates.get("active_provider") is not None:
            candidate = str(updates["active_provider"]).lower()
            if candidate not in _SUPPORTED_PROVIDERS:
                raise HTTPException(
                    status_code=400, detail=f"Unsupported active_provider: {candidate}"
                )
        old_active = str(_runtime_llm_settings.get("active_provider", "openai")).lower()
        selected_provider = str(
            submitted_provider
            or updates.get("active_provider")
            or old_active
        ).lower()
        if updates.get("api_key") is not None:
            updates[f"{selected_provider}_api_key"] = updates["api_key"]
        if updates.get("base_url") is not None:
            updates[f"{selected_provider}_base_url"] = updates["base_url"]
        # Never persist or return the submitted key under the generic ``api_key`` key.
        updates.pop("api_key", None)
        updates.pop("base_url", None)
        merged = _merge_preserving_saved(dict(_runtime_llm_settings), updates)
        # Drop any legacy generic key that may have leaked into runtime settings.
        merged.pop("api_key", None)
        _runtime_llm_settings.clear()
        _runtime_llm_settings.update(merged)

        active_provider = str(_runtime_llm_settings.get("active_provider", "openai")).lower()
        provider_models = _runtime_llm_settings.setdefault("provider_models", {})
        if not isinstance(provider_models, dict):
            provider_models = {}
            _runtime_llm_settings["provider_models"] = provider_models
        if submitted_model is not None:
            provider_models[selected_provider] = submitted_model
            if selected_provider == active_provider:
                _runtime_llm_settings["default_model"] = submitted_model
        if updates.get("default_model") is not None and active_provider:
            provider_models[active_provider] = updates["default_model"]
        # Normalize provider_models keys to supported providers (lowercase).
        pm = _runtime_llm_settings.get("provider_models")
        if isinstance(pm, dict):
            _runtime_llm_settings["provider_models"] = {
                str(k).lower(): v for k, v in pm.items() if str(k).lower() in _SUPPORTED_PROVIDERS
            }
        if active_provider != old_active:
            saved_active_model = _runtime_llm_settings["provider_models"].get(active_provider)
            # Resolver prefers default_model, so a stale model from the old provider
            # would otherwise be sent to the new one. None falls back to its default.
            _runtime_llm_settings["default_model"] = saved_active_model or None

        await asyncio.to_thread(_save_persisted_settings, dict(_runtime_llm_settings))

        new_llm_client = LiteLLMClient(
            allow_private_provider_urls=_settings.allow_private_provider_urls
        )
        new_agent_graph = build_rag_agent_graph(
            retriever=retriever,
            llm_client=new_llm_client,
            llm_config_getter=_resolve_active_llm_config_with_secrets,
            min_dense_score=_settings.min_dense_score,
            debug_log_prompts=_settings.debug_log_prompts,
            verify_mode=_settings.verify_mode,
            tracer=tracer,
        )

        app_state = getattr(getattr(request, "app", None), "state", None)
        old_client = getattr(app_state, "llm_client", None)
        if app_state is not None:
            app_state.llm_client = new_llm_client
            app_state.agent_graph = new_agent_graph
            app_state.runtime_llm_settings = dict(_runtime_llm_settings)

        active = _active_services.get()
        if active is not None:
            active["llm_client"] = new_llm_client
            active["agent_graph"] = new_agent_graph
            if app_state is not None:
                active["runtime_llm_settings"] = app_state.runtime_llm_settings
        # Invalidate cached default services so stale clients are not reused.
        try:
            import services.rag_engine.routers.api as _api

            _api.llm_client = new_llm_client  # type: ignore[assignment]
            _api._default_service_cache = None
        except (ImportError, RuntimeError):
            pass

        if old_client is not None and old_client is not new_llm_client:
            close = getattr(old_client, "close", None)
            if callable(close):
                try:
                    await close()
                except Exception:  # noqa: BLE001 - close failures must not fail the settings update
                    logger.warning("Failed to close previous LLM client during settings update.", exc_info=True)

    return masked_llm_view(dict(_runtime_llm_settings))


@router.post("/v1/settings/llm/test-and-fetch-models")
async def test_and_fetch_models(
    req: TestAndFetchModelsRequest,
    tenant_id: str = Depends(require_admin),
):
    """Tests LLM provider API key and dynamically fetches available models from the provider."""
    start_time = time.time()
    models: list[str] = []
    status_msg = ""
    is_success = False

    provider = req.provider.lower()
    if provider not in _SUPPORTED_PROVIDERS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported provider: {provider}. Configure a real LLM provider.",
        )
    api_key = req.api_key or ""
    base_url = req.base_url or ""
    org_id = req.organization_id or ""
    proj_id = req.project_id or ""

    if not api_key and provider != "ollama":
        return {
            "status": "error",
            "success": False,
            "provider": provider,
            "message": "Missing API Key. Please enter an API key for the selected provider.",
            "latency_ms": 0.0,
            "models": [],
        }

    try:
        transport = _PinnedAsyncHTTPTransport()
        async with httpx.AsyncClient(
            timeout=10.0,
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        ) as client:
            if provider == "openai":
                url = (
                    base_url.rstrip("/") if base_url else "https://api.openai.com/v1"
                ) + "/models"
                headers = {"Authorization": f"Bearer {api_key}"}
                if org_id:
                    headers["OpenAI-Organization"] = org_id
                if proj_id:
                    headers["OpenAI-Project"] = proj_id

                resp = await _model_fetch_get(client, transport, provider, url, headers)
                if resp.status_code == 200:
                    data = resp.json()
                    all_ids = _model_ids_from_response(data)
                    models = sorted(
                        [
                            m
                            for m in all_ids
                            if any(p in m for p in ["gpt", "o1", "o3", "text-embedding", "chatgpt"])
                        ]
                    )
                    status_msg = (
                        f"Successfully authenticated with OpenAI! Fetched {len(models)} models."
                    )
                    is_success = True
                elif resp.status_code == 401:
                    status_msg = "Authentication Failed (HTTP 401): The provided OpenAI API key is invalid or expired."
                elif resp.status_code == 403:
                    status_msg = "Access Denied (HTTP 403): Check Organization/Project permissions for this key."
                else:
                    status_msg = f"OpenAI error (HTTP {resp.status_code})."

            elif provider == "anthropic":
                anthro_base = base_url.rstrip("/") if base_url else "https://api.anthropic.com"
                url = anthro_base + ("/models" if anthro_base.endswith("/v1") else "/v1/models")
                headers = {
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                }
                resp = await _model_fetch_get(client, transport, provider, url, headers)
                if resp.status_code == 200:
                    data = resp.json()
                    models = _model_ids_from_response(data)
                    status_msg = (
                        f"Successfully authenticated with Anthropic! Fetched {len(models)} models."
                    )
                    is_success = True
                elif resp.status_code == 401:
                    status_msg = "Authentication Failed (HTTP 401): The provided Anthropic API key is invalid."
                elif resp.status_code == 404:
                    status_msg = "Anthropic models endpoint not found (HTTP 404). Key was not verified."
                    is_success = False
                else:
                    status_msg = f"Anthropic error (HTTP {resp.status_code})."

            elif provider == "groq":
                url = (
                    base_url.rstrip("/") if base_url else "https://api.groq.com/openai/v1"
                ) + "/models"
                headers = {"Authorization": f"Bearer {api_key}"}
                resp = await _model_fetch_get(client, transport, provider, url, headers)
                if resp.status_code == 200:
                    data = resp.json()
                    models = _model_ids_from_response(data)
                    status_msg = (
                        f"Successfully authenticated with Groq Cloud! Fetched {len(models)} models."
                    )
                    is_success = True
                elif resp.status_code == 401:
                    status_msg = "Authentication Failed (HTTP 401): The Groq API key is invalid."
                else:
                    status_msg = f"Groq error (HTTP {resp.status_code})."

            elif provider == "openrouter":
                url = (
                    base_url.rstrip("/") if base_url else "https://openrouter.ai/api/v1"
                ) + "/models"
                headers = {"Authorization": f"Bearer {api_key}"}
                resp = await _model_fetch_get(client, transport, provider, url, headers)
                if resp.status_code == 200:
                    data = resp.json()
                    models = _model_ids_from_response(data)
                    status_msg = (
                        f"Successfully authenticated with OpenRouter! Fetched {len(models)} models."
                    )
                    is_success = True
                elif resp.status_code == 401:
                    status_msg = (
                        "Authentication Failed (HTTP 401): The OpenRouter API key is invalid."
                    )
                else:
                    status_msg = f"OpenRouter error (HTTP {resp.status_code})."

            elif provider == "deepseek":
                url = (
                    base_url.rstrip("/") if base_url else "https://api.deepseek.com/v1"
                ) + "/models"
                headers = {"Authorization": f"Bearer {api_key}"}
                resp = await _model_fetch_get(client, transport, provider, url, headers)
                if resp.status_code == 200:
                    data = resp.json()
                    models = _model_ids_from_response(data)
                    status_msg = (
                        f"Successfully authenticated with DeepSeek! Fetched {len(models)} models."
                    )
                    is_success = True
                elif resp.status_code == 401:
                    status_msg = (
                        "Authentication Failed (HTTP 401): The DeepSeek API key is invalid."
                    )
                else:
                    status_msg = f"DeepSeek error (HTTP {resp.status_code})."

            elif provider in ["ollama"]:
                target_url = (
                    base_url.rstrip("/") if base_url else "http://localhost:11434"
                ) + "/api/tags"
                resp = await _model_fetch_get(client, transport, provider, target_url)
                if resp.status_code == 200:
                    data = resp.json()
                    models = _model_ids_from_response(data, field="name", container="models")
                    status_msg = f"Successfully connected to local Ollama! Found {len(models)} installed models."
                    is_success = True
                else:
                    status_msg = (
                        f"Ollama connection error (HTTP {resp.status_code}). Is Ollama running?"
                    )

            elif provider in ["custom", "openai_compatible"]:
                target_url = (
                    base_url.rstrip("/") if base_url else "http://localhost:8000/v1"
                ) + "/models"
                headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
                resp = await _model_fetch_get(client, transport, provider, target_url, headers)
                if resp.status_code == 200:
                    data = resp.json()
                    models = _model_ids_from_response(data)
                    status_msg = (
                        f"Successfully connected to custom endpoint! Fetched {len(models)} models."
                    )
                    is_success = True
                elif resp.status_code == 401:
                    status_msg = (
                        "Authentication Failed (HTTP 401): Invalid API key for custom endpoint."
                    )
                else:
                    status_msg = f"Endpoint error (HTTP {resp.status_code})."

    except (httpx.HTTPError, httpx.RequestError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        logger.warning("Provider model fetch failed for %s: %s", provider, exc)
        status_msg = f"Connection Failed: Could not reach {provider} endpoint."
        is_success = False

    elapsed_ms = (time.time() - start_time) * 1000

    return {
        "status": "success" if is_success else "error",
        "success": is_success,
        "provider": provider,
        "message": status_msg,
        "latency_ms": elapsed_ms,
        "models": models,
        "listing_only": True,
    }


@router.post("/v1/settings/test")
@router.post("/v1/settings/llm/test")
async def test_llm_connection(tenant_id: str = Depends(require_admin)):
    """Runs a one-token generation to verify active provider credentials and endpoint."""
    start = time.time()
    config = _resolve_active_llm_config_with_secrets()
    provider = config["provider"]
    model = config["model"]
    try:
        await llm_client.chat_completion(
            messages=[{"role": "user", "content": "Reply with OK."}],
            model=model,
            max_tokens=256,
            temperature=0,
            provider=provider,
            api_key=config["api_key"],
            base_url=config["base_url"],
        )
        is_success = True
        status_msg = f"Successfully generated a test token with {model} via {provider}"
    except ProviderError as e:
        is_success = False
        status_msg = e.message
    except Exception as e:  # noqa: BLE001
        is_success = False
        status_msg = f"Connection failed: {e}"

    latency = (time.time() - start) * 1000
    return {
        "status": "success" if is_success else "error",
        "message": status_msg,
        "latency_ms": latency,
    }
