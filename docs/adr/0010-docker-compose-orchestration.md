# 0010. Unified Docker Compose Environment for Local Dev and CI

**Status:** Accepted (drifted) · **Date:** 2026-08-17

We chose Docker Compose as the standard orchestration definition for local development and CI test runners. A single `docker-compose.yml` launches and health-checks Qdrant, Neo4j, LiteLLM Proxy, Langfuse, and the FastAPI application services.

## Current Status

**Current state (verified 2026-12-27):** `docker compose up -d` starts Qdrant only. All optional profiles were removed; the app runs directly via `start.sh`, which also builds/serves the web UI. Compose configuration is in `docker-compose.yml`.

## Amendment (2026-12-26)

The compose definition is now Qdrant-only (`qdrant/qdrant:v1.11.3`). The app, Neo4j, LiteLLM, and Langfuse profiles have been removed (superseded by #258 and #263). The historical decision above remains as written; the app runs directly via `start.sh` and optional services are configured through environment variables rather than compose profiles.
