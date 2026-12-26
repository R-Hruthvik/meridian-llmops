# Meridian operations runbook

This runbook covers the RAG API and the local Qdrant-backed ingestion and retrieval path. Authenticated API calls use `X-API-Key`; the server assigns the tenant from that key. Use the admin key for `/v1/index/status` and other admin-only operations. Do not put API keys in shell history or issue reports.

Set the API URL and keys in your shell or a local secret manager before using the examples below:

```bash
export API_URL=http://localhost:8000
export API_KEY='replace-with-user-api-key'
export ADMIN_API_KEY='replace-with-admin-api-key'
```

## Service and index health

Check process liveness and readiness:

```bash
curl -fsS "$API_URL/health/live"
curl -fsS "$API_URL/health/ready"
```

`/health/ready` returns `{"ready":true}` only when Qdrant is reachable, the startup index consistency check passes, and the embedder is initialized. It does not return the consistency details. For the live subsystem report, use the admin endpoint:

```bash
curl -fsS -H "X-API-Key: $ADMIN_API_KEY" "$API_URL/v1/index/status"
```

The detailed report includes live Qdrant counts, the in-process BM25 index, graph status, and relational database status. It does not report the startup manifest consistency verdict. That verdict is available through readiness and startup logs; after an admin rebuild, the `POST /v1/reindex` response includes `consistent`. The unauthenticated `GET /health` is a minimal service response; sending a valid `X-API-Key` adds that key's tenant-scoped document and vector counts.

## Retrieved chunks are wrong or missing

1. Confirm readiness and inspect `/v1/index/status` as described above. If readiness is false or the index is inconsistent, stop writes and check that the configured collection, embedding model/dimension, Qdrant endpoint, and persisted disk chunks match.
2. Inspect what the serving retriever returns before invoking generation. This endpoint requires a user API key and uses its assigned tenant:

   ```bash
   curl -fsS -X POST "$API_URL/v1/retrieve" \
     -H "X-API-Key: $API_KEY" \
     -H 'Content-Type: application/json' \
     -d '{"query":"<question>","top_k":5,"debug":true}'
   ```

   Read the returned chunk text, ranks, score details, and `timings_ms`. The optional `debug` flag includes per-stage scoring details.
3. Check the source file's parsing and chunk sizes. For a local source file, run:

   ```bash
   uv run python scripts/chunk_report.py path/to/document.pdf
   ```

   The report includes chunk token counts, page coverage, empty pages, sample chunk text, and parser warnings. The parser supports Markdown, text, PDF, DOCX, and HTML; scanned PDFs need OCR preprocessing.
4. Confirm the configured `EMBEDDING_MODEL` matches the model recorded in `index_manifest.json` under the configured storage root. Model or vector-dimension changes require a rebuild.
5. For identifier-heavy questions, compare dense and BM25 scores in debug retrieval output. Verify that the API key belongs to the intended tenant; a caller-supplied `X-Tenant-Id` cannot switch tenants.
6. To run the checked-in retrieval smoke set in an isolated in-memory Qdrant collection (it reads files under `evals/fixtures`, not the live server collection):

   ```bash
   uv run python scripts/retrieval_check.py \
     --questions evals/retrieval_smoke.json --docs evals/fixtures --top-k 5
   ```

## The answer says it cannot answer

First call `/v1/retrieve` with the same question. If the right evidence is absent, follow the retrieval checks above. If the evidence is present, inspect the query response's `answer_status`, `verification`, `debug`, `degraded_reason`, and `timings_ms` fields. `answer_status: insufficient_context` indicates the sufficiency gate declined to answer; do not lower `MIN_DENSE_SCORE` until checking calibration with `uv run python scripts/calibrate_threshold.py --help` and the relevant tests/evaluation. If needed, enable `DEBUG_LOG_PROMPTS` only in a controlled development environment because prompts can contain user documents, then inspect server logs and disable it afterward.

## Empty answer or provider error

Check the HTTP status and response detail, then inspect the API process logs for provider failures. In the workbench Settings, use **Test generation** to check the configured provider, base URL, key, and model. Environment configuration accepts the generic `PROVIDER`, `API_KEY`, `BASE_URL`, and `MODEL` names (also `LLM_PROVIDER`, `LLM_API_KEY`, `LLM_BASE_URL`, and `LLM_MODEL` aliases); keep credentials private. Remote provider URLs must use HTTPS and resolve to public addresses. Local/private endpoints require `ALLOW_PRIVATE_PROVIDER_URLS=true`; link-local, shared CGNAT, and other reserved destinations remain blocked. Verify the selected model is available at the configured endpoint and that the provider accepts its API format. A retrieval-only `/v1/retrieve` success confirms the issue is downstream of retrieval.

## Upload succeeded but search finds nothing

1. Read each row in the `POST /v1/documents` response, especially `status`, `warnings`, `error`, `pages`, and `chunks`. Rejected or duplicate uploads are reported per file.
2. List the tenant's document catalog and inspect the uploaded document's chunks:

   ```bash
   curl -fsS -H "X-API-Key: $API_KEY" "$API_URL/v1/documents"
   curl -fsS -H "X-API-Key: $API_KEY" "$API_URL/v1/documents/<document-id>/chunks"
   ```

3. Compare parsed text with the source using `scripts/chunk_report.py`. For PDF, inspect parser warnings and page coverage; OCR runs only on pages without usable embedded text.
4. Compare the tenant's document and vector counts from authenticated `GET /health`, and review the live index report with an admin key. The app's catalog is disk-backed and Qdrant stores the searchable vectors.

## Slow retrieval or query

Use the response's `timings_ms` breakdown to identify the slow stage. Retrieval `total` includes query embedding; the benchmark also reports embed, dense, BM25, fusion, retrieval, and serialization stages. To benchmark an isolated synthetic corpus locally:

To benchmark retrieval paths and the full agentic query against the golden dataset:

```bash
uv run python scripts/bench_baseline.py --skip-full-query
```

Set a real provider in the environment to include the full-query path.

The script defaults to a local temporary Qdrant index and removes its temporary data on exit. Use `--help` for corpus/model options. If the query's retrieval stages are fast but the full request is slow, check provider latency and generation/retry timings.

## Results change after restart

The app rebuilds its in-process BM25 index from stored chunks at startup and checks the persisted index manifest against the configured embedding model, vector dimension, and chunker version. Inspect `/v1/index/status`, the manifest under the configured storage root, and startup logs. Confirm `EMBEDDING_MODEL`, Qdrant collection/endpoint, and storage root did not change. Do not delete or regenerate storage as a first diagnostic step.

## Qdrant errors or inconsistent index

Check that Qdrant is reachable at the configured `QDRANT_HOST` and `QDRANT_PORT`, and that the configured collection has the embedding dimension expected by `EMBEDDING_MODEL`. With Docker Compose, the supported local start is:

```bash
docker compose up -d qdrant
docker compose ps qdrant
```

Check mounted storage and Qdrant client/server versions if the service is reachable but reports collection or protocol errors. If the index is inconsistent, stop ingestion and preserve the disk chunks before rebuilding. The CLI rebuild replaces the configured collection unless `--resume` is used; it prompts for confirmation unless `--yes` is supplied:

```bash
uv run python scripts/reindex.py
```

Do not use `--yes` without confirming the target collection and having a recoverable copy of the document storage. After rebuilding, check `/health/ready` and `/v1/index/status` again. `/v1/reindex` is the admin API equivalent and also replaces the active index.

## Qdrant backends: server vs embedded `qdrant_local`

The backend is explicit via `VECTOR_BACKEND` (`qdrant` or `qdrant_local`, default `qdrant`); there is no automatic fallback between them (`packages/core/settings.py`; `docs/adr/0017-explicit-qdrant-backends.md`). Client construction follows the same split in the app (`services/rag_engine/routers/api.py`, `_build_services`) and in the scripts (`scripts/reindex.py`, `scripts/ingest_folder.py`). Switching `VECTOR_BACKEND` does not copy data between stores; rebuild into the target backend from the disk chunks (see the reindex sequence below).

**Server (`VECTOR_BACKEND=qdrant`)**

- A separate Qdrant process reached at `QDRANT_HOST`:`QDRANT_PORT` (defaults `localhost:6333`; `.env.example`). The supported local start is `docker compose up -d qdrant` (see "Qdrant errors or inconsistent index" above).
- Payload indexes are real: `ensure_collection` (`services/ingestion/vector_store.py`) creates keyword payload indexes on `document_id`, `tenant_id`, and `filename` with `wait=True`, and the collection reports cosine vectors of the configured dimension. The ops status endpoint reports `payload_indexes: true` in this mode (`services/rag_engine/routers/ops.py`, `_storage_layout`).
- Use server mode when more than one process must share one index, or when payload indexes must exist in the store itself.

**Embedded (`VECTOR_BACKEND=qdrant_local`)**

- An in-process client over the `QDRANT_LOCAL_PATH` directory (default `storage/qdrant`), or `:memory:` when the path is exactly `:memory:`. No server or network endpoint is involved. The test suite forces this mode (`tests/conftest.py` sets `VECTOR_BACKEND=qdrant_local` and `QDRANT_LOCAL_PATH=:memory:`).
- Payload indexes are ignored: `ensure_collection` logs "Embedded Qdrant (qdrant_local) ignores payload indexes; filters still work but scan every point", and the ops status endpoint reports `payload_indexes: false`. Tenant/document filters are still applied (`tests/test_qdrant_store.py`); the difference is scan cost, not results.
- The embedded store path is single-process: the pinned client (`qdrant-client==1.11.3` in `pyproject.toml`) takes an exclusive, non-blocking lock on `<path>/.lock` and fails a second opener with "already accessed by another instance of Qdrant client. If you require concurrent access, use Qdrant server instead." Run one API process per path, and stop the app before opening the same path from a script.
- Use embedded mode for single-process local development and tests.

Server-only behaviour is covered by `tests/test_qdrant_server_parity.py`, which runs against a real server when `QDRANT_URL` is set (dedicated `qdrant-parity` CI job) and skips otherwise.

### Tenant-namespaced point ids: one-time reindex migration

Qdrant point ids now use the `tenant_v2` scheme (`point_id_scheme` in `index_manifest.json`): the id is derived from `tenant_id` and `chunk_id` together, so the same chunk id ingested under two tenants produces two different points. Chunk ids themselves are unchanged (disk chunk JSON, citations, and manifest formats keep the same chunk ids); only the Qdrant point ids change. Disk chunk JSON remains authoritative, and a rebuild re-embeds from it.

Existing points keep their old (pre-tenant) ids until migrated. Search is unaffected meanwhile (tenant filtering uses the payload, not the point id), but a manifest written before this change carries no `point_id_scheme`, reads as `legacy`, and fails the consistency check, so readiness stays blocked until the index is rebuilt or re-ingested. Two migration paths:

- **Per document (self-healing):** re-ingesting a whole document writes its points under the new ids and purges that tenant/document's stale legacy points, so one document migrates at a time.
- **Full migration:** stop ingestion and API writes, back up `storage/`, then rebuild with the admin `POST /v1/reindex` or `uv run python scripts/reindex.py` (without `--resume`; the non-resume rebuild replaces the collection and writes a manifest recording `tenant_v2`). Do not `--resume` a rebuild that was started before the upgrade.

After the rebuild, verify `/health/ready` and `/v1/index/status`: the Qdrant count must equal the disk chunk count and the manifest must report `point_id_scheme: tenant_v2` before resuming writes.

### Changing embedding model or vector dimension

The persisted manifest gates readiness: `check_consistency` (`services/ingestion/manifest.py`) fails on model, dimension, chunker, parser, or normalizer mismatch against `index_manifest.json`, and queries are blocked while it fails. `scripts/reindex.py` also refuses to run when the embedder does not match the configured `EMBEDDING_MODEL`/`QDRANT_VECTOR_DIM`.

Collection recreation is gated by `MERIDIAN_QDRANT_ALLOW_RECREATE` (`services/ingestion/vector_store.py`, `RECREATE_ENV`): when `ensure_collection` finds an existing collection whose vectors are not unnamed cosine vectors of the configured dimension, it raises `IndexMismatchError` and refuses to drop it ("Refusing to recreate a collection that may hold vectors. Set MERIDIAN_QDRANT_ALLOW_RECREATE=1 only if dropping them is intended."). With the variable set to `1`, `true`, `yes`, or `on`, it logs a warning, deletes the collection, and recreates it empty. This gate only guards the app-side `ensure_collection` path; `scripts/reindex.py` without `--resume` deletes the collection itself after confirmation and never consults the variable. The gate permits dropping; it does not re-embed anything, and the manifest gate above still blocks queries until a rebuild writes a matching manifest.

Safe migration sequence when changing model or dimension:

1. Stop ingestion and API writes (`scripts/reindex.py` and `POST /v1/reindex` both require this).
2. Back up `storage/` and the app database together (see "Backup and restore persistent state" below). The disk chunks are the rebuild source: reindex recomputes vectors from them (`docs/adr/0015-qdrant-vector-authority.md`), so a Qdrant-only copy cannot rebuild the catalog, review queue, or answer records.
3. Set `EMBEDDING_MODEL` and `QDRANT_VECTOR_DIM` to the new pair in every environment that runs the app, so the embedder, the collection check, and the manifest agree.
4. Rebuild with `uv run python scripts/reindex.py` (confirm the target collection before using `--yes`), or the admin `POST /v1/reindex`. A non-resume rebuild invalidates `index_manifest.json` before replacing vectors, re-embeds from the disk chunks in batches, verifies the final count against disk, and writes the new manifest. An interrupted rebuild can continue with `--resume` only while the checkpoint provenance (chunk fingerprint, model, dimension, chunker version, collection) is unchanged.
5. Do not use `MERIDIAN_QDRANT_ALLOW_RECREATE=1` as a substitute for the rebuild. If an app startup must recreate an incompatible collection, set it only for that startup and unset it immediately afterwards, then complete steps 1-4 so vectors and the manifest are regenerated.
6. Verify `/health/ready` and `/v1/index/status` (counts healed, manifest consistent) before resuming writes.

## Backup and restore persistent state

Two paths hold state that cannot be rebuilt: `storage/` (the original disk chunks plus the FastEmbed cache and local Qdrant data when embedded mode is used) and the SQLite app database `verified_rag.db` (documents, chunks, review queue, answers). Qdrant can rebuild vectors from the disk chunks, but it cannot rebuild the disk chunks themselves, the catalog, the review queue, or answer records. Back both paths up together.

The image declares `/app/storage` as a volume and defaults `DATABASE_URL` to `sqlite+aiosqlite:////app/storage/verified_rag.db`, so one named volume covers both paths. A `DATABASE_URL` supplied at runtime overrides that default, including one from `--env-file`; keep it out of `.env` or point it at the volume. Use a named volume instead of the anonymous volume Docker creates by default:

```bash
export MERIDIAN_IMAGE=meridian:latest
export MERIDIAN_CONTAINER=meridian
export MERIDIAN_VOLUME=meridian-data

docker run -d --name "$MERIDIAN_CONTAINER" \
  -v "$MERIDIAN_VOLUME:/app/storage" \
  -p 8000:8000 \
  --env-file .env \
  -e DATABASE_URL=sqlite+aiosqlite:////app/storage/verified_rag.db \
  "$MERIDIAN_IMAGE"
```

`-e` wins over `--env-file`, so the app DB stays inside the volume even if `.env` carries another `DATABASE_URL` (for example a Langfuse database). If you intentionally point `DATABASE_URL` elsewhere, back up that location too.

### Backup

A quiesced backup is the safe option: it archives a consistent copy of both paths. The archive is written to a `.partial` name and renamed only after `tar` succeeds, and the container is restarted whether or not the backup worked.

```bash
STAMP=$(date +%Y%m%d-%H%M%S)
BACKUP="meridian-backup-$STAMP.tar.gz"
WAS_RUNNING=$(docker inspect -f '{{.State.Running}}' "$MERIDIAN_CONTAINER")
docker stop "$MERIDIAN_CONTAINER" >/dev/null 2>&1 || true
if docker run --rm \
  -v "$MERIDIAN_VOLUME:/data:ro" \
  -v "$PWD":/backup \
  --entrypoint tar "$MERIDIAN_IMAGE" \
  -czf "/backup/$BACKUP.partial" -C /data .; then
  mv "$BACKUP.partial" "$BACKUP"
else
  rm -f "$BACKUP.partial"
  echo "backup failed; no archive kept" >&2
fi
if [ "$WAS_RUNNING" = true ]; then docker start "$MERIDIAN_CONTAINER" >/dev/null; fi
test -f "$BACKUP" || exit 1
```

The archive is created by the container's root user. Renaming and deleting it from the host works because the directory is writable by you, but use `sudo` if you need to inspect or modify its contents from the host.

If the service cannot be stopped, at least take a consistent SQLite copy with the online backup API. The snippet reads the configured `DATABASE_URL` inside the container, so it follows an overridden DB location; it rejects a non-SQLite URL before touching any file, and the copy and cleanup steps run only if it succeeds. It does not cover files changing under `storage/`:

```bash
DB_BAK=$(docker exec "$MERIDIAN_CONTAINER" python -c "import os, sqlite3; url=os.environ.get('DATABASE_URL','sqlite+aiosqlite:////app/storage/verified_rag.db'); scheme=url.split(':',1)[0]; assert scheme.startswith('sqlite'), f'unsupported DATABASE_URL scheme: {scheme}'; path=url.split('///',1)[1]; bak=path+'.bak'; s=sqlite3.connect(path); d=sqlite3.connect(bak); s.backup(d); d.close(); s.close(); print(bak)") && \
docker cp "$MERIDIAN_CONTAINER:$DB_BAK" "./$(basename "$DB_BAK").$(date +%Y%m%d-%H%M%S)" && \
docker exec "$MERIDIAN_CONTAINER" rm -f "$DB_BAK"
```

### Restore

Restoring replaces the whole volume, so take a fresh backup of the current state first. The command stops if the archive is missing or fails an integrity listing, and it deletes the volume contents only after both checks pass. The container is restarted only when the extraction succeeds.

```bash
BACKUP=$(ls -1t meridian-backup-*.tar.gz | head -1)
test -n "$BACKUP" && test -f "$BACKUP" || { echo "no backup archive found" >&2; exit 1; }
docker stop "$MERIDIAN_CONTAINER" >/dev/null 2>&1 || true
if ! docker run --rm -e BACKUP="$BACKUP" \
  -v "$MERIDIAN_VOLUME:/data" \
  -v "$PWD":/backup \
  --entrypoint sh "$MERIDIAN_IMAGE" \
  -c 'test -f "/backup/$BACKUP" || exit 1; tar -tzf "/backup/$BACKUP" >/dev/null || exit 1; find /data -mindepth 1 -delete; tar -xzf "/backup/$BACKUP" -C /data'; then
  echo "restore failed; inspect the volume before restarting the service" >&2
  exit 1
fi
docker start "$MERIDIAN_CONTAINER" >/dev/null
```

Verify the restored service:

```bash
curl -fsS http://localhost:8000/health/ready
curl -fsS -H "X-API-Key: $ADMIN_API_KEY" http://localhost:8000/v1/index/status
curl -fsS -H "X-API-Key: $API_KEY" http://localhost:8000/v1/documents
```

For a host install without Docker, stop the API and archive the same two paths:

```bash
tar -czf "meridian-state-$(date +%Y%m%d-%H%M%S).tar.gz" storage verified_rag.db
```

Restore by stopping the API and extracting the archive in the project root.

## Known limitations

- Single-process contract: BM25 and document indexes plus purge caches live in process memory. Run one app process per storage/Qdrant target; do not run multiple workers against the same index.
- Concurrent write and query can race on the dirty flush: an in-flight flush can overwrite a concurrent mutation, dropping the update. Tracked in #268.
- `/v1/index/status` may lag dirty lexical state until the next retrieve flushes pending BM25 updates. Tracked in #268.
- Scale numbers were measured at 1-chunk documents (1,000 chunks), not the 10-chunk/document mix assumed by the #20 budget.
- `README.md` "Behaviour and limits" lists the rest (approximate token counts, lexical-only guardrails, in-process metrics/traces resetting on restart).

## Useful local commands

```bash
make help
make up
make ingest DIR=sample_docs
make retrieval-check
make eval
```

`make ingest` adds files from the chosen directory to the configured storage and Qdrant collection. The retrieval smoke check creates its own temporary in-memory collection. `make eval` runs the golden retrieval evaluation; it is separate from live API data. Avoid `make reindex` unless intentionally replacing the configured vector collection from disk-backed chunks.
