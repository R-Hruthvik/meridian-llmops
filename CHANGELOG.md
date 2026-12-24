# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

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

[Unreleased]: https://github.com/R-Hruthvik/meridian-llmops/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/R-Hruthvik/meridian-llmops/compare/v0.1.0...v0.3.0
[0.1.0]: https://github.com/R-Hruthvik/meridian-llmops/releases/tag/v0.1.0
