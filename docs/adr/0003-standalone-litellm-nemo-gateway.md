# 0003. Standalone LiteLLM Proxy and In-Process Guardrails

**Status:** Accepted (drifted) · **Date:** 2026-08-17

The deployment runs LiteLLM Proxy as a standalone service. Guardrail checks run in the FastAPI application as rule-based regular expressions for known injection and prohibited phrase patterns, plus PII masking. They are not an independent service or a complete security perimeter.

## Current Status

**Current state (verified 2026-12-27):** There is no standalone LiteLLM Proxy service or Compose profile. Compose is Qdrant-only; the application calls configured providers directly through `services/gateway/client.py`. Guardrails are in-process rule checks; no NeMo Guardrails or Colang runtime is present.
