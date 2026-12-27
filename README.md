# Meridian

**Grounded document question-answering with citations you can inspect.**

Meridian parses supported files, indexes them in Qdrant, combines dense retrieval with local BM25 using reciprocal-rank fusion, checks whether retrieved context is sufficient, and sends supported questions to a configured language model. Every answer carries citations and a verification verdict. The FastAPI app exposes document, retrieval, query, health, settings, and review endpoints.

---

## Highlights

- **Hybrid retrieval** — dense FastEmbed vectors plus per-tenant incremental BM25, fused with RRF; optional reranker.
- **Honest answers** — sufficiency check, lexical output guardrails, and configurable verification; unanswerable questions are refused instead of fabricated.
- **Real provider required** — no mock/offline provider. `/v1/query` fails closed with `503 provider_not_configured` when no LLM is configured.
- **Multi-tenant API keys** — per-tenant data isolation and `user`/`admin` roles; IDs are tenant-namespaced (`tenant_v2`).
- **Web UI** — Ask, Library, System, and Settings, with Sources / Answer Breakdown, Search Inspector, and Safety Check panels. Non-admin users see a read-only serving-model badge on Ask.

## Architecture

```mermaid
flowchart LR
  U[Upload or folder] --> P[Parse and chunk]
  P --> E[FastEmbed embeddings]
  E --> Q[(Qdrant vectors and payloads)]
  P --> D[(Disk text and metadata)]
  D --> B[Per-tenant BM25]
  Q --> R[Dense plus BM25 retrieval]
  B --> R
  R --> F[RRF fusion]
  F --> X[Optional reranker]
  X --> S[Sufficiency check]
  S -->|sufficient| L[Configured LLM]
  S -->|insufficient| O[Insufficient-context response]
  L --> V[Configured verification]
  V --> O
  O --> G[Output guardrails and API response]
```

Dense vectors live in Qdrant; disk records retain chunk text and metadata for ingestion state and BM25. The active SQLite review chain stores `documents`, `chunks`, `extracted_fields`, and `review_items` via review routes/ORM.

Per-tenant BM25 updates incrementally, and the lexical index refresh is amortized so ingest stays fast. Qdrant point IDs are tenant-namespaced (`point_id_scheme=tenant_v2`); see [docs/RUNBOOK.md](docs/RUNBOOK.md) for the one-time reindex migration. LiteLLM is an optional provider gateway; direct provider configuration is also supported.

## Capabilities

| Status | Capability |
|---|---|
| Implemented | PDF, Markdown, text, DOCX, and HTML parsing; chunking; Qdrant indexing; local BM25; dense/BM25 fusion; retrieval endpoint; API-key tenant/role authentication; citations and verification modes. |
| Implemented | Tenant-namespaced Qdrant point IDs (`tenant_v2`) with runbook migration path; per-tenant incremental BM25 (no full-corpus rebuild on single-tenant mutation). |
| Implemented | Separate rate-limit buckets for authenticated endpoints (`RATE_LIMIT_PER_MINUTE`, default 60) and ingest (`INGEST_RATE_LIMIT_PER_MINUTE`, default 300). `429` responses include `Retry-After`. |
| Implemented | User-safe LLM summary (`GET /v1/settings/llm/summary`) for the Ask serving-model badge; `EXPOSE_MODEL_INFO=false` reduces it to `{"configured": ...}` only. |
| Implemented (active, limited) | SQLite review chain (`documents`, `chunks`, `extracted_fields`, `review_items`) exposed via review routes/ORM. |
| Optional | Lexical or cross-encoder reranking (off by default); Langfuse export (disabled unless configured); real-model DeepEval quality run (manual/scheduled). |
| Not connected | Review routes/models are not connected to ingestion/query confidence decisions or correction-driven reindexing. |
| Not implemented | Graph/Neo4j storage or graph context; general semantic entailment verification; SSO. |

## Quick start

Requirements: Python 3.11+, `uv`, Node.js/npm for the web UI. Qdrant is embedded with `VECTOR_BACKEND=qdrant_local` (no container), or point at a reachable Qdrant server with `QDRANT_HOST`/`QDRANT_PORT`. The first start downloads the configured embedding model if it is not cached.

1. Install dependencies:

   ```sh
   make setup
   ```

2. Configure `.env` with a local API key, a Qdrant backend, and an OpenAI-compatible provider. Replace placeholders with your own values; do not commit this file.

   ```dotenv
   APP_ENV=development
   VECTOR_BACKEND=qdrant_local
   API_KEYS={"local-user-key":{"tenant":"default","role":"user"},"local-admin-key":{"tenant":"default","role":"admin"}}
   PROVIDER=custom
   BASE_URL=https://api.example.com/v1
   API_KEY=your-provider-key
   MODEL=your-model-name
   ```

   Embedded Qdrant needs no container. For a Qdrant server, omit that line and set `QDRANT_HOST`/`QDRANT_PORT` (default `localhost:6333`), or start the bundled container:

   ```sh
   docker compose up -d qdrant
   ```

   Confirm the selection with `./start.sh --check-qdrant`.

   `PROVIDER`, `BASE_URL`, `API_KEY`, and `MODEL` are the generic provider settings. Setting any of `API_KEY`, `BASE_URL`, or `MODEL` pins the provider config and overrides saved UI settings; `PROVIDER` alone does not. Provider-specific variables such as `OPENAI_API_KEY`/`OPENAI_BASE_URL` are also supported where configured.

3. Start the API:

   ```sh
   VECTOR_BACKEND=qdrant_local ./start.sh --backend-only
   ```

   For the full UI + API dev flow, use `./start.sh --dev` (default). For a production-style build served by FastAPI, use `./start.sh --prod` with production credentials set (`API_KEYS` including an admin key, `LITELLM_MASTER_KEY`).

   `start.sh` serves the API on `HOST` (default `0.0.0.0`) and `PORT` (default `8000`); set `HOST=127.0.0.1` for local-only access. The app defaults to `APP_ENV=production` and requires production credentials at startup, while `start.sh` uses `APP_ENV=development` for local modes and `production` for `--prod`. For remote production access, put the app behind a TLS-terminating reverse proxy and configure the host firewall to allow access only through that proxy.

4. Index the tracked fixture corpus and run the isolated retrieval smoke check:

   ```sh
   make ingest DIR=evals/fixtures
   make retrieval-check
   ```

   The smoke check builds its own in-memory Qdrant index from `evals/fixtures`; it does not query the server index created by `make ingest`.

5. Verify the server index without invoking a model:

   ```sh
   curl -sS http://localhost:8000/v1/retrieve \
     -H 'Content-Type: application/json' \
     -H 'X-API-Key: local-user-key' \
     -d '{"query":"What vector database does Meridian use?","top_k":5}'
   ```

   `/v1/retrieve` returns ranked chunks from the server index and needs no model provider. Once provider settings are valid, use `/v1/query` for a generated answer.

See `./start.sh --help` for startup options. For troubleshooting and recovery commands, including the `tenant_v2` point-id reindex migration, see [docs/RUNBOOK.md](docs/RUNBOOK.md).

## Configuration

This table lists the main startup variables only (partial). The full set of ~25 settings, including provider, reranker, OCR, and guardrail flags, is defined in [`packages/core/settings.py`](packages/core/settings.py).

| Variable | Default | Purpose |
|---|---|---|
| `APP_ENV` | `production` | `development` relaxes startup credential requirements. |
| `VECTOR_BACKEND` | `qdrant` | `qdrant_local` (embedded) or `qdrant` (server). |
| `QDRANT_HOST` / `QDRANT_PORT` | `localhost` / `6333` | Qdrant server mode target. |
| `API_KEYS` | — | JSON map of key to `{tenant, role}`. `role` is `user` or `admin`. |
| `ADMIN_API_KEY` | — | Single admin credential; satisfies the production admin-key requirement. |
| `PROVIDER` / `BASE_URL` / `API_KEY` / `MODEL` | — | Generic provider pin; overrides saved UI settings. |
| `RATE_LIMIT_PER_MINUTE` | `60` | Per-key token bucket for authenticated endpoints. |
| `INGEST_RATE_LIMIT_PER_MINUTE` | `300` | Bucket for POST `/v1/ingest`, `/v1/documents`, and seed endpoints. |
| `EXPOSE_MODEL_INFO` | `true` | `false` limits `/v1/settings/llm/summary` to `{"configured": ...}`. |
| `ALLOW_PRIVATE_PROVIDER_URLS` | `false` | Permit local/private provider endpoints (e.g. localhost LiteLLM). Link-local and reserved destinations stay blocked. |
| `OCR_API_KEY` | — | Optional OCR.space fallback for pages local OCR cannot recover; requires `ENABLE_EXTERNAL_OCR=true` (default `false`). |

## API overview

| Endpoint | Auth | Purpose |
|---|---|---|
| `POST /v1/ingest`, `POST /v1/documents` | user | Ingest documents into the tenant index. |
| `POST /v1/retrieve` | user | Ranked chunks and timings; no generation. |
| `POST /v1/query`, `POST /v1/query/stream` | user | Retrieval, sufficiency, generation, and verification. |
| `GET /v1/index/status` | admin | Tenant index details. |
| `GET /v1/settings/llm/summary` | user | Safe serving-model summary for UI display. |
| `GET /v1/settings/llm` | admin | Full provider configuration and status. |
| `POST /v1/settings/llm` | admin | Save provider configuration (`provider: "mock"` is rejected with `400`). |
| `GET /health/live` | none | Process liveness. |
| `GET /health/ready` | none | Basic readiness. |
| `GET /health` | none | Minimal public service response. |

Example:

```sh
curl -sS http://localhost:8000/v1/query \
  -H 'Content-Type: application/json' -H 'X-API-Key: local-user-key' \
  -d '{"query":"What vector database does Meridian use?","top_k":5}'
```

## Retrieval quality (verified on v0.3.1)

Offline ablation re-run on 42 answerable cases (same 50-case golden dataset; 8 unanswerable cases excluded from hit/MRR) against the v0.3.1 corpus (eval fixtures cleaned of scraped-source header lines):

| Mode | hit@1 | hit@3 | hit@5 | MRR | p50 ms | p95 ms |
|---|---:|---:|---:|---:|---:|---:|
| bm25_only | 0.619 | 0.905 | 0.952 | 0.769 | 0.11 | 0.12 |
| dense_only | 0.667 | 0.857 | 0.929 | 0.782 | 7.2 | 8.4 |
| hybrid_rrf | 0.786 | 0.952 | 1.000 | 0.877 | 8.9 | 10.6 |

`make eval` (50-case gate, `evals/thresholds.json`) passes on v0.3.1: hit@5 1.0, mrr 0.877, unanswerable_accuracy 1.0. This is separate from `make retrieval-check` (smoke set, 35 indexed points, MRR 0.947). Hybrid RRF beats either single retriever on hit@1 and MRR.

## Behaviour and limits

- There is no mock/offline provider: answers require a configured real LLM provider. When no provider is configured, `/v1/query` fails closed with HTTP 503 `provider_not_configured` (the UI shows an unconfigured banner with a Settings link); `/v1/retrieve`, document, and settings endpoints keep working. A saved legacy `mock` provider is ignored with a warning and treated as unconfigured; `POST /v1/settings/llm` with `provider: "mock"` returns HTTP 400.
- Scanned PDFs use local Tesseract OCR for pages without usable embedded text. The app image includes English Tesseract data and Poppler for page rendering. OCR is limited to one Tesseract worker, 120 DPI, 1,200-pixel page images, three pages per document, and a 45-second total OCR deadline per PDF. If local OCR cannot recover a page and `OCR_API_KEY` is set, Meridian sends only that page image to the OCR.space API over HTTPS; leave the key unset for local-only processing. The free API fallback uses a conservative 1 MB image request cap. OCR.space currently documents free usage limits of 500 requests/day per IP and 25,000/month; quotas and service limits can change. See the [OCR.space API documentation](https://ocr.space/ocrapi). OCR is synchronous and bounded, so pages beyond the per-document cap remain unindexed with warnings.
- Known limits: token counts are approximate; guardrails use lexical rules and do not provide general prompt-injection detection; BM25 indexes are in-process and rebuilt from local corpus state as needed; per-process metrics/traces reset on restart. Local or private provider endpoints, including a LiteLLM gateway on localhost, require `ALLOW_PRIVATE_PROVIDER_URLS=true`; link-local and other reserved destinations remain blocked. Remote provider endpoints must use HTTPS.
- Single-process contract: BM25 and document indexes plus purge caches live in process memory. Run one app process per storage/Qdrant target; do not run multiple workers against the same index.
- Concurrent write and query can race on the dirty flush: an in-flight flush can overwrite a concurrent mutation, dropping the update (tracked in #268).
- `/v1/index/status` may lag dirty lexical state until the next retrieve flushes pending BM25 updates (tracked in #268).
- Scale numbers were measured at 1-chunk/documents (1,000 chunks), not the 10-chunk/document mix assumed by the #20 budget.
- A `docker-compose.yml` with Qdrant v1.11.3 is included for server mode (`docker compose up -d qdrant`); CI runs a Qdrant Server Parity job against the same version. No full Docker runtime or mobile/axe audit claims are made.

## Quality and development checks

Run the local checks with:

```sh
make test
make eval
uv run ruff check .
uv run mypy --explicit-package-bases packages services evals --ignore-missing-imports
npm --prefix web run test:run
npm --prefix web run build
```

`make eval` evaluates the 50-case retrieval set. `uv run python evals/eval_generation.py` runs the optional real-model generation/judge evaluation when its separate provider and judge settings are configured; it is not part of the default offline test suite.

## Documentation

- [docs/RUNBOOK.md](docs/RUNBOOK.md) — operations, recovery, reindex migration.
- [ARCHITECTURE.md](ARCHITECTURE.md) — system design and data flow.
- [CHANGELOG.md](CHANGELOG.md) — release history.
- [CONTRIBUTING.md](CONTRIBUTING.md) — development workflow.
