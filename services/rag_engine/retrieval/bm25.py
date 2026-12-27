"""BM25 Sparse Lexical Search Index."""

import re
from collections import defaultdict

import numpy as np
from rank_bm25 import BM25Okapi

from packages.core.models import Chunk, SearchResult


def tokenize(text: str) -> list[str]:
    # Alphanumeric word tokenization keeping error codes and symbols together
    return re.findall(r"[a-zA-Z0-9_\-]+", text.lower())


def index_text(chunk: Chunk) -> str:
    """Text indexed by BM25: contextual header plus chunk text.

    The header carries the same title/heading context the embedder sees, so
    lexical and dense retrieval operate on comparable strings.
    """
    header = " > ".join(
        part for part in (chunk.metadata.get("title"), chunk.section_heading) if part
    )
    return f"{header}\n{chunk.text}" if header else chunk.text


def _tenant_of(chunk: Chunk) -> str:
    return str((chunk.metadata or {}).get("tenant_id", "default"))


class BM25Index:
    """BM25 sparse index over document chunks for high-recall keyword search.

    Chunks are partitioned by tenant. A tenant-scoped mutation tokenizes and
    rebuilds only that tenant's ``BM25Okapi`` statistics; other tenants keep
    their existing index and postings objects untouched. ``tenant_version``
    exposes a per-tenant build counter so callers and tests can prove a
    tenant was not rebuilt.

    The unscoped (``tenant_id=None``) statistics cover the whole corpus for
    backwards compatibility. That global index is built eagerly on a full
    rebuild and lazily after a tenant-scoped mutation, never on the
    tenant-scoped search path used by hybrid retrieval.
    """

    def __init__(self, chunks: list[Chunk] | None = None):
        self.chunks: list[Chunk] = list(chunks or [])
        self.chunk_map: dict[str, Chunk] = {c.id: c for c in self.chunks}
        self._corpus: list[list[str]] = []
        self._doc_lengths: list[int] = []
        self._df: dict[str, int] = defaultdict(int)
        self._avgdl: float = 0.0
        self._postings: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        self.bm25: BM25Okapi | None = None
        self._global_dirty = True
        self._flat_tenants: list[str] = []
        self._tenant_chunks: dict[str, list[Chunk]] = {}
        self._tenant_corpus: dict[str, list[list[str]]] = {}
        self._tenant_bm25: dict[str, BM25Okapi] = {}
        self._tenant_postings: dict[
            str, dict[str, tuple[np.ndarray, np.ndarray]]
        ] = {}
        self._tenant_versions: dict[str, int] = {}
        # Legacy view: tenant -> (bm25, flat positions, postings).
        self._tenant_indexes: dict[
            str, tuple[BM25Okapi, list[int], dict[str, tuple[np.ndarray, np.ndarray]]]
        ] = {}
        self.corpus = self._corpus  # backward compat alias
        if self.chunks:
            self._build_index()

    def chunk_of(self, chunk_id: str) -> Chunk | None:
        """Return the disk-record chunk for an id, or None if the corpus lacks it."""
        return self.chunk_map.get(chunk_id)

    def tenant_version(self, tenant_id: str) -> int:
        """Build counter for one tenant's index; 0 if the tenant was never built."""
        return self._tenant_versions.get(str(tenant_id), 0)

    @staticmethod
    def _build_postings(index: BM25Okapi) -> dict[str, tuple[np.ndarray, np.ndarray]]:
        """Build sparse per-term BM25 weights for low-cost query scoring."""
        frequencies_by_token: dict[str, list[tuple[int, int]]] = defaultdict(list)
        for position, frequencies in enumerate(index.doc_freqs):
            for token, frequency in frequencies.items():
                frequencies_by_token[token].append((position, frequency))
        postings = {}
        for token, frequencies in frequencies_by_token.items():
            positions = np.fromiter((position for position, _ in frequencies), dtype=np.intp)
            token_frequencies = np.fromiter(
                (frequency for _, frequency in frequencies), dtype=np.float64
            )
            lengths = np.asarray(
                [index.doc_len[position] for position in positions], dtype=np.float64
            )
            avgdl = float(index.avgdl) or 1.0
            weights = (
                token_frequencies
                * (index.k1 + 1)
                / (token_frequencies + index.k1 * (1 - index.b + index.b * lengths / avgdl))
            )
            postings[token] = (positions, weights)
        return postings

    def _build_tenant(self, tenant: str) -> None:
        """Rebuild one tenant's BM25 statistics from its current chunk list."""
        chunks = self._tenant_chunks.get(tenant) or []
        self._tenant_versions[tenant] = self._tenant_versions.get(tenant, 0) + 1
        if not chunks:
            self._tenant_chunks.pop(tenant, None)
            self._tenant_corpus.pop(tenant, None)
            self._tenant_bm25.pop(tenant, None)
            self._tenant_postings.pop(tenant, None)
            self._tenant_indexes.pop(tenant, None)
            return
        corpus = [tokenize(index_text(chunk)) for chunk in chunks]
        self._tenant_corpus[tenant] = corpus
        index = BM25Okapi(corpus)
        postings = self._build_postings(index)
        self._tenant_bm25[tenant] = index
        self._tenant_postings[tenant] = postings
        entry = self._tenant_indexes.get(tenant)
        positions = entry[1] if entry is not None else []
        self._tenant_indexes[tenant] = (index, positions, postings)

    def _sync_flat_views(self) -> None:
        """Refresh flat corpus/positions from per-tenant tokens without re-tokenizing.

        ``self.chunks`` and ``self._flat_tenants`` stay parallel; each flat
        chunk consumes the next token list of its tenant, so the legacy
        flat positions in ``_tenant_indexes`` keep matching ``self.chunks``.
        """
        cursors: dict[str, int] = {}
        corpus: list[list[str]] = []
        positions_by_tenant: dict[str, list[int]] = {}
        for position, (chunk, tenant) in enumerate(zip(self.chunks, self._flat_tenants)):
            cursor = cursors.get(tenant, 0)
            cursors[tenant] = cursor + 1
            tenant_corpus = self._tenant_corpus.get(tenant, [])
            corpus.append(
                tenant_corpus[cursor]
                if cursor < len(tenant_corpus)
                else tokenize(index_text(chunk))
            )
            positions_by_tenant.setdefault(tenant, []).append(position)
        self._corpus = corpus
        self.corpus = corpus
        for tenant, positions in positions_by_tenant.items():
            entry = self._tenant_indexes.get(tenant)
            if entry is not None:
                entry[1][:] = positions
        self._global_dirty = True
        self.bm25 = None
        self._postings = {}

    def _finish_mutation(self) -> None:
        self.chunk_map = {chunk.id: chunk for chunk in self.chunks}
        self._sync_flat_views()

    def _ensure_global_index(self) -> None:
        """Build the unscoped corpus statistics on first use after a mutation."""
        if not self._global_dirty:
            return
        if not self.chunks:
            self._corpus = []
            self.corpus = self._corpus
            self._doc_lengths = []
            self._df.clear()
            self._avgdl = 0.0
            self.bm25 = None
            self._postings = {}
            self._global_dirty = False
            return
        self._doc_lengths = [len(tokens) for tokens in self._corpus]
        self._df.clear()
        for tokens in self._corpus:
            for token in set(tokens):
                self._df[token] += 1
        self._avgdl = (
            sum(self._doc_lengths) / len(self._doc_lengths) if self._doc_lengths else 0.0
        )
        self.bm25 = BM25Okapi(self._corpus) if self._corpus else None
        self._postings = self._build_postings(self.bm25) if self.bm25 else {}
        self._global_dirty = False

    def _replace_all(self, chunks: list[Chunk]) -> None:
        """Replace the whole corpus, partitioned by each chunk's tenant.

        This is the startup/legacy path: every tenant is rebuilt and the
        unscoped index is built eagerly, matching the previous behaviour.
        """
        self.chunks = list(chunks)
        self._flat_tenants = [_tenant_of(chunk) for chunk in self.chunks]
        self._tenant_chunks = {}
        for chunk, tenant in zip(self.chunks, self._flat_tenants):
            self._tenant_chunks.setdefault(tenant, []).append(chunk)
        self._tenant_corpus = {}
        self._tenant_bm25 = {}
        self._tenant_postings = {}
        self._tenant_indexes = {}
        for tenant in list(self._tenant_chunks):
            self._build_tenant(tenant)
        self.chunk_map = {chunk.id: chunk for chunk in self.chunks}
        self._sync_flat_views()
        self._ensure_global_index()

    def _build_index(self) -> None:
        """Build full index from current corpus state."""
        self._replace_all(list(self.chunks))

    def update_chunks(
        self, chunks: list[Chunk], tenant_id: str | None = None
    ) -> None:
        """Replace chunk corpus, optionally scoped to one tenant.

        With ``tenant_id=None`` the whole corpus is replaced and partitioned
        by chunk metadata (legacy startup behaviour). With a tenant, only
        that tenant's partition is replaced by ``chunks`` (the caller's
        complete corpus for the tenant, e.g. ``get_all_chunks(tenant_id)``);
        every other tenant's index object and version stay untouched.
        """
        if tenant_id is None:
            self._replace_all(list(chunks or []))
            return
        tenant = str(tenant_id)
        new_chunks = list(chunks or [])
        if not new_chunks and tenant not in self._tenant_chunks:
            return
        flat: list[Chunk] = []
        flat_tenants: list[str] = []
        spliced = False
        for chunk, flat_tenant in zip(self.chunks, self._flat_tenants):
            if flat_tenant == tenant:
                if not spliced:
                    flat.extend(new_chunks)
                    flat_tenants.extend([tenant] * len(new_chunks))
                    spliced = True
                continue
            flat.append(chunk)
            flat_tenants.append(flat_tenant)
        if not spliced and new_chunks:
            flat.extend(new_chunks)
            flat_tenants.extend([tenant] * len(new_chunks))
        self.chunks = flat
        self._flat_tenants = flat_tenants
        self._tenant_chunks[tenant] = new_chunks
        self._build_tenant(tenant)
        self._finish_mutation()

    def add_chunks(self, new_chunks: list[Chunk]) -> None:
        """Add chunks, rebuilding only the tenants they belong to."""
        if not new_chunks:
            return
        affected: list[str] = []
        for chunk in new_chunks:
            tenant = _tenant_of(chunk)
            if tenant not in affected:
                affected.append(tenant)
            self._tenant_chunks.setdefault(tenant, []).append(chunk)
            self.chunks.append(chunk)
            self._flat_tenants.append(tenant)
        for tenant in affected:
            self._build_tenant(tenant)
        self._finish_mutation()

    def rebuild(self) -> None:
        """Rebuild the index from the current chunk list after corpus changes."""
        self._build_index()

    def remove_chunks(self, chunk_ids: list[str]) -> None:
        """Evict chunks by id, rebuilding only tenants that contained them."""
        removed = set(chunk_ids)
        if not removed:
            return
        affected = [
            tenant
            for tenant, tenant_chunks in self._tenant_chunks.items()
            if any(chunk.id in removed for chunk in tenant_chunks)
        ]
        if not affected:
            return
        pairs = [
            (chunk, tenant)
            for chunk, tenant in zip(self.chunks, self._flat_tenants)
            if chunk.id not in removed
        ]
        self.chunks = [chunk for chunk, _ in pairs]
        self._flat_tenants = [tenant for _, tenant in pairs]
        for tenant in affected:
            self._tenant_chunks[tenant] = [
                chunk
                for chunk in self._tenant_chunks.get(tenant, [])
                if chunk.id not in removed
            ]
            self._build_tenant(tenant)
        self._finish_mutation()

    def remove_document(self, tenant_id: str, document_id: str) -> None:
        """Evict exactly one tenant's chunks for a document, rebuilding only it.

        A document id that also exists under another tenant is untouched:
        the tenant partition is the scope, so deletion can never cross
        tenant boundaries. Unknown tenant/document pairs are a no-op and
        rebuild nothing.
        """
        tenant = str(tenant_id)
        existing = self._tenant_chunks.get(tenant) or []
        remaining = [chunk for chunk in existing if chunk.document_id != document_id]
        if len(remaining) == len(existing):
            return
        self._tenant_chunks[tenant] = remaining
        pairs = [
            (chunk, chunk_tenant)
            for chunk, chunk_tenant in zip(self.chunks, self._flat_tenants)
            if not (chunk_tenant == tenant and chunk.document_id == document_id)
        ]
        self.chunks = [chunk for chunk, _ in pairs]
        self._flat_tenants = [chunk_tenant for _, chunk_tenant in pairs]
        self._build_tenant(tenant)
        self._finish_mutation()

    def search(
        self, query: str, top_k: int = 5, tenant_id: str | None = None
    ) -> list[SearchResult]:
        query_tokens = tokenize(query)
        if not query_tokens:
            return []

        if tenant_id is None:
            self._ensure_global_index()
            if not self.bm25 or not self.chunks:
                return []
            index = self.bm25
            postings = self._postings
            indexed_chunks = self.chunks
        else:
            tenant = str(tenant_id)
            tenant_index = self._tenant_bm25.get(tenant)
            if tenant_index is None:
                return []
            index = tenant_index
            postings = self._tenant_postings.get(tenant, {})
            indexed_chunks = self._tenant_chunks.get(tenant, [])

        doc_scores = np.zeros(len(index.doc_len), dtype=np.float64)
        matched = np.zeros(len(index.doc_len), dtype=bool)
        has_nonpositive_idf_match = False
        for token in query_tokens:
            idf = index.idf.get(token)
            term_postings = postings.get(token)
            if idf is None or term_postings is None:
                continue
            term_positions, term_weights = term_postings
            matched[term_positions] = True
            idf_value = float(idf)
            if idf_value <= 0.0:
                has_nonpositive_idf_match = True
            doc_scores[term_positions] += idf_value * term_weights

        candidate_positions = np.flatnonzero(doc_scores > 0.0)
        if candidate_positions.size == 0 and has_nonpositive_idf_match:
            # Non-positive IDF matches (all-docs N==df negative IDF, or
            # small-corpus df==N/2 zero IDF) were filtered out above.
            # Keep matched docs for small tenants / all-docs matches;
            # larger majority-but-not-all cases keep legacy behavior.
            matched_positions = np.flatnonzero(matched)
            if matched_positions.size > 0 and (
                matched_positions.size == len(index.doc_len) or len(index.doc_len) <= 2
            ):
                candidate_positions = matched_positions
        if candidate_positions.size > top_k:
            threshold = np.partition(doc_scores[candidate_positions], -top_k)[-top_k]
            candidate_positions = candidate_positions[doc_scores[candidate_positions] >= threshold]
        scored_indices = sorted(
            (
                (int(position), float(doc_scores[position]))
                for position in candidate_positions
            ),
            key=lambda item: (-item[1], item[0]),
        )[:top_k]

        results: list[SearchResult] = []
        for idx, score in scored_indices:
            chunk = indexed_chunks[idx]
            results.append(
                SearchResult(
                    chunk_id=chunk.id,
                    document_id=chunk.document_id,
                    text=chunk.text,
                    score=float(score),
                    retrieval_method="sparse_bm25",
                    metadata=chunk.metadata,
                )
            )
        return results
