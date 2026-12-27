"""API-key authentication and per-key token-bucket rate limiting."""

import asyncio
import hashlib
import hmac
import json
import logging
import math
import os
import threading
import time
from dataclasses import dataclass
from typing import Any

from fastapi import Header, HTTPException, Request, status

from packages.core.config import get_settings

logger = logging.getLogger(__name__)

# Rate-limit identifiers are SHA-256 digests so the in-memory state never stores keys.
_rate_limits: dict[str, tuple[float, float]] = {}
_rate_lock = asyncio.Lock()
_RATE_LIMIT_TTL = 300.0
_DEVELOPMENT_DEFAULT_KEYS = frozenset(
    {
        "dev-key-change-me",
        "meridian-test-secret-key-2026",
        "sk-litellm-master-key",
        "changeme",
    }
)

# Process-local cache for resolved auth configuration. Rate-limit state is separate
# and is deliberately not cleared when this cache is invalidated.
_CONFIGURED_KEYS_TTL = 300.0
_configured_keys_cache: dict[str, "AuthIdentity"] | None = None
_configured_keys_cache_signature: tuple[Any, ...] | None = None
_configured_keys_cache_created_at: float = 0.0
_configured_keys_cache_lock = threading.Lock()


@dataclass(frozen=True)
class AuthIdentity:
    tenant_id: str
    role: str
    key_id: str


def _secret_value(settings: Any, attribute: str) -> str:
    value = getattr(settings, attribute, "")
    getter = getattr(value, "get_secret_value", None)
    if callable(getter):
        try:
            return str(getter())
        except Exception:  # noqa: BLE001 - defensive: a secret getter must never break auth setup  # pragma: no cover - defensive
            return str(value)
    return "" if value is None else str(value)


def _configured_keys_signature(settings: Any) -> tuple[Any, ...]:
    return (
        id(settings),
        getattr(settings, "app_env", None),
        _secret_value(settings, "api_keys"),
        _secret_value(settings, "admin_api_key"),
        _secret_value(settings, "api_key_secret"),
        os.environ.get("API_KEYS"),
        os.environ.get("ADMIN_API_KEY"),
        os.environ.get("API_KEY_SECRET"),
        os.environ.get("APP_ENV"),
    )


def _build_configured_keys(settings: Any) -> dict[str, "AuthIdentity"]:
    raw_keys = os.environ.get("API_KEYS") or _secret_value(settings, "api_keys")
    configured: dict[str, AuthIdentity] = {}
    if raw_keys:
        try:
            entries = json.loads(raw_keys)
        except json.JSONDecodeError as error:
            raise RuntimeError(
                "API_KEYS must be a JSON object mapping keys to tenant and role"
            ) from error
        if not isinstance(entries, dict):
            raise RuntimeError("API_KEYS must be a JSON object mapping keys to tenant and role")
        for api_key, attributes in entries.items():
            if not isinstance(api_key, str) or not api_key or not isinstance(attributes, dict):
                raise RuntimeError("Each API_KEYS entry must map a non-empty key to an object")
            tenant_id, role = attributes.get("tenant"), attributes.get("role")
            if not isinstance(tenant_id, str) or not tenant_id or role not in {"user", "admin"}:
                raise RuntimeError(
                    "Each API_KEYS entry requires a tenant and a role of 'user' or 'admin'"
                )
            configured[api_key] = AuthIdentity(
                tenant_id, role, hashlib.sha256(api_key.encode()).hexdigest()
            )

    # Compatibility for existing local launch and test environments. Production uses API_KEYS.
    # Keep the legacy user key available even when only an admin key is configured.
    has_user_key = any(identity.role == "user" for identity in configured.values())
    app_env = getattr(settings, "app_env", "")
    if not has_user_key and app_env in {"development", "testing"}:
        legacy_key = os.environ.get("API_KEY_SECRET", "")
        if not legacy_key:
            legacy_key = _secret_value(settings, "api_key_secret")
        if legacy_key:
            configured[legacy_key] = AuthIdentity(
                "default", "user", hashlib.sha256(legacy_key.encode()).hexdigest()
            )

    admin_key = os.environ.get("ADMIN_API_KEY") or _secret_value(settings, "admin_api_key")
    if admin_key:
        existing = next(
            (
                identity
                for key, identity in configured.items()
                if hmac.compare_digest(key.encode("utf-8"), admin_key.encode("utf-8"))
            ),
            None,
        )
        configured[admin_key] = AuthIdentity(
            existing.tenant_id if existing else "admin",
            "admin",
            hashlib.sha256(admin_key.encode()).hexdigest(),
        )
    return configured


def _configured_keys() -> dict[str, AuthIdentity]:
    global \
        _configured_keys_cache, \
        _configured_keys_cache_signature, \
        _configured_keys_cache_created_at

    settings = get_settings()
    signature = _configured_keys_signature(settings)
    now = time.time()

    with _configured_keys_cache_lock:
        if (
            _configured_keys_cache is not None
            and _configured_keys_cache_signature == signature
            and (now - _configured_keys_cache_created_at) < _CONFIGURED_KEYS_TTL
        ):
            return _configured_keys_cache

    configured = _build_configured_keys(settings)

    with _configured_keys_cache_lock:
        # Re-check under lock to avoid clobbering a newer cache entry.
        if (
            _configured_keys_cache is not None
            and _configured_keys_cache_signature == signature
            and (time.time() - _configured_keys_cache_created_at) < _CONFIGURED_KEYS_TTL
        ):
            return _configured_keys_cache
        _configured_keys_cache = configured
        _configured_keys_cache_signature = signature
        _configured_keys_cache_created_at = time.time()
    return configured


def clear_configured_keys_cache() -> None:
    global \
        _configured_keys_cache, \
        _configured_keys_cache_signature, \
        _configured_keys_cache_created_at
    with _configured_keys_cache_lock:
        _configured_keys_cache = None
        _configured_keys_cache_signature = None
        _configured_keys_cache_created_at = 0.0


def validate_auth_configuration() -> None:
    """Fail startup for missing/malformed auth configuration in every environment."""
    keys = _configured_keys()
    settings = get_settings()
    if not keys:
        raise RuntimeError(
            "API key authentication is not configured; set API_KEYS, ADMIN_API_KEY, or API_KEY_SECRET"
        )
    if settings.app_env != "production":
        return
    raw_keys = os.environ.get("API_KEYS") or settings.api_keys.get_secret_value()
    configured_raw = list(json.loads(raw_keys or "{}").keys())
    admin_key = os.environ.get("ADMIN_API_KEY") or settings.admin_api_key.get_secret_value()
    if not configured_raw and not admin_key:
        raise RuntimeError("production requires API_KEYS and ADMIN_API_KEY")
    if not admin_key and not any(identity.role == "admin" for identity in keys.values()):
        raise RuntimeError("production requires ADMIN_API_KEY or an admin role in API_KEYS")
    if any(
        key.strip().lower() in _DEVELOPMENT_DEFAULT_KEYS
        for key in [*configured_raw, admin_key]
        if key
    ):
        raise RuntimeError("production API keys must not use a known development default")


def _authenticate(api_key: str | None, tenant_header: str | None) -> AuthIdentity:
    if not api_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API key header 'X-API-Key'",
        )
    identity = None
    for candidate, candidate_identity in _configured_keys().items():
        if hmac.compare_digest(api_key.encode("utf-8"), candidate.encode("utf-8")):
            identity = candidate_identity
    if identity is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API key header 'X-API-Key'",
        )
    if tenant_header is not None and tenant_header != identity.tenant_id:
        logger.warning(
            "Ignoring mismatched X-Tenant-Id for authenticated tenant %s", identity.tenant_id
        )
    return identity


_INGEST_PATHS = frozenset({"/v1/ingest", "/v1/documents", "/v1/documents/seed-samples"})


def _rate_bucket(request: Request | None) -> str:
    if request is not None and request.method == "POST" and request.url.path in _INGEST_PATHS:
        return "ingest"
    return "default"


async def _apply_rate_limit(identity: AuthIdentity, request: Request | None = None) -> None:
    settings = get_settings()
    bucket = _rate_bucket(request)
    capacity_value = (
        settings.ingest_rate_limit_per_minute
        if bucket == "ingest"
        else settings.rate_limit_per_minute
    )
    capacity = float(capacity_value)
    refill_rate = capacity / 60.0
    key = f"{identity.key_id}:{bucket}"
    now = time.time()
    async with _rate_lock:
        stale_keys = [k for k, (_, ts) in _rate_limits.items() if now - ts > _RATE_LIMIT_TTL]
        for stale in stale_keys:
            del _rate_limits[stale]
        tokens, last_time = _rate_limits.get(key, (capacity, now))
        tokens = min(capacity, tokens + (now - last_time) * refill_rate)
        if tokens < 1.0:
            _rate_limits[key] = (tokens, now)
            retry_after = max(1, math.ceil((1.0 - tokens) / refill_rate)) if refill_rate else 60
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Rate limit exceeded. Max {capacity_value} req/min.",
                headers={"Retry-After": str(retry_after)},
            )
        _rate_limits[key] = (tokens - 1.0, now)


async def require_user(
    x_api_key: str | None = Header(None, alias="X-API-Key"),
    x_tenant_id: str | None = Header(None, alias="X-Tenant-Id"),
    *,
    request: Request,
) -> str:
    """Authenticate any configured API key and return its server-assigned tenant."""
    identity = _authenticate(x_api_key, x_tenant_id)
    await _apply_rate_limit(identity, request)
    return identity.tenant_id


async def require_admin(
    x_api_key: str | None = Header(None, alias="X-API-Key"),
    x_tenant_id: str | None = Header(None, alias="X-Tenant-Id"),
    *,
    request: Request,
) -> str:
    """Authenticate an admin key and return its server-assigned tenant."""
    identity = _authenticate(x_api_key, x_tenant_id)
    if identity.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin role required")
    await _apply_rate_limit(identity, request)
    return identity.tenant_id


# Existing gateway integrations import this name; it now has the secure user semantics.
verify_api_key = require_user


# Compatibility aliases for cache invalidation helpers.
_invalidate_configured_keys_cache = clear_configured_keys_cache
_clear_configured_keys_cache = clear_configured_keys_cache
_reset_configured_keys_cache = clear_configured_keys_cache
invalidate_configured_keys_cache = clear_configured_keys_cache


def _attach_cache_helpers() -> None:
    def cache_clear() -> None:
        clear_configured_keys_cache()

    _configured_keys.cache_clear = cache_clear  # type: ignore[attr-defined]
    _configured_keys.cache_info = lambda: None  # type: ignore[attr-defined]


_attach_cache_helpers()

# Convenience aliases for cached access.
get_configured_keys = _configured_keys
_configured_keys_cached = _configured_keys
_get_configured_keys = _configured_keys
