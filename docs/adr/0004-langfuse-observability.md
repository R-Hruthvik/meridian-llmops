# 0004. Langfuse for OpenTelemetry-Native Observability and Cost Tracking

**Status:** Accepted (drifted) · **Date:** 2026-08-17

We selected Langfuse (Open-Source / Self-Hosted) as the primary observability, tracing, and token cost tracking platform. It integrates natively with OpenTelemetry, FastAPI, and LangGraph, offering trace visualization, user session tracking, and prompt management without vendor lock-in.

## Current Status

**Current state (verified 2026-10-13):** The optional Langfuse SDK exporter is implemented and disabled by default; export requires `LANGFUSE_ENABLED=true` and both keys. A bounded in-process tracer and per-tenant rolling metrics remain available locally and reset on restart. Langfuse is configured through environment variables and has no compose profile; the compose definition is Qdrant-only.

## Amendment (2026-12-26)

Langfuse remains optional and environment-configured (`LANGFUSE_ENABLED`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`). The compose Langfuse profile was removed (see #258/#263), so there is no compose service or profile for it. The historical decision above remains as written.
