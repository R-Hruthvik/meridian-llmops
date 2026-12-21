# Open Work

Extracted 2026-12-21 from the 15 files in `docs/planning/` (now archived under
`docs/archive/2026-09-planning/`) and `issues/2026-11-24-frontend-ux-review.md`.
Each item was cross-checked against the code; checkboxes in the original
`*_PHASED.md` files were not trusted.

Tags: `verified open` = no implementation found; `needs code check` = ambiguous
or partially implemented, needs a closer look before starting.

Already done and therefore not copied here: chat-branch web breakage, RequestStageBreakdown
timing bug (component removed), guardrails reachability, stale `/health.storage_documents`,
hero-header contradiction, hardcoded graph `top_k`, 5-studio simultaneous mount,
BM25 eviction, chunk overlap, parser error class, graph snapshot boot, reranker stage,
router split, lifespan client close, Langfuse legacy call sites, health-bound ops cards.

## RAG / retrieval

- Extract `agent/entity_linker.py` and `agent/prompts.py`; exact-index lookup only, drop the unrelated-entity fallback dump. `verified open` (RAG_ENGINE_PHASED Task 7)
- Merge critic and tiered verifier into one `verify_claims` returning per-claim `Claim{text, verdict, chunk_ids}` with per-claim provenance citations. `verified open` (RAG_ENGINE_PHASED Task 9)
- Add `eval_faithfulness` hook plus citation-faithfulness and contextual precision/recall gates. `FaithfulnessMetric` 0.85 exists; no CitationFaithfulness or `assert_test`. `needs code check` (RAG_ENGINE)
- Groundedness Forensics rail: cycle timeline, per-chunk fusion breakdown, citation-to-chunk click-through, critic verdict per cycle. `verified open` (DIRECTION)
- Evaluation workbench: dataset manager, experiment runner, parameter-sweep lab, run history/diff, DeepEval gates, annotation surface. `verified open` (DIRECTION)
- Guardrails red-team corpus and block-rate telemetry. `verified open` (DIRECTION)

## Ingestion

- `remove_document(doc_id)` on `BM25Index`/`HybridRetriever`; only `remove_chunks(chunk_ids)` exists and the delete endpoint calls it. `needs code check` (INGESTION_MEMORY_PHASED Task 1)
- `MemoryCoordinator` as sole eviction owner with per-store receipts (disk/vector/graph/lexical) and `health()`; no module exists and `pipeline.delete_document` hand-sequences stores. `verified open` (INGESTION_MEMORY_PHASED Task 3)
- Large-document `max_chars` guard in `ingest_document`. `verified open` (INGESTION_MEMORY_PHASED Task 8)
- Batched upserts and bounded embed cache (`index_chunks(chunks, batch_size=128)`, `lru_cache`). `verified open` (INGESTION_MEMORY_PHASED Task 7)
- Stepwise Qdrant server upgrade 1.11 to 1.15 to 1.17 to 1.19; `qdrant-client==1.11.3` still pinned despite `query_points` code. `needs code check` (INGESTION_MEMORY; no compose file in repo)

## Gateway / API

- POST-canonical rails; deprecate/remove `GET /v1/guardrails/check?text=` with 308 + Sunset. Currently inverted: GET canonical, POST hidden and marked deprecated. `verified open` (GATEWAY_PHASED Task 3)
- `api.py` factory plus `routes/chat.py` enforcing output rails on the chat path (output rails never run in `app.py`). `verified open` (GATEWAY_PHASED Task 5)
- Proxy split and rails rename: `proxy/client.py`, `rails/input.py`, `rails/output.py`, `rails/schemas.py`. `verified open` (GATEWAY_PHASED Task 6)
- Rate-limit and audit middleware: `Retry-After`, `X-RateLimit-*`, `request_id` header, structlog audit (in-memory bucket only today). `verified open` (GATEWAY_PHASED Task 8)
- Honest attribution: `proxy/normalize.py` with explicit `usage.estimated` flag and `serving_provider` echo. `verified open` (GATEWAY_PHASED Task 4)

## Ops / DX

- `docs/quickstart.md` and `docs/runbook.md`, slim README, Studio eval badge. Only `docs/RUNBOOK.md` exists. `verified open` (OPS_DX_PHASED Task 9)
- `scripts/seed_demo.py --tenant demo` opt-in seeding (was checked done; file absent). `verified open` (OPS_DX_PHASED Task 4)
- `GET /v1/eval/status` endpoint and badge (was checked done; no code match). `verified open` (OPS_DX_PHASED Task 6)
- Node 22 pin in Dockerfile (currently apt `nodejs npm`). `verified open` (TECH_TRENDS_CATCHUP)
- Raise stale floors and relock: `pydantic-settings>=2.14.2`, `deepeval>=4.0`, `neo4j>=6.2`, `qdrant-client>=1.15`, `langfuse>=4`, uvicorn/OTel/pydantic minors. `verified open` (TECH_TRENDS_CATCHUP)
- Langfuse server v4 plus SDK observation migration (call sites already v4-style; server pin unverifiable). `needs code check` (OPS_DX_PHASED Task 7)
- LiteLLM re-pin and Qdrant/Neo4j image bumps (compose file absent). `needs code check` (OPS_DX_PHASED Task 8)
- Blocking DeepEval gate via `assert_test` at Faithfulness >= 0.90 (current metric threshold 0.85, no `assert_test`). `needs code check` (OPS_DX_PHASED Task 6)

## Web / UX

- Shared `AsyncState` component (loading/error/empty, retry, `role=alert`, empty CTA). `verified open` (WEB_UX_PHASED Task 2)
- Typed `errorCopy` for 400/401/413/429/502. `verified open` (WEB_UX_PHASED Task 3)
- TanStack Query data layer (`useApiQuery`, provider, health/metrics polling). `verified open` (WEB_UX_PHASED Task 7)
- RHF + zod settings split (`ProviderForm`, `KeyFields`, `settingsSchema`) plus Vite 8 CJS import audit. `verified open` (WEB_UX_PHASED Task 8)
- Guardrail playground folded into Ask (`GuardrailVerdict`, collapsible sharing `enforce_guardrails`). `verified open` (WEB_UX_PHASED Task 5)
- Settings per-field 422 inline errors (`fieldErrors`); masked shape and clear-key already exist. `needs code check` (WEB_UX_PHASED Task 1)
- Component-test and a11y pass (RagWorkspace/Settings/Metrics equivalents, `role=alert`, modal focus trap); tests exist for ask/ops/settings/vault and the palette has a trap. `needs code check` (WEB_UX spec Task 7)
- Composer textarea `outline-none` with no visible focus ring (`web/src/features/ask/AskView.tsx:611`). `verified open` (frontend UX review)
- Command-palette input `outline-none` with no visible focus ring (`web/src/components/shell/StudioShell.tsx:838`). `verified open` (frontend UX review)
- `--text-muted` (#71717a) on subtle/inset background is about 4.2:1, below 4.5:1 (`web/src/styles/tokens.css:28`). `verified open` (frontend UX review)
- `EvidenceLens` tabs use `role=tab` without roving tabindex or arrow-key navigation (`EvidenceLens.tsx:924`). `needs code check` (frontend UX review)
- Focus rings `accent/40` about 2.1:1 and border-only inputs below 3:1. `verified open` (frontend UX review)

## Other

- `by_model` breakdown in `GET /v1/metrics` for cost attribution. `verified open` (UX_BACKEND_FOCUS)
- Sunset the `/v1/documents/catalog` alias (still registered at `services/rag_engine/routers/documents.py:230`). `verified open` (UX_BACKEND_FOCUS)
- Finish settings consolidation: runtime JSON globals and file writes still persist merged values to `.meridian_settings.json` at 0600 (`_state.py:387`) despite `packages/core/settings.py` + `secrets_store.py` being the owner. `needs code check` (CORE_PLATFORM_PHASED Tasks 4-5)
- Settings blank-preserve vs blank-means-clear UI ambiguity (clear-key exists; blank semantics unverified). `needs code check` (UX_BACKEND_FOCUS)

## Tooling / docs (from this pass)

- `Makefile` `retrieval-check` target is declared in `.PHONY` and help but has no recipe; `README.md`, `CONTRIBUTING.md` and `docs/RUNBOOK.md` all invoke it. Proposed patch in the 2026-12-21 recovery report. `verified open`
- `make eval` runs `scripts/eval_retrieval.py --reranker none` (reranker comparison on the smoke set), while `README.md` says it evaluates the 50-case golden set and `docs/RUNBOOK.md` calls it the golden evaluation. CI no longer runs any retrieval eval. Decide which entry point is canonical. `needs decision`
- Golden retrieval gate exists (`evals/eval_retrieval.py --thresholds`) but is not wired into CI since commit `d9458a5`. `verified open`

Count: 40 planning items (29 `verified open`, 11 `needs code check`) plus 3 tooling/doc items.
