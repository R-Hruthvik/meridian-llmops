# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.4.2-stable] - 2026-12-27

### Fixed

- Hardened provider/client lifecycle: settings reload replaces live clients safely, streaming metadata is per-call, and non-idempotent completion retries are bounded.
- Sanitized provider/base-URL and error surfaces; SSE error paths emit a terminal error frame.
- Ingestion/storage hardening: atomic manifest/storage writes, locked in-memory indexes, bounded PDF/DOCX parsing, and `doc_id` path validation.
- SQLite integrity: foreign keys/WAL/busy-timeout pragmas, schema bootstrap for sync ORM paths, and review status conflict guard.
- Web Ask/Vault/Ops: streaming render batching/memoization, stale-load guards, and WCAG 2.2 AA focus/contrast/tab semantics fixes.

### Added

- `ENABLE_EXTERNAL_OCR` (default `false`) explicit opt-in gate before any external OCR page upload.

### Changed

- Ingest now writes relational ORM document/chunk rows (and review rows when present) so review/golden endpoints stay in sync with disk/Qdrant.
- Removed standalone gateway app/start mode as internal cleanup; `services.rag_engine.app:app` is the sole server entrypoint.
- Docs/CI cleanup: aligned ADRs/README/Open Work, tightened CI workflow, removed dead scripts/unused deps.

## [0.4.1-stable] - 2026-12-26

### Fixed

- Ingestion cold-cache upsert now purges stale Qdrant points for the document before writing, so re-ingests after restart do not leave orphan vectors.
- Validation rejects whitespace-only queries and binary text uploads (#260).
- Separate ingest rate-limit bucket with `Retry-After` (#262).
- Amortized lexical refresh and removed per-document O(N) scans during ingest (#265).
- Deterministic embeddings and per-request nonce in the RAG path (#268).

### Added

- User-safe serving-model/LLM summary badge in Ask (#266).
- Hash routing for web views with deep links and browser history (#261).

### Changed

- Restored a minimal Qdrant-only `docker-compose.yml`; Neo4j, LiteLLM, Langfuse, and app compose profiles removed (#263).
- Refreshed README; aligned runbook and ADRs with the Qdrant-only compose definition and single-process contract.
- Bumped package version to 0.4.1.

### Notes

- Single-process contract: the in-process BM25 index and rate limits assume one API process. Docker app runtime still not verified. Known limits are listed in README. No mobile/axe audit claims.

## [0.4.0] - 2026-12-26

### Changed (breaking)

- Removed the shipped mock/offline provider (`mock`, `deterministic-mock-v1`, `preview_mode`/`extractive_mock`). Answers now require a configured real LLM provider.
- Unconfigured provider fails closed: `/v1/query` returns HTTP 503 `provider_not_configured` before generation; `/v1/retrieve`, document, and settings endpoints remain available. The web UI shows an unconfigured banner/error panel instead of a fake answer.
- Saved legacy `mock` settings are ignored with a warning and treated as unconfigured; `POST /v1/settings/llm` with `provider: "mock"` returns HTTP 400.
- Bumped package version to 0.4.0.

### Notes

- Tests use a test-only transport double (`tests/fakes/llm_transport.py`); it is not shipped application code.
- Docker runtime still not verified (image build was network-blocked in the verification environment). No mobile/axe audit claims.

## [0.3.1] - 2026-12-25

### Changed

- Bumped package version to 0.3.1.
- Mock provider is now a deterministic extractive preview: it returns cited bullets built from the top retrieved passages, refuses when context is insufficient, and reports `preview_mode: extractive_mock` (canonical model `deterministic-mock-v1`, no base URL).
- Ops/health reporting is truthful in embedded mode: `qdrant_local` reports `embedded (qdrant_local)` (no localhost probe), LiteLLM is `not_applicable` when the mock/direct provider is active, and the relational endpoint is redacted to `sqlite (local)`.
- Web UI polish: modal/drawer lifecycle hardening (close on navigate, scroll lock, focus trap), answer-first layout with collapsed trace, depth presets, product naming (Library, System, Sources / Answer Breakdown, Search Inspector, Safety Check), citation proof popover with hybrid rank-lift, and a corrected refusal trace label.
- Eval fixtures cleaned of scraped-source header lines; all 3 ablation modes re-run on this corpus (hybrid RRF hit@5 1.0, MRR 0.877).

### Notes

- Docker runtime still not verified (build network-blocked in the verification environment). No mobile/axe audit claims.

## [0.3.0] - 2026-12-24

### Changed

- Bumped package version to 0.3.0.
- Refreshed README to match current startup flow (`make setup`, `start.sh`, `VECTOR_BACKEND=qdrant_local`), streamlined architecture (Qdrant + BM25 + active SQLite review chain), and Stage 3 verified retrieval metrics.
- Documented tenant-namespaced Qdrant point IDs (`tenant_v2`) and the RUNBOOK migration path; noted per-tenant incremental BM25 behavior.

### Notes

- Docker runtime was not verified in this release pass (image build was network-blocked in Stage 3). No mobile/axe audit claims.

## [0.1.0] - 2026-08-17

### Added

- Initial Meridian LLMOps platform: FastAPI document Q&A with hybrid retrieval (dense + BM25 RRF), sufficiency checks, and configurable LLM providers.
- React/Vite web UI.
- Docker Compose for Qdrant, ingestion and evaluation scripts.
- Documentation: README, runbook, ADRs.

[Unreleased]: https://github.com/R-Hruthvik/meridian-llmops/compare/v0.4.1-stable...HEAD
[0.4.1-stable]: https://github.com/R-Hruthvik/meridian-llmops/compare/v0.4.0...v0.4.1-stable
[0.4.0]: https://github.com/R-Hruthvik/meridian-llmops/compare/v0.3.1...v0.4.0
[0.3.1]: https://github.com/R-Hruthvik/meridian-llmops/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/R-Hruthvik/meridian-llmops/compare/v0.1.0...v0.3.0
[0.1.0]: https://github.com/R-Hruthvik/meridian-llmops/releases/tag/v0.1.0
