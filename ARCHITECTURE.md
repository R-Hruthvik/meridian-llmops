# Meridian Architecture

This document describes the code that ships in this repository. It is a map,
not a specification: when it and the code disagree, the code is authoritative.

## Runtime shape

```
web/ (React + Vite) ──HTTP/SSE──> services/rag_engine (FastAPI :8000)
                                      │
                                      ├── Qdrant (vectors + payloads)
                                      ├── storage/ (chunk text, metadata, manifest)
                                      ├── in-process BM25 index
                                      ├── SQLite app DB (verified_rag.db: review queue tables
                                      │   documents/chunks/extracted_fields/review_items)

services/gateway (FastAPI :8001) ──> LiteLLMClient ──> provider
                                      └── input/output guardrails
```

- `services/rag_engine` is the product API: ingestion, retrieval, query,
  streaming, settings, review, health and metrics.
- `services/gateway` is a thin provider gateway and guardrail service. The RAG
  engine calls providers through `services/gateway/client.py`; it can use the
  gateway or a directly configured provider.
- `web/` is the Studio UI. `Ask` is eager because it owns the conversation and
  any in-flight stream; `Vault`, `Ops` and `Settings` are lazy route modules.
  `Ask` stays mounted across navigation.
- `packages/core` owns settings, shared Pydantic models, database models,
  errors and guardrail primitives.

## Query path

`POST /v1/query` and `POST /v1/query/stream` run the same LangGraph agent
(`services/rag_engine/agent/graph.py`):

1. **retrieve** - hybrid retrieval over Qdrant + BM25.
2. **check_sufficiency** - dense-score floor and context checks decide whether
   to answer or return `insufficient_context`.
3. **generate** - build a grounded prompt and call the configured provider.
4. **verify** - citation/numeric checking or the optional LLM judge.
5. **route** - end, reformulate (one more retrieval cycle), `unverified`, or
   `refused`.

Both routes then pass the final state through `_finalize_query_result` and
`_build_query_response` in `services/rag_engine/routers/query.py`. Output
guardrails can replace an answer with a refusal and reset verification to
`unchecked`. This shared finalization is what keeps the unary and streaming
responses consistent.

### Streaming contract

`POST /v1/query/stream` emits Server-Sent Events:

- `stage` - pipeline stage start/complete (`retrieving`, `generating`, `verifying`)
- `retrieval_complete` - chunk IDs and retrieval timings
- `token` - incremental answer deltas, screened by the streaming output guard
- `verification_complete` - verification status and cited chunk IDs
- `done` - the full `QueryResponse` payload
- `error` - only when the graph or stream fails

The frontend consumer is `web/src/features/ask/useAskStream.ts`.

## Retrieval and evidence

`services/rag_engine/retrieval/hybrid.py` combines dense Qdrant results with a
disk-backed BM25 index, fuses them with reciprocal-rank fusion, applies an
optional reranker, and returns `RankedChunk` objects with per-stage scores.
`POST /v1/retrieve` serializes those chunks including the real `score` and
`retrieval_method`, so the Evidence Lens can show actual values rather than
frontend fallbacks. Flagged chunks keep their content but are penalized in the
ranking.

Ingestion (`services/ingestion`) parses PDF, Markdown, text, DOCX, HTML, JSON,
CSV and code, chunks the result, embeds with FastEmbed, writes Qdrant vectors
and disk records, and checks a manifest for embedding/chunker consistency.

## Verification honesty

`services/rag_engine/verification/__init__.py` exposes three modes:

| `verify_mode` | Default status | Scope | What it checks |
|---|---|---|---|
| `citations` (default) | `citations_ok` / `citations_failed` | `format_and_numeric_consistency` | Citation presence, valid citation indices, numeric/date consistency. It does **not** judge factual truth. |
| `llm` | `supported` / `unsupported` / `unchecked` | `llm_judgment` or `unchecked` | A structured judge verdict over the answer and numbered sources. Provider or parse failures degrade to `unchecked`. |
| `off` | `unchecked` | `unchecked` | Nothing. |

`QueryResponse.verified` is true only when `verification.status == "supported"`.
A citation check therefore never presents itself as factual verification, and
a refused answer does not become `verified` without a real judge pass.

## Provider layer

`services/gateway/client.py` is the provider client used by the RAG engine and
gateway. It resolves provider configuration, streams or completes chat calls,
normalizes usage, and records what actually served the request. There is no
mock/offline provider: without a configured real provider (credential and,
for `custom`, base URL), query paths fail closed with HTTP 503
`provider_not_configured` before generation. A persisted legacy `mock`
provider is normalized away with a warning and treated as unconfigured.
Provider failures surface through `degraded_reason` rather than silently
claiming a fresh model response.

## Configuration and security

- `packages/core/settings.py` is the single settings owner. `.env`, environment
  variables, runtime UI settings and the secrets store feed it.
- API access uses `X-API-Key` with tenant/role resolution. Production startup
  rejects blank or known test-default master/admin keys.
- Input and output guardrails are lexical policy rails, not general
  prompt-injection detection. Private provider URLs require an explicit opt-in.
- CORS is limited to local Studio origins; responses set standard security
  headers.

## Module map

| Path | Responsibility |
|---|---|
| `packages/core/settings.py` | Settings model, env loading, production validation |
| `packages/core/models.py` | Shared API schemas (`QueryResponse`, `SearchResult`, verification summaries) |
| `services/ingestion/` | Parsers, chunker, embedder, vector store, graph store, manifest, pipeline |
| `services/rag_engine/retrieval/` | Hybrid retriever, BM25, RRF fusion, rerankers |
| `services/rag_engine/agent/` | LangGraph state machine, query reformulation, refusal |
| `services/rag_engine/generation/` | Grounded prompt construction and sufficiency checks |
| `services/rag_engine/verification/` | Citation/numeric verifier and LLM judge |
| `services/rag_engine/routers/` | API assembly and route handlers (`query`, `documents`, `ops`, `settings`, `review`) |
| `services/gateway/` | Provider client, auth, guardrails, gateway app |
| `web/src/features/ask/` | Ask composer, SSE consumer, answer rendering, Evidence Lens |
| `web/src/features/{vault,ops,settings}/` | Lazy Studio surfaces |

## Verification commands

```sh
uv run ruff check .
uv run mypy --explicit-package-bases packages services evals --ignore-missing-imports
uv run pytest -q -m "not integration"
make eval                         # golden retrieval gate against evals/thresholds.json
npm --prefix web run test:run
npm --prefix web run build
```

CI runs the backend tests with coverage, the retrieval evaluation gate, the web
tests and the production web build. See `docs/RUNBOOK.md` for operations and
`docs/OPEN_WORK.md` for known remaining work.
