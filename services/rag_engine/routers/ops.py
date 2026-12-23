"""Operations router: health probes, metrics, and index inspection/rebuild.

Split out of :mod:`services.rag_engine.routers.api`. Shared service singletons
are resolved through the aggregation module at call time via :class:`LiveRef`,
so the test suite's monkeypatches on ``routers.api`` keep taking effect.
"""

import asyncio
from pathlib import Path

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel

from packages.core.config import get_settings
from packages.core.models import IndexStatusResponse, RelationalIndexStatus
from services.ingestion.manifest import check_consistency
from services.ingestion.storage import get_default_storage_root
from services.rag_engine.deps import require_admin, require_user
from services.rag_engine.index_inspector import build_index_status
from services.rag_engine.routers._state import (
    graph_store_ref,
    ingestion_pipeline_ref,
    retriever_ref,
    tracer_ref,
    vector_store_ref,
)

router = APIRouter()


class StorageLayout(BaseModel):
    """Where ingested artifacts live, and how the vector store is running."""

    vector_backend: str
    qdrant_path: str | None = None
    payload_indexes: bool
    root: str
    directories: dict[str, str]


class OpsIndexStatus(IndexStatusResponse):
    """Index status plus the storage layout the Ops surface reports."""

    storage: StorageLayout | None = None


# Relational tables that no active path writes. Ingestion persists disk JSON
# plus Qdrant/BM25 and never opens a SQL session; query/retrieval only read
# review flags; nothing creates extracted fields or answers/claims/citations.
# Counting these tables only ever reported an empty database after a
# successful ingest, so the Ops presentation omits them instead of claiming
# live corpus state that does not exist there.
_LEGACY_RELATIONAL_TABLES = frozenset(
    {
        "answers",
        "chunks",
        "citations",
        "claims",
        "documents",
        "extracted_fields",
        "review_items",
    }
)
_LEGACY_RELATIONAL_DETAIL = (
    "Relational tables are not populated on the active ingest/query path "
    "(disk JSON plus Qdrant/BM25 are authoritative), so legacy relational "
    "tables are omitted instead of being reported as an empty live database."
)


def _without_legacy_relational_tables(
    relational: RelationalIndexStatus,
) -> RelationalIndexStatus:
    """Drop legacy relational tables from the live index presentation."""
    if relational.is_fallback:
        return relational
    tables = [
        table for table in relational.tables if table.name not in _LEGACY_RELATIONAL_TABLES
    ]
    if len(tables) == len(relational.tables):
        return relational
    return RelationalIndexStatus(
        dialect=relational.dialect,
        tables=tables,
        total_rows=sum(table.row_count for table in tables),
        is_fallback=False,
        detail=_LEGACY_RELATIONAL_DETAIL,
    )

# Resolve shared services through the aggregation module at call time so tests
# that rebind ``routers.api.<name>`` are honoured.
vector_store = vector_store_ref
graph_store = graph_store_ref
ingestion_pipeline = ingestion_pipeline_ref
retriever = retriever_ref
tracer = tracer_ref


def _storage_layout() -> StorageLayout | None:
    """Reads the storage layout and vector backend from the live wiring.

    Embedded Qdrant (``qdrant_local``) ignores payload indexes, so the mode has
    to be visible where operators look. Never raises: Ops must keep answering.
    """
    try:
        settings = get_settings()
        storage = getattr(ingestion_pipeline, "storage", None)
        root = Path(getattr(storage, "root_dir", None) or get_default_storage_root())
        directories = {
            "documents": Path(getattr(storage, "docs_dir", root / "documents")),
            "metadata": Path(getattr(storage, "meta_dir", root / "metadata")),
            "chunks": Path(getattr(storage, "chunks_dir", root / "chunks")),
            "originals": Path(getattr(storage, "originals_dir", root / "originals")),
        }
        embedded = settings.vector_backend == "qdrant_local"
        return StorageLayout(
            vector_backend=settings.vector_backend,
            qdrant_path=settings.qdrant_local_path if embedded else None,
            payload_indexes=not embedded,
            root=str(root),
            directories={name: str(path) for name, path in directories.items()},
        )
    except Exception:  # noqa: BLE001 - storage detail must never break Ops
        return None


def _graph_status() -> str:
    """Coarse graph backend state: disabled, ok, degraded or fallback.

    ``disabled`` is not an outage: the graph was not requested. Never raises,
    because health must always answer.
    """
    try:
        return str(getattr(graph_store, "backend_status", "unknown"))
    except Exception:  # noqa: BLE001
        return "unknown"


@router.get("/health/live")
async def health_live():
    """Process liveness: the app is up and serving."""
    return {"alive": True}


@router.get("/health/ready")
async def health_ready(request: Request):
    """Return the serving-readiness bit plus the graph backend state."""
    graph = _graph_status()
    try:
        qdrant_health = await asyncio.to_thread(vector_store.health)
        consistency = getattr(request.app.state, "index_consistency", None)
        index_ok = consistency.ok if consistency is not None else False
        embedder = getattr(ingestion_pipeline, "embedder", None)
        ready = qdrant_health.get("status") == "ready" and index_ok and embedder is not None
        return {"ready": bool(ready), "graph": graph}
    except Exception:  # noqa: BLE001
        return {"ready": False, "graph": graph}


async def _count_vector_chunks(store, tenant_id: str) -> int:
    try:
        return await asyncio.to_thread(store.count, tenant_id=tenant_id)
    except Exception:  # noqa: BLE001
        return 0


@router.get("/health")
async def health_check(
    request: Request,
    x_api_key: str | None = Header(None, alias="X-API-Key"),
    x_tenant_id: str | None = Header(None, alias="X-Tenant-Id"),
):
    response = {"status": "healthy", "service": "meridian-rag-engine"}
    if x_api_key is None:
        return response

    tenant_id = await require_user(x_api_key=x_api_key, x_tenant_id=x_tenant_id)
    return {
        **response,
        "graph": _graph_status(),
        # Non-admin storage summary on this already user-accessible response:
        # backend mode only (never paths or secrets) beside the tenant-scoped
        # live counts below, which any authenticated user already receives.
        "vector_backend": get_settings().vector_backend,
        # Live count, same source as /v1/documents - a boot-time snapshot went stale on ingest.
        "storage_documents": len(
            await asyncio.to_thread(ingestion_pipeline.get_documents, tenant_id=tenant_id)
        ),
        "vector_chunks": await _count_vector_chunks(vector_store, tenant_id=tenant_id),
        "services": request.app.state.service_status,
    }


@router.get("/v1/metrics")
async def get_metrics(tenant_id: str = Depends(require_admin)):
    """Returns aggregated token usage and cost metrics."""
    return tracer.get_tenant_metrics(tenant_id)


@router.get("/v1/index/status", response_model=OpsIndexStatus)
async def get_index_status(tenant_id: str = Depends(require_admin)):
    """Inspects the live index and storage state behind every subsystem.

    Always answers 200 (given valid auth) - a down backend is reported as a
    degraded fallback, because describing degraded state is the point.
    """
    # Same session factory the rest of the platform uses; no new client is built.
    from packages.core.db import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        status = await build_index_status(
            vector_store=vector_store,
            graph_store=graph_store,
            retriever=retriever,
            db=db,
        )
    status.relational = _without_legacy_relational_tables(status.relational)
    return OpsIndexStatus(**status.model_dump(), storage=_storage_layout())


@router.post("/v1/reindex")
async def reindex_endpoint(request: Request, tenant_id: str = Depends(require_admin)):
    """Rebuilds the vector index from disk chunk records (stop ingestion first)."""
    try:
        manifest = await asyncio.to_thread(ingestion_pipeline.reindex_all)
    except Exception as error:
        raise HTTPException(status_code=500, detail=f"Reindex failed: {error}") from error
    disk_chunks = len(ingestion_pipeline.storage.load_all_chunks())
    request.app.state.index_consistency = await asyncio.to_thread(
        check_consistency,
        request.app.state.settings,
        await asyncio.to_thread(vector_store.count),
        disk_chunks,
    )
    if getattr(request.app.state, "use_legacy_services", False):
        # Legacy singleton mirror lives on the aggregation module.
        from services.rag_engine.routers import api as _api

        _api._index_consistency = request.app.state.index_consistency
    retriever.update_chunks(vector_store.get_all_chunks(None))
    return {
        "status": "reindexed",
        "chunk_count": manifest.chunk_count,
        "embedding_model": manifest.embedding_model,
        "consistent": request.app.state.index_consistency.ok,
    }
