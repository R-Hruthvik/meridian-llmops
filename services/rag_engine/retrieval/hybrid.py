"""Hybrid retriever: dense Qdrant search plus disk-backed BM25, fused with RRF.

Dense hits are materialized from Qdrant payloads; BM25-only hits are
materialized from the disk-record chunks the BM25 index was built from. A
chunk is never dropped because it is missing from some local vector cache,
and any Qdrant failure raises instead of silently degrading.
"""

import threading
import time
from dataclasses import dataclass, field
from typing import Any

from packages.core.models import Chunk, default_retrieval_top_k
from services.ingestion.embedder import Embedder
from services.ingestion.vector_store import QdrantChunkStore
from services.rag_engine.retrieval.bm25 import BM25Index
from services.rag_engine.retrieval.fusion import DEFAULT_RRF_K, reciprocal_rank_fusion

# Multiplier applied to the final score of chunks a reviewer rejected or corrected
# (issue #67). They keep their content but lose ranking authority.
FLAGGED_CHUNK_PENALTY = 0.5

# Floor for the per-stage candidate pool; the pool is max(pool_min, 4 * top_k).
DEFAULT_POOL_MIN = 20
_MAX_SESSION_ENTRIES = 256
_MAX_SESSION_CHUNKS = 256


@dataclass(frozen=True)
class RankedChunk:
    """A retrieved chunk with its final rank and per-stage score breakdown."""

    chunk: Chunk
    rank: int
    scores: dict[str, Any] = field(default_factory=dict)

    @property
    def score(self) -> float:
        return float(self.scores.get("final") or 0.0)

    @property
    def chunk_id(self) -> str:
        return self.chunk.id

    @property
    def filename(self) -> str:
        return self.chunk.metadata.get("filename") or self.chunk.metadata.get("source") or ""

    @property
    def page_start(self) -> int | None:
        page = self.chunk.metadata.get("page_start")
        return page if page is not None else self.chunk.metadata.get("page")

    @property
    def heading_path(self) -> str:
        return self.chunk.section_heading or ""

    @property
    def group_key(self) -> tuple[str, str]:
        return HybridRetriever.group_key(self.chunk)

    @property
    def group(self) -> str:
        document_id, heading = self.group_key
        return f"{document_id}::{heading}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "chunk_id": self.chunk.id,
            "document_id": self.chunk.document_id,
            "filename": self.filename,
            "title": self.chunk.metadata.get("title", ""),
            "page_start": self.page_start,
            "heading_path": self.heading_path,
            "group_key": list(self.group_key),
            "group": self.group,
            "text": self.chunk.text,
            "score": self.score,
            "retrieval_method": "hybrid",
            "scores": self.scores,
        }


@dataclass(frozen=True)
class RetrievalResult:
    """Ranked chunks plus per-stage timings and the effective retrieval parameters.

    `chunks` is already cut to top_k. `params` records what the run actually used:
    top_k, pool, rrf_k, rerank, review_penalty, expand_adjacent, adjacent_window
    and min_dense_score.
    """

    query: str
    top_k: int
    chunks: list[RankedChunk] = field(default_factory=list)
    timings_ms: dict[str, float] = field(default_factory=dict)
    params: dict[str, Any] = field(default_factory=dict)


class HybridRetriever:
    """Fuses dense vector search and BM25 sparse search with reciprocal rank fusion.

    Defaults: ``rrf_k=DEFAULT_RRF_K`` (60, the standard RRF constant) and
    ``pool_min=DEFAULT_POOL_MIN`` (20). Each stage fetches
    ``pool = max(pool_min, 4 * top_k)`` candidates before fusion, so the pool is
    20 up to ``top_k=5`` and ``4 * top_k`` above it.
    """

    def __init__(
        self,
        embedder: Embedder | None,
        vector_store: QdrantChunkStore,
        bm25_index: BM25Index | None = None,
        rrf_k: int = DEFAULT_RRF_K,
        pool_min: int = DEFAULT_POOL_MIN,
        reranker: Any | None = None,
        tracer: Any | None = None,
    ):
        self.embedder = embedder
        self.vector_store = vector_store
        self.bm25_index = bm25_index if bm25_index is not None else BM25Index()
        self.rrf_k = rrf_k
        self.pool_min = pool_min
        self.reranker = reranker
        self.tracer = tracer
        self._bm25_lock = threading.Lock()
        self._embed_lock = threading.Semaphore(2)
        self._session_chunks: dict[str, list[str]] = {}  # session_id -> list of chunk_ids seen
        self._session_lock = threading.Lock()
        self._dirty_tenants: set[str] = set()
        self._dirty_lock = threading.Lock()
        self._dirty_generation: dict[str, int] = {}
        self._dirty_generation_counter = 0

    def update_chunks(
        self,
        chunks: list[Chunk],
        tenant_id: str | None = None,
        *,
        _expected_generation: int | None = None,
    ) -> None:
        """Refresh the lexical corpus from the caller's chunk records.

        With ``tenant_id=None`` this is the legacy full-corpus rebuild used
        at startup/ops reindex: the corpus is replaced and partitioned by
        each chunk's tenant metadata. With a tenant, ``chunks`` replaces
        only that tenant's partition (the caller's complete corpus for the
        tenant) and every other tenant's BM25 index stays untouched, so a
        single-tenant upload never rebuilds other tenants.
        """
        with self._bm25_lock:
            index = self.bm25_index
            update = getattr(index, "update_chunks", None)
            if callable(update):
                update(chunks, tenant_id=tenant_id)
            else:  # foreign index object without tenant support: legacy replace
                self.bm25_index = BM25Index(chunks)
        with self._dirty_lock:
            if tenant_id is None:
                self._dirty_tenants.clear()
                self._dirty_generation.clear()
            else:
                tenant = str(tenant_id)
                current = self._dirty_generation.get(tenant)
                if _expected_generation is None or current == _expected_generation:
                    self._dirty_tenants.discard(tenant)
                    self._dirty_generation.pop(tenant, None)

    def mark_tenant_dirty(self, tenant_id: str) -> None:
        """Defer this tenant's lexical refresh until the next retrieve (#264).

        Ingest endpoints mark instead of rebuilding per request, so a burst
        of uploads pays one O(corpus) BM25 rebuild, not one per request.
        """
        tenant = str(tenant_id)
        with self._dirty_lock:
            self._dirty_tenants.add(tenant)
            self._dirty_generation_counter += 1
            self._dirty_generation[tenant] = self._dirty_generation_counter

    def _flush_dirty_tenants(self) -> None:
        with self._dirty_lock:
            if not self._dirty_tenants or self.vector_store is None:
                return
            dirty = {tenant: self._dirty_generation.get(tenant, 0) for tenant in self._dirty_tenants}
        for tenant, gen in sorted(dirty.items()):
            self.update_chunks(
                self.vector_store.get_all_chunks(tenant),
                tenant_id=tenant,
                _expected_generation=gen,
            )

    def record_session_chunks(self, session_id: str, chunk_ids: list[str]) -> None:
        """Record chunks seen in a session for grouping bias."""
        if not session_id:
            return
        with self._session_lock:
            existing = self._session_chunks.setdefault(session_id, [])
            for cid in chunk_ids:
                if cid not in existing:
                    existing.append(cid)
            if len(existing) > _MAX_SESSION_CHUNKS:
                del existing[: len(existing) - _MAX_SESSION_CHUNKS]
            # bound total sessions (drop oldest)
            self._session_chunks[session_id] = existing
            while len(self._session_chunks) > _MAX_SESSION_ENTRIES:
                self._session_chunks.pop(next(iter(self._session_chunks)))

    def session_chunks(self, session_id: str) -> list[str]:
        """Return chunks seen in a session."""
        if not session_id:
            return []
        with self._session_lock:
            return list(self._session_chunks.get(session_id, []))

    @staticmethod
    def group_key(chunk: Any) -> tuple[str, str]:
        """Grouping key for session-aware chunk grouping: (document_id, heading_path)."""
        heading = None
        if hasattr(chunk, "metadata") and isinstance(chunk.metadata, dict):
            heading = chunk.metadata.get("heading_path")
        if heading is None:
            heading = getattr(chunk, "section_heading", None)
        return (str(getattr(chunk, "document_id", "")), str(heading or ""))

    def session_groups(self, session_id: str) -> set[tuple[str, str]]:
        """Return the (document_id, heading_path) groups touched in a session."""
        groups: set[tuple[str, str]] = set()
        for chunk_id in self.session_chunks(session_id):
            chunk = self.bm25_index.chunk_of(chunk_id)
            if chunk is not None:
                groups.add(self.group_key(chunk))
        return groups

    def adjacent_chunks(self, chunk: Any, window: int = 1) -> list[Chunk]:
        """Chunks from the same document adjacent to ``chunk`` by chunk_index."""
        pool = list(getattr(self.bm25_index, "chunks", []) or [])
        target_doc = getattr(chunk, "document_id", None)
        target_index = getattr(chunk, "chunk_index", None)
        if target_index is None and hasattr(chunk, "metadata"):
            target_index = (chunk.metadata or {}).get("chunk_index")
        try:
            target_index = int(str(target_index))
        except (TypeError, ValueError):
            return []
        result: list[Chunk] = []
        for other in pool:
            if getattr(other, "id", None) == getattr(chunk, "id", None):
                continue
            if getattr(other, "document_id", None) != target_doc:
                continue
            other_index = getattr(other, "chunk_index", None)
            if other_index is None and hasattr(other, "metadata"):
                other_index = (other.metadata or {}).get("chunk_index")
            try:
                other_index = int(str(other_index))
            except (TypeError, ValueError):
                continue
            if 0 < abs(other_index - target_index) <= max(1, int(window)):
                result.append(other)
        result.sort(key=lambda item: int(getattr(item, "chunk_index", 0) or 0))
        return result

    def neighbors(self, chunk: Any, window: int = 1) -> list[Chunk]:
        return self.adjacent_chunks(chunk, window=window)

    def surrounding_chunks(self, chunk: Any, window: int = 1) -> list[Chunk]:
        return self.adjacent_chunks(chunk, window=window)

    def expand_adjacent(self, chunks: list[Any], window: int = 1) -> list[Any]:
        """Expand a list of chunks with adjacent chunks from the same document."""
        expanded: list[Any] = list(chunks or [])
        seen_ids = {getattr(item, "id", None) for item in expanded}
        for chunk in list(chunks or []):
            for neighbor in self.adjacent_chunks(chunk, window=window):
                if neighbor.id in seen_ids:
                    continue
                seen_ids.add(neighbor.id)
                expanded.append(neighbor)
        expanded.sort(
            key=lambda item: (
                str(getattr(item, "document_id", "")),
                int(getattr(item, "chunk_index", 0) or 0),
            )
        )
        return expanded

    def expand_adjacent_chunks(self, chunks: list[Any], window: int = 1) -> list[Any]:
        return self.expand_adjacent(chunks, window=window)

    def expand_with_adjacent(self, chunks: list[Any], window: int = 1) -> list[Any]:
        return self.expand_adjacent(chunks, window=window)

    def expand_neighbors(self, chunks: list[Any], window: int = 1) -> list[Any]:
        return self.expand_adjacent(chunks, window=window)

    def group_chunks(self, chunks: list[Any] | None = None) -> dict[tuple[str, str], list[Any]]:
        pool = chunks if chunks is not None else list(getattr(self.bm25_index, "chunks", []) or [])
        groups: dict[tuple[str, str], list[Any]] = {}
        for chunk in pool:
            groups.setdefault(self.group_key(chunk), []).append(chunk)
        return groups

    def group_by_document_and_heading(self, chunks: list[Any] | None = None) -> dict[tuple[str, str], list[Any]]:
        return self.group_chunks(chunks)

    def groups(self, chunks: list[Any] | None = None) -> dict[tuple[str, str], list[Any]]:
        return self.group_chunks(chunks)

    def expand(self, chunks: list[Any], window: int = 1) -> list[Any]:
        return self.expand_adjacent(chunks, window=window)

    def expand_context(self, chunks: list[Any], window: int = 1) -> list[Any]:
        return self.expand_adjacent(chunks, window=window)

    def expand_chunk(self, chunk: Any, window: int = 1) -> list[Any]:
        return [chunk] + self.adjacent_chunks(chunk, window=window)

    def prefer_same_session(self, chunks: list[Any], session_id: str) -> list[Any]:
        seen_groups = self.session_groups(session_id)
        seen = set(self.session_chunks(session_id))
        return sorted(
            chunks or [],
            key=lambda chunk: (
                0 if (chunk.id in seen or self.group_key(chunk) in seen_groups) else 1,
            ),
        )

    def remove_chunks(self, chunk_ids: list[str]) -> None:
        """Evict chunks from the lexical index when their documents are deleted."""
        with self._bm25_lock:
            self.bm25_index.remove_chunks(chunk_ids)

    def remove_document(self, tenant_id: str, document_id: str) -> None:
        """Evict one tenant's document from the lexical index only.

        Other tenants keep their BM25 index objects untouched, so a delete
        in tenant A cannot rebuild or evict tenant B's chunks, even when
        both tenants hold a document with the same id.
        """
        with self._bm25_lock:
            self.bm25_index.remove_document(tenant_id, document_id)

    def pool_size(self, top_k: int) -> int:
        """Per-stage candidate pool for ``top_k``: ``max(pool_min, 4 * top_k)``."""
        return max(self.pool_min, 4 * int(top_k))

    def retrieve(
        self,
        query: str,
        top_k: int | None = None,
        tenant_id: str = "default",
        debug: bool = False,
        flagged_chunk_ids: set[str] | None = None,
        session_id: str | None = None,
        expand_adjacent: bool = False,
        adjacent_window: int = 1,
        adjacent_expansion: bool = False,
        expand_neighbors: bool = False,
        include_neighbors: bool = False,
        neighbor_window: int = 1,
        rerank: bool | None = None,
        min_dense_score: float = 0.0,
        **kwargs: Any,
    ) -> RetrievalResult:
        _expand = bool(
            expand_adjacent
            or adjacent_expansion
            or expand_neighbors
            or include_neighbors
            or kwargs.get("expand", False)
            or kwargs.get("expansion", False)
            or kwargs.get("expand_adjacent_chunks", False)
        )
        _window = adjacent_window or neighbor_window or kwargs.get("window") or kwargs.get("adjacent_window") or 1
        try:
            _window = int(_window)
        except (TypeError, ValueError):
            _window = 1
        _window = max(_window, 1)
        # Dense floor; 0 disables. The /v1/retrieve endpoint passes the
        # effective configured floor explicitly, so other callers (agent,
        # evals) keep the historical unfiltered behaviour by default.
        floor = max(0.0, float(min_dense_score or 0.0))
        if top_k is None:
            top_k = default_retrieval_top_k()
        pool = self.pool_size(top_k)
        self._flush_dirty_tenants()
        # None follows the configured reranker; False disables it for this call.
        reranker = self.reranker if rerank is not False else None
        timings: dict[str, float] = {
            name: 0.0 for name in ("embed", "dense", "bm25", "fusion", "rerank")
        }
        started = time.perf_counter()

        stage = time.perf_counter()
        if self.embedder is None:
            raise RuntimeError("Embedder must be initialized at startup or explicitly injected")
        with self._embed_lock, self._span("embed_query", tenant_id=tenant_id):
            query_vector = self.embedder.embed_query(query)
        timings["embed"] = _ms(stage)

        stage = time.perf_counter()
        with self._span("dense_search", tenant_id=tenant_id):
            dense_hits = self.vector_store.search(query_vector, k=pool, tenant_id=tenant_id)
        timings["dense"] = _ms(stage)

        stage = time.perf_counter()
        with self._bm25_lock:
            bm25_index = self.bm25_index
        with self._span("bm25_search", tenant_id=tenant_id):
            sparse_results = bm25_index.search(query, top_k=pool, tenant_id=tenant_id)
        timings["bm25"] = _ms(stage)

        stage = time.perf_counter()
        with self._span("fusion", tenant_id=tenant_id):
            fused = reciprocal_rank_fusion(
                [(hit.chunk.id, hit.score) for hit in dense_hits],
                [(result.chunk_id, result.score) for result in sparse_results],
                k=self.rrf_k,
            )
        timings["fusion"] = _ms(stage)

        dense_by_id = {hit.chunk.id: hit for hit in dense_hits}
        candidates: list[tuple[Chunk, dict[str, Any]]] = []
        for candidate in fused:
            chunk: Chunk | None = None
            dense_hit = dense_by_id.get(candidate.chunk_id)
            if dense_hit is not None:
                chunk = dense_hit.chunk
            else:
                # BM25-only hit: materialize from the disk-record corpus.
                chunk = bm25_index.chunk_of(candidate.chunk_id)
            if chunk is None:
                continue
            if str(chunk.metadata.get("tenant_id", "default")) != tenant_id:
                continue
            # Stable score shape: every stage reports a value or None, so the
            # debug view can show which stages ranked each candidate.
            scores: dict[str, Any] = {
                "dense": candidate.scores.get("dense"),
                "bm25": candidate.scores.get("bm25"),
                "dense_rank": candidate.ranks.get("dense"),
                "bm25_rank": candidate.ranks.get("bm25"),
                "rrf": candidate.rrf,
                "rerank": None,
                "review_penalty": 1.0,
                "final": candidate.rrf,
            }
            candidates.append((chunk, scores))

        if reranker is not None and candidates:
            stage = time.perf_counter()
            rerank_candidates = candidates[: max(20, 2 * top_k)]
            with self._span("rerank", tenant_id=tenant_id):
                reranked = reranker.rerank(
                    query=query,
                    chunks=[chunk for chunk, _ in rerank_candidates],
                    top_k=max(top_k, 1),
                )
            timings["rerank"] = _ms(stage)
            by_id = {result.chunk_id: result.score for result in reranked}
            candidates = [
                (chunk, {**scores, "rerank": by_id[chunk.id], "final": by_id[chunk.id]})
                for chunk, scores in candidates
                if chunk.id in by_id
            ]
            candidates.sort(key=lambda item: item[1]["final"], reverse=True)

        if flagged_chunk_ids:
            candidates = [
                (chunk, self._penalize(scores) if chunk.id in flagged_chunk_ids else scores)
                for chunk, scores in candidates
            ]
            candidates.sort(key=lambda item: item[1]["final"], reverse=True)

        # Session-aware grouping bias: boost chunks from same session and from
        # groups (document_id, heading_path) already touched in the session.
        if session_id:
            seen_session = set(self.session_chunks(session_id))
            seen_groups = self.session_groups(session_id)
            if seen_session or seen_groups:
                candidates = [
                    (
                        chunk,
                        {
                            **scores,
                            "session_boost": (
                                0.1
                                if chunk.id in seen_session
                                else (0.05 if self.group_key(chunk) in seen_groups else 0.0)
                            ),
                            "session_group": self.group_key(chunk) in seen_groups,
                            "final": scores["final"]
                            + (
                                0.01
                                if chunk.id in seen_session
                                else (0.005 if self.group_key(chunk) in seen_groups else 0.0)
                            ),
                        },
                    )
                    for chunk, scores in candidates
                ]
                candidates.sort(key=lambda item: item[1]["final"], reverse=True)

        if floor > 0:
            # Drop candidates below the dense floor before the top_k cut,
            # mirroring the dense path of the generation sufficiency gate.
            # BM25-only chunks carry no dense score and cannot meet a
            # dense floor, so they are excluded too.
            candidates = [
                (chunk, scores)
                for chunk, scores in candidates
                if _dense_meets_floor(scores, floor)
            ]

        if _expand:
            selected = list(candidates[:top_k])
            selected_ids = {chunk.id for chunk, _ in selected}
            for chunk, scores in list(selected):
                for neighbor in self.adjacent_chunks(chunk, window=_window):
                    if neighbor.id in selected_ids:
                        continue
                    selected_ids.add(neighbor.id)
                    neighbor_scores = dict(scores)
                    neighbor_scores["adjacent_expansion"] = True
                    neighbor_scores["adjacent"] = True
                    neighbor_scores["expanded"] = True
                    neighbor_scores["neighbor"] = True
                    neighbor_scores["final"] = max(
                        0.0, float(scores.get("final") or 0.0) - 0.001
                    )
                    selected.append((neighbor, neighbor_scores))
            selected.sort(key=lambda item: item[1]["final"], reverse=True)
            candidates = selected

        chunks = [
            RankedChunk(chunk=chunk, rank=position, scores=scores)
            for position, (chunk, scores) in enumerate(candidates[:top_k], start=1)
        ]
        # Record session chunks for grouping bias
        if session_id and chunks:
            self.record_session_chunks(session_id, [c.chunk_id for c in chunks])
        timings["total"] = _ms(started)
        params: dict[str, Any] = {
            "top_k": top_k,
            "pool": pool,
            "rrf_k": self.rrf_k,
            "rerank": reranker is not None,
            "review_penalty": FLAGGED_CHUNK_PENALTY,
            "expand_adjacent": _expand,
            "adjacent_window": _window if _expand else 0,
            "min_dense_score": floor,
        }
        return RetrievalResult(
            query=query, top_k=top_k, chunks=chunks, timings_ms=timings, params=params
        )

    @staticmethod
    def _penalize(scores: dict[str, Any]) -> dict[str, Any]:
        """Reduce a flagged chunk's score without promoting negative logits."""
        final = float(scores["final"] or 0.0)
        return {
            **scores,
            "review_penalty": FLAGGED_CHUNK_PENALTY,
            "final": final - abs(final) * (1 - FLAGGED_CHUNK_PENALTY),
        }

    def _span(self, name: str, **attributes: Any):
        if self.tracer is None:
            from contextlib import nullcontext

            return nullcontext()
        return self.tracer.span(name, **attributes)


def _dense_meets_floor(scores: dict[str, Any], floor: float) -> bool:
    dense = scores.get("dense")
    return (
        isinstance(dense, (int, float))
        and not isinstance(dense, bool)
        and float(dense) >= floor
    )


def _ms(started: float) -> float:
    return (time.perf_counter() - started) * 1000


def group_chunks_by_document_and_heading(chunks: list[Any]) -> dict[tuple[str, str], list[Any]]:
    """Module-level helper grouping chunks by (document_id, heading_path)."""
    groups: dict[tuple[str, str], list[Any]] = {}
    for chunk in chunks or []:
        heading = getattr(chunk, "metadata", {}).get("heading_path") if hasattr(chunk, "metadata") and isinstance(chunk.metadata, dict) else None
        if heading is None:
            heading = getattr(chunk, "section_heading", None)
        key = (str(getattr(chunk, "document_id", "")), str(heading or ""))
        groups.setdefault(key, []).append(chunk)
    return groups
