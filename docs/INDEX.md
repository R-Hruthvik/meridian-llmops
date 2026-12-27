# Meridian LLMOps — Documentation Index

Organised 2026-10-06. 759 `.md` files existed in the repo at that point; **51 were real project documents.** The other 708 belong to tools and were left alone: `web/node_modules/` (358 vendored npm package READMEs), `.opencode/` (333 skill and agent definitions), `storage/documents/` (8 files the app generates when ingesting), and `sample_docs/` + `web-articles/` (third-party scrapes used as RAG fixtures).

## Read in this order

1. [`../ARCHITECTURE.md`](../ARCHITECTURE.md) — how the shipped system fits together, verified against the code
2. [`../README.md`](../README.md) — what the product is and its delivery history
3. [`archive/2026-09-planning/2026-09-28_DIRECTION.md`](archive/2026-09-planning/2026-09-28_DIRECTION.md) — where the product was going (archived)
4. [`OPEN_WORK.md`](OPEN_WORK.md) — concrete remaining work extracted from the archived plans

## What's true today

| Document | What it holds |
|---|---|
| [`../ARCHITECTURE.md`](../ARCHITECTURE.md) | Current runtime topology, query/streaming contracts, verification honesty, module map |
| [`adr/`](adr/) | 25 architecture decision records. Each carries a `Status:` header — **check it before trusting the decision**; six are marked `Accepted (drifted)` with `Current state` notes and amendments describing what shipped |
| [`agents/`](agents/) | How skills read the repo, GitHub issue conventions, triage labels |
| [`OPEN_WORK.md`](OPEN_WORK.md) | Remaining work extracted from the archived plans, tagged by verification status |
| [`RUNBOOK.md`](RUNBOOK.md) | Operations runbook: health checks, Qdrant server vs embedded backends, recreate gate, backup/restore, reindex |
| [`archive/`](archive/) | Finished, superseded, or corrected work. Kept for the record, not for reading |

## archive/2026-09-planning/ — the September plans (archived 2026-12-21)

The paths in this section resolve under `archive/2026-09-planning/`.

All six plans come in pairs: a **spec** file naming the problems, and a **PHASED** file listing the execution steps. They overlap by only 1–5% and neither replaces the other — each `*_PHASED.md` names its spec on line 11.

Progress below was measured against the code on 2026-10-06, **not** read from the checkboxes. The plans record 256 unticked boxes and zero ticked, but a lot of the work did land.

| Plan | Spec / steps | Landed | Not started |
|---|---|---|---|
| Core Platform | [spec](archive/2026-09-planning/2026-09-28_PLAN_CORE_PLATFORM.md) / [steps](archive/2026-09-planning/2026-09-28_PLAN_CORE_PLATFORM_PHASED.md) | Phases 0, 1, 3 | Phase 2 — split `models.py` into `db_models.py`, drop the `config.py` shim |
| Web UX | [spec](archive/2026-09-planning/2026-09-28_PLAN_WEB_UX.md) / [steps](archive/2026-09-planning/2026-09-28_PLAN_WEB_UX_PHASED.md) | Phase 1 | Phase 3 — TanStack Query layer, typed settings form |
| Ops + Evals + DX | [spec](archive/2026-09-planning/2026-09-28_PLAN_OPS_DX.md) / [steps](archive/2026-09-planning/2026-09-28_PLAN_OPS_DX_PHASED.md) | Phase 2 — the blocking eval gate is real | Phase 3 — Langfuse v4, pin Node 22 |
| Gateway | [spec](archive/2026-09-planning/2026-09-28_PLAN_GATEWAY.md) / [steps](archive/2026-09-planning/2026-09-28_PLAN_GATEWAY_PHASED.md) | Phase 0 | Phase 2 — the `api.py` / `routes/` / `proxy/` / `rails/` split |
| RAG Engine | [spec](archive/2026-09-planning/2026-09-28_PLAN_RAG_ENGINE.md) / [steps](archive/2026-09-planning/2026-09-28_PLAN_RAG_ENGINE_PHASED.md) | Phase 0; Phase 2 router split (`app.py` is now a mount) | Phase 2 entity linker + merged verifier; remaining Phase 3 items |
| Ingestion + Memory | [spec](archive/2026-09-planning/2026-09-28_PLAN_INGESTION_MEMORY.md) / [steps](archive/2026-09-planning/2026-09-28_PLAN_INGESTION_MEMORY_PHASED.md) | Phase 0 BM25 eviction | `MemoryCoordinator` |

Supporting reads: [`2026-09-28_TECH_TRENDS_CATCHUP.md`](archive/2026-09-planning/2026-09-28_TECH_TRENDS_CATCHUP.md) — every dependency-lag risk it names is still live. [`2026-09-28_UX_BACKEND_FOCUS.md`](archive/2026-09-planning/2026-09-28_UX_BACKEND_FOCUS.md) — all 7 of its gaps are now closed.

### Pattern worth knowing

Phases 0 and 1 — safety flags and request/response contracts — were broadly delivered. **Several Phase 2 "restructures" were skipped** (the Gateway split and `MemoryCoordinator`); the RAG Engine router split did land. The outstanding bulk is still module decomposition, not new features.

## adr/ — decision records

| Status | Records | Meaning |
|---|---|---|
| `Accepted` | 0001, 0002, 0008, 0012, 0014, 0015, 0016, 0017, 0018, 0019, 0020, 0021, 0022, 0023, 0024, 0025 | The code still does this |
| `Accepted (drifted)` | 0003, 0004, 0005, 0009, 0010, 0011 | Still the intent; each carries a `Current state` note or amendment saying what actually shipped |
| `Superseded` | 0006, 0007, 0013 | A different approach replaced it. Kept because the record shows what was tried and why it was dropped |

## archive/ — not for reading

| Item | Why it's here |
|---|---|
| `2026-09-planning/` | The 15 September planning files (DIRECTION, six plan/PHASED pairs, TECH_TRENDS_CATCHUP, UX_BACKEND_FOCUS). Open items extracted to [`OPEN_WORK.md`](OPEN_WORK.md) before archiving |

## Removed in this pass

Three documents were deleted rather than archived, having been judged wrong rather than merely old:

- `PROJECT_OVERVIEW_REFINED.md` — described a four-studio UI that has since been replaced, and claimed no rate limiter existed
- `docs/spec.md` — claimed a 100+ case golden dataset (there are 50), a NeMo Guardrails container (never built), and put the web frontend out of scope (14 components ship)
- `docs/superpowers/plans/2026-10-01-continuous-improvement-loop.md` — pointed at `loops/web-levers.md`, which does not exist

The project has **no current specification document**. [`OPEN_WORK.md`](OPEN_WORK.md), `adr/` and the archived plans are what govern the work.