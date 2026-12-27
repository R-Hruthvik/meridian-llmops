"""Qdrant chunk persistence with explicit dependencies and no alternate backend."""

import logging
import os
import uuid
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
from qdrant_client import QdrantClient, models
from qdrant_client.local.qdrant_local import QdrantLocal

from packages.core.errors import IndexMismatchError, IndexReadError, IndexWriteError
from packages.core.models import Chunk

logger = logging.getLogger("meridian.ingestion.vector_store")

# Stable across deployments: changing this value requires rebuilding the index.
POINT_NAMESPACE = uuid.UUID("67adac87-77a1-5d8d-901c-b99471d49131")

# Point ids are tenant-namespaced (tenant_v2); the pre-tenant scheme hashed the
# chunk id alone, so one tenant's upsert could replace another tenant's point.
POINT_ID_SCHEME = "tenant_v2"
LEGACY_POINT_ID_SCHEME = "legacy"

# Recreating a collection drops every stored vector, so it is opt-in only.
RECREATE_ENV = "MERIDIAN_QDRANT_ALLOW_RECREATE"
_TRUTHY = frozenset({"1", "true", "yes", "on"})
# Fields that identify a point; a count alone cannot prove they are correct.
_PAYLOAD_IDENTITY = ("chunk_id", "document_id", "tenant_id", "filename")
# Cap warm reconcile cache so long-lived processes do not grow without bound.
_DOC_POINT_IDS_MAX = 2048


def point_id(chunk_id: str, tenant_id: str = "default") -> str:
    return str(uuid.uuid5(POINT_NAMESPACE, f"{tenant_id}:{chunk_id}"))


def legacy_point_id(chunk_id: str) -> str:
    """Pre-tenant point id; kept only so whole-document re-ingest can purge it."""
    return str(uuid.uuid5(POINT_NAMESPACE, chunk_id))


@dataclass(frozen=True)
class ChunkHit:
    chunk: Chunk
    score: float


class QdrantChunkStore:
    """Store complete chunk payloads; the caller owns client and embedder lifetimes."""

    def __init__(self, client: QdrantClient, collection_name: str, dim: int):
        self.client = client
        self.collection_name = collection_name
        self.dim = dim
        self._local_index_warning_emitted = False
        # (tenant, document) -> point ids written through this instance.
        # Lets whole-document rewrites purge stale points without a
        # full-filter scroll on every upsert (#264); cold entries fall
        # back to the scroll when legacy points are detected.
        self._doc_point_ids: dict[tuple[str, str], set[str]] = {}

    def _check_schema(self, collection: models.CollectionInfo) -> None:
        vectors = collection.config.params.vectors
        if (
            not isinstance(vectors, models.VectorParams)
            or vectors.size != self.dim
            or vectors.distance != models.Distance.COSINE
        ):
            raise IndexMismatchError(
                f"Collection {self.collection_name!r} requires unnamed cosine vectors "
                f"of dimension {self.dim}; found {vectors}. Run scripts/reindex.py."
            )

    def _create_collection(self) -> None:
        created = self.client.create_collection(
            self.collection_name,
            vectors_config=models.VectorParams(size=self.dim, distance=models.Distance.COSINE),
        )
        if not created:
            raise IndexWriteError(f"Qdrant did not create {self.collection_name!r}")

    def ensure_collection(self) -> None:
        try:
            if not self.client.collection_exists(self.collection_name):
                self._create_collection()
            collection = self.client.get_collection(self.collection_name)
            try:
                self._check_schema(collection)
            except IndexMismatchError as error:
                if os.environ.get(RECREATE_ENV, "").strip().lower() not in _TRUTHY:
                    raise IndexMismatchError(
                        f"{error} Refusing to recreate a collection that may hold vectors. "
                        f"Set {RECREATE_ENV}=1 only if dropping them is intended."
                    ) from error
                logger.warning(
                    "Dropping Qdrant collection %r because it is incompatible; %s allows it",
                    self.collection_name,
                    RECREATE_ENV,
                )
                self.client.delete_collection(self.collection_name)
                self._create_collection()
                collection = self.client.get_collection(self.collection_name)
                self._check_schema(collection)
            if isinstance(
                getattr(self.client, "_client", None), QdrantLocal
            ) and not self._local_index_warning_emitted:
                logger.warning(
                    "Embedded Qdrant (qdrant_local) ignores payload indexes; "
                    "filters still work but scan every point"
                )
                self._local_index_warning_emitted = True
            for field in ("document_id", "tenant_id", "filename"):
                schema = collection.payload_schema.get(field)
                if schema is not None:
                    if schema.data_type != models.PayloadSchemaType.KEYWORD:
                        raise IndexMismatchError(f"Payload index {field!r} must be keyword")
                    continue
                result = self.client.create_payload_index(
                    collection_name=self.collection_name,
                    field_name=field,
                    field_schema=models.PayloadSchemaType.KEYWORD,
                    wait=True,
                )
                self._require_completed(result)
        except (IndexMismatchError, IndexWriteError):
            raise
        except Exception as error:
            raise IndexWriteError(f"Qdrant collection initialization failed: {error}") from error

    @staticmethod
    def _filter(
        tenant_id: str | None = None,
        document_id: str | None = None,
        filters: Mapping[str, str] | None = None,
    ) -> models.Filter:
        # Separate mandatory conditions mean filters can never replace the tenant scope.
        must = [
            models.FieldCondition(key=key, match=models.MatchValue(value=value))
            for key, value in (filters or {}).items()
        ]
        if tenant_id is not None:
            must.append(
                models.FieldCondition(key="tenant_id", match=models.MatchValue(value=tenant_id))
            )
        if document_id is not None:
            must.append(
                models.FieldCondition(key="document_id", match=models.MatchValue(value=document_id))
            )
        return models.Filter(must=must)

    @staticmethod
    def _require_completed(result: models.UpdateResult) -> None:
        if result.status != models.UpdateStatus.COMPLETED:
            raise IndexWriteError(f"Qdrant operation did not complete: {result.status}")

    @staticmethod
    def _payload(chunk: Chunk) -> dict[str, Any]:
        payload = chunk.model_dump(exclude={"embedding"})
        payload.update(
            chunk_id=chunk.id,
            tenant_id=chunk.metadata.get("tenant_id", "default"),
            filename=chunk.metadata.get("filename", chunk.metadata.get("source", "")),
        )
        return payload

    @staticmethod
    def _chunk(payload: dict[str, Any] | None) -> Chunk:
        if payload is None:
            raise ValueError("Qdrant hit is missing its chunk payload")
        return Chunk.model_validate({**payload, "id": payload["chunk_id"], "embedding": None})

    def _reconcile_document(
        self, tenant: str, document: str, expected_chunks: Mapping[str, Chunk]
    ) -> dict[str, dict[str, Any]]:
        """Verify written points and purge stale ones for one document.

        Fast path (#264): probe only the expected and legacy point ids, and
        skip the filter scroll once this instance knows the document's ids.
        A cold cache always scrolls the document and purges every id that is
        not expected: pre-tenant points and stale tenant_v2 points written
        before this process existed both survive a re-ingest otherwise.
        Warm-cache rewrites purge from the ids this instance previously wrote.
        """
        expected_points = {point_id(chunk_id, tenant) for chunk_id in expected_chunks}
        legacy_points = {legacy_point_id(chunk_id) for chunk_id in expected_chunks}
        key = (tenant, document)
        known = self._doc_point_ids.get(key)
        probed = self.client.retrieve(
            self.collection_name,
            ids=list(expected_points | legacy_points),
            with_payload=True,
            with_vectors=False,
        )
        probed_by_id = {str(record.id): record for record in probed}
        if known is None:
            records = self._records(self._filter(tenant, document))
            stale = [
                record.id for record in records if str(record.id) not in expected_points
            ]
            if stale:
                result = self.client.delete(
                    collection_name=self.collection_name,
                    points_selector=models.PointIdsList(points=stale),
                    wait=True,
                )
                self._require_completed(result)
                records = self._records(self._filter(tenant, document))
            stored = {
                str((r.payload or {}).get("chunk_id")): r.payload or {} for r in records
            }
        else:
            stale_ids = (set(probed_by_id) & legacy_points) - expected_points
            if known is not None:
                stale_ids |= known - expected_points
            if stale_ids:
                result = self.client.delete(
                    collection_name=self.collection_name,
                    points_selector=models.PointIdsList(points=sorted(stale_ids)),
                    wait=True,
                )
                self._require_completed(result)
            stored = {
                str((record.payload or {}).get("chunk_id")): record.payload or {}
                for point_id_str, record in probed_by_id.items()
                if point_id_str in expected_points
            }
        if set(stored) != set(expected_chunks):
            raise IndexWriteError(
                f"Qdrant document {document!r} chunk mismatch: "
                f"missing {sorted(set(expected_chunks) - set(stored))[:5]}, "
                f"unexpected {sorted(set(stored) - set(expected_chunks))[:5]}"
            )
        self._doc_point_ids[key] = expected_points
        while len(self._doc_point_ids) > _DOC_POINT_IDS_MAX:
            self._doc_point_ids.pop(next(iter(self._doc_point_ids)))
        return stored

    def upsert_chunks(
        self,
        chunks: list[Chunk],
        vectors: Sequence[Sequence[float]] | np.ndarray,
        *,
        document_counts: Mapping[tuple[str, str], int] | None = None,
    ) -> int:
        """Write complete documents and verify their stored points.

        Whole-document writes (no ``document_counts``) replace each document:
        stale points from a previous ingest are removed after the new points are
        written, so a re-ingest cannot leave old chunks behind. Points written
        under the pre-tenant scheme are stale by construction (their ids are
        never expected) and are purged here, so re-ingesting one document
        migrates it. Reindex writes resumable batches and supplies cumulative
        document_counts for the prefix already committed, so it never
        reconciles a whole document.
        """
        if not chunks:
            if len(vectors):
                raise IndexWriteError("Vectors supplied without chunks")
            return 0
        try:
            matrix = np.asarray(vectors, dtype=np.float32)
            if matrix.shape != (len(chunks), self.dim) or not np.isfinite(matrix).all():
                raise ValueError(f"Expected {len(chunks)} finite vectors of dimension {self.dim}")
            expected: dict[tuple[str, str], dict[str, Chunk]] = defaultdict(dict)
            for chunk in chunks:
                tenant = str(chunk.metadata.get("tenant_id", "default"))
                expected[(tenant, chunk.document_id)][chunk.id] = chunk
            for start in range(0, len(chunks), 64):
                points = [
                    models.PointStruct(
                        id=point_id(chunk.id, str(chunk.metadata.get("tenant_id", "default"))),
                        vector=vector.tolist(),
                        payload=self._payload(chunk),
                    )
                    for chunk, vector in zip(
                        chunks[start : start + 64], matrix[start : start + 64], strict=True
                    )
                ]
                result = self.client.upsert(
                    collection_name=self.collection_name, points=points, wait=True
                )
                self._require_completed(result)
            for (tenant, document), expected_chunks in expected.items():
                if document_counts is None:
                    stored = self._reconcile_document(tenant, document, expected_chunks)
                else:
                    expected_count = document_counts[(tenant, document)]
                    actual = self.count(tenant_id=tenant, document_id=document)
                    if actual != expected_count:
                        raise IndexWriteError(
                            f"Qdrant document {document!r} count mismatch: "
                            f"expected {expected_count}, found {actual}"
                        )
                    records = self.client.retrieve(
                        self.collection_name,
                        ids=[point_id(chunk_id, tenant) for chunk_id in expected_chunks],
                        with_payload=True,
                        with_vectors=False,
                    )
                    stored = {
                        str((record.payload or {}).get("chunk_id")): record.payload or {}
                        for record in records
                    }
                    if set(stored) != set(expected_chunks):
                        raise IndexWriteError(
                            f"Qdrant document {document!r} is missing written chunks: "
                            f"{sorted(set(expected_chunks) - set(stored))[:5]}"
                        )
                self._verify_payloads(document, expected_chunks, stored)
            return len(chunks)
        except IndexWriteError:
            raise
        except Exception as error:
            raise IndexWriteError(f"Qdrant upsert failed: {error}") from error

    @staticmethod
    def _verify_payloads(
        document: str, expected_chunks: Mapping[str, Chunk], stored: Mapping[str, dict[str, Any]]
    ) -> None:
        for chunk_id, chunk in expected_chunks.items():
            wanted = QdrantChunkStore._payload(chunk)
            payload = stored.get(chunk_id, {})
            for field in _PAYLOAD_IDENTITY:
                if payload.get(field) != wanted[field]:
                    raise IndexWriteError(
                        f"Qdrant chunk {chunk_id!r} of {document!r} payload {field!r} mismatch: "
                        f"expected {wanted[field]!r}, found {payload.get(field)!r}"
                    )

    def search(
        self,
        query_vector: Sequence[float] | np.ndarray,
        k: int,
        tenant_id: str,
        filters: Mapping[str, str] | None = None,
    ) -> list[ChunkHit]:
        try:
            vector = np.asarray(query_vector, dtype=np.float32)
            if vector.shape != (self.dim,) or not np.isfinite(vector).all():
                raise ValueError(f"Expected a finite query vector of dimension {self.dim}")
            response = self.client.query_points(
                collection_name=self.collection_name,
                query=vector.tolist(),
                limit=k,
                query_filter=self._filter(tenant_id, filters=filters),
                with_payload=True,
                with_vectors=False,
            )
            return [
                ChunkHit(chunk=self._chunk(hit.payload), score=hit.score) for hit in response.points
            ]
        except IndexReadError:
            raise
        except Exception as error:
            raise IndexReadError(f"Qdrant search failed: {error}") from error

    def count(self, tenant_id: str | None = None, document_id: str | None = None) -> int:
        try:
            return self.client.count(
                self.collection_name, count_filter=self._filter(tenant_id, document_id), exact=True
            ).count
        except IndexReadError:
            raise
        except Exception as error:
            raise IndexReadError(f"Qdrant count failed: {error}") from error

    def delete_document(self, document_id: str, tenant_id: str) -> int:
        try:
            before = self.count(tenant_id, document_id)
            result = self.client.delete(
                collection_name=self.collection_name,
                points_selector=self._filter(tenant_id, document_id),
                wait=True,
            )
            self._require_completed(result)
            self._doc_point_ids.pop((tenant_id, document_id), None)
            if self.count(tenant_id, document_id) != 0:
                raise IndexWriteError(f"Qdrant did not delete all chunks of {document_id!r}")
            return before
        except IndexWriteError:
            raise
        except Exception as error:
            raise IndexWriteError(f"Qdrant delete failed: {error}") from error

    def _records(self, scroll_filter: models.Filter) -> list[models.Record]:
        records: list[models.Record] = []
        offset = None
        while True:
            page, offset = self.client.scroll(
                self.collection_name,
                scroll_filter=scroll_filter,
                limit=256,
                offset=offset,
                with_payload=True,
                with_vectors=False,
            )
            records.extend(page)
            if offset is None:
                return records

    def _payloads(self, scroll_filter: models.Filter) -> list[dict[str, Any]]:
        return [record.payload or {} for record in self._records(scroll_filter)]

    def get_all_chunks(self, tenant_id: str | None = None) -> list[Chunk]:
        """Read payloads for existing catalog callers; there is no process cache.

        ``tenant_id=None`` reads every tenant (startup hydration, lexical rebuild).
        """
        try:
            return [self._chunk(payload) for payload in self._payloads(self._filter(tenant_id))]
        except IndexReadError:
            raise
        except Exception as error:
            raise IndexReadError(f"Qdrant chunk read failed: {error}") from error

    def clear(self, tenant_id: str | None = "default") -> None:
        """Clear the selected tenant, or the shared collection when tenant is None."""
        try:
            result = self.client.delete(
                self.collection_name, points_selector=self._filter(tenant_id), wait=True
            )
            self._require_completed(result)
            if tenant_id is None:
                self._doc_point_ids.clear()
            else:
                for cache_key in [k for k in self._doc_point_ids if k[0] == tenant_id]:
                    del self._doc_point_ids[cache_key]
            if self.count(tenant_id) != 0:
                raise IndexWriteError("Qdrant clear left chunks behind")
        except IndexWriteError:
            raise
        except Exception as error:
            raise IndexWriteError(f"Qdrant clear failed: {error}") from error

    def health(self, tenant_id: str | None = None) -> dict[str, Any]:
        try:
            collection = self.client.get_collection(self.collection_name)
            self._check_schema(collection)
            return {"status": "ready", "count": self.count(tenant_id), "error": None}
        except Exception as error:  # noqa: BLE001 - readiness reports the actual backend failure
            return {"status": "unavailable", "count": None, "error": str(error)}
