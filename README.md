# Meridian

Meridian is a document question-answering service. It parses supported files, indexes them in Qdrant, combines dense retrieval with local BM25 using reciprocal-rank fusion, checks whether the retrieved context is sufficient, and sends supported questions to a configured language model. The FastAPI app also exposes document, retrieval, health, settings, and review endpoints.

## Architecture

```mermaid
flowchart LR
  U[Upload or folder] --> P[Parse and chunk]
  P --> E[FastEmbed embeddings]
  E --> Q[(Qdrant vectors and payloads)]
  P --> D[(Disk text and metadata)]
  D --> B[In-process BM25]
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

Dense vectors are stored in Qdrant; disk records retain chunk text and metadata for ingestion state and BM25. Neo4j graph storage/context is optional and disabled by default. LiteLLM is an optional provider gateway; direct provider configuration is also supported.

`start.sh` serves the API on `HOST` (default `0.0.0.0`) and `PORT` (default `8000`); set `HOST=127.0.0.1` for local-only access. The app defaults to `APP_ENV=production` and requires production credentials at startup, while `start.sh` uses `APP_ENV=development` for local modes and `production` for `--prod`. For remote production access, put the app behind a TLS-terminating reverse proxy and configure the host firewall to allow access only through that proxy.

## Five-minute local start

Requirements: Python 3.11+, `uv`, Node.js/npm for the web UI, and Qdrant (embedded with `VECTOR_BACKEND=qdrant_local`, or a reachable server). The first start downloads the configured embedding model if it is not cached.

1. Install dependencies:

   ```sh
   make setup
   ```

2. Configure `.env` with a local API key, a Qdrant backend, and an OpenAI-compatible provider. Replace the placeholders with your own values; do not commit this file.

   ```dotenv
   APP_ENV=development
   VECTOR_BACKEND=qdrant_local
   API_KEYS={"local-user-key":{"tenant":"default","role":"user"},"local-admin-key":{"tenant":"default","role":"admin"}}
   PROVIDER=custom
   BASE_URL=https://api.example.com/v1
   API_KEY=your-provider-key
   MODEL=your-model-name
   ```

   `VECTOR_BACKEND=qdrant_local` uses embedded Qdrant and needs no container. For a Qdrant server instead, drop that line and set `QDRANT_HOST`/`QDRANT_PORT` (default `localhost:6333`). Confirm the selection with `./start.sh --check-qdrant`.

   `PROVIDER`, `BASE_URL`, `API_KEY`, and `MODEL` are the generic provider settings. Alternatively, set provider-specific variables such as `OPENAI_API_KEY` and `OPENAI_BASE_URL` as supported by the configured provider.

3. Index the tracked fixture corpus and run the isolated retrieval smoke check:

   ```sh
   make ingest DIR=evals/fixtures
   make retrieval-check
   ```

   The smoke check builds its own in-memory Qdrant index from `evals/fixtures`; it does not query the server index created by `make ingest`.

4. Start the API in another terminal and verify the server index without invoking a model:

   ```sh
   ./start.sh --backend-only
   curl -sS http://localhost:8000/v1/retrieve \
     -H 'Content-Type: application/json' \
     -H 'X-API-Key: local-user-key' \
     -d '{"query":"What vector database does Meridian use?","top_k":5}'
   ```

   `/v1/retrieve` returns ranked chunks from the server index and needs no model provider. Once the provider settings in step 2 are valid, use `/v1/query` for a generated answer.

The complete UI and API startup options are in `./start.sh --help`. For troubleshooting and recovery commands, see [docs/RUNBOOK.md](docs/RUNBOOK.md).

## Current capabilities

| Status | Capability |
|---|---|
| Implemented | PDF, Markdown, text, DOCX, and HTML parsing; chunking; Qdrant indexing; local BM25; dense/BM25 fusion; retrieval endpoint; API-key tenant/role authentication; citations and verification modes. |
| Optional | Lexical or cross-encoder reranking (off by default); Langfuse export (disabled unless configured); Neo4j graph storage and graph context (both disabled by default); real-model DeepEval quality run (manual/scheduled). |
| Experimental | Human-review routes and ORM models. They are not connected to ingestion/query confidence decisions or correction-driven reindexing. |
| Not implemented | General semantic entailment verification and SSO. |

Scanned PDFs use local Tesseract OCR for pages without usable embedded text. The app image includes English Tesseract data and Poppler for page rendering. OCR is limited to one Tesseract worker, 120 DPI, 1,200-pixel page images, three pages per document, and a 45-second total OCR deadline per PDF. If local OCR cannot recover a page and `OCR_API_KEY` is set, Meridian sends only that page image to the OCR.space API over HTTPS; leave the key unset for local-only processing. The free API fallback uses a conservative 1 MB image request cap. OCR.space currently documents free usage limits of 500 requests/day per IP and 25,000/month; quotas and service limits can change. See the [OCR.space API documentation](https://ocr.space/ocrapi). OCR is synchronous and bounded, so pages beyond the per-document cap remain unindexed with warnings. No end-to-end recovery or latency measurement on a real scanned PDF is recorded for these latest limits.

Known limits: token counts are approximate; guardrails use lexical rules and do not provide general prompt-injection detection; BM25 indexes are in-process and rebuilt from the local corpus; per-process metrics/traces reset on restart. Local or private provider endpoints, including a LiteLLM gateway on localhost, require `ALLOW_PRIVATE_PROVIDER_URLS=true`; link-local and other reserved destinations remain blocked. Remote provider endpoints must use HTTPS. Graph context remains experimental and disabled because the current small multi-hop evaluation showed no retrieval gain.

## Quality and development checks

The committed retrieval golden set has **50 cases**. The latest clean-checkout run passed with hit@5 **1.000**, MRR **0.873**, and unanswerable accuracy **1.000**. Across five isolated 5,000-point Qdrant server runs, median retrieval-only p95 was **13.1 ms** at one worker, **35.4 ms** at four, and **97.4 ms** at eight. The eight-worker p95 ranged from **88.2 to 105.3 ms** (two of five runs exceeded 100 ms); full request totals include query embedding and had median eight-worker p95 **128.4 ms**. See `docs/fix-log.md` for the run results and limitations.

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

## API examples

`POST /v1/retrieve` returns ranked chunks and retrieval timings without generation. `POST /v1/query` runs retrieval, sufficiency, generation, and verification. Both require `X-API-Key`.

```sh
curl -sS http://localhost:8000/v1/retrieve \
  -H 'Content-Type: application/json' -H 'X-API-Key: local-user-key' \
  -d '{"query":"What vector database does Meridian use?","top_k":5}'
```

`GET /health/live` is the process liveness endpoint. `GET /health/ready` reports basic service readiness; authenticated index details are available from the index-status endpoint. `GET /health` returns a minimal public service response.

## CLI (Meridian)

Install via `uv sync`, then:

```bash
meridian health
meridian --json retrieve "query" --top-k 5
meridian query "question" --top-k 5 --stream
meridian ingest ./sample_docs --recursive
meridian reindex
meridian settings show
meridian settings test
meridian settings set-provider --provider custom --model m --base-url http://localhost:3010/v1 --api-key KEY
meridian models list --provider openai
meridian smoke
```

Global options: `--base-url`, `--api-key`, `--admin-key`, `--json`, `--quiet`, `--timeout`. Environment: `MERIDIAN_BASE_URL`, `MERIDIAN_API_KEY`, `MERIDIAN_ADMIN_API_KEY`.
