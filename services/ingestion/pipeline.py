"""Transactional ingestion pipeline: parse -> chunk -> embed -> index -> persist.

Any failure rolls back every store touched by the file being ingested and raises
``IngestionError``; success is only reported when disk, Qdrant, and the catalog
all agree.
"""

import hashlib
import logging
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from packages.core.errors import IngestionError
from packages.core.guardrails import has_possible_prompt_injection
from packages.core.models import Chunk, Document, DocumentFormat
from services.ingestion.chunker import (
    CHUNKER_VERSION,
    NORMALIZER_VERSION,
    PARSER_VERSION,
    TokenAwareChunker,
    embedded_text,
)
from services.ingestion.embedder import Embedder
from services.ingestion.manifest import IndexManifest, read_manifest, write_manifest
from services.ingestion.parsers import parse_file, parse_text
from services.ingestion.storage import DocumentStorageManager
from services.ingestion.vector_store import QdrantChunkStore

logger = logging.getLogger("meridian.ingestion.pipeline")

EMBED_BATCH_SIZE = 64


@dataclass(frozen=True)
class IngestResult:
    """Per-file ingestion outcome reported to API callers and bulk scripts."""

    filename: str
    status: str  # indexed | indexed_with_warnings | duplicate | rejected
    document_id: str | None = None
    format: str | None = None
    pages: int = 0
    chunks: int = 0
    warnings: list[str] = field(default_factory=list)
    duplicate_of: str | None = None
    error: str | None = None
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "filename": self.filename,
            "status": self.status,
            "document_id": self.document_id,
            "format": self.format,
            "pages": self.pages,
            "chunks": self.chunks,
            "warnings": self.warnings,
            "duplicate_of": self.duplicate_of,
            "error": self.error,
            "created_at": self.created_at,
        }


class IngestionPipeline:
    """Coordinates parsing, token-aware chunking, storage, and Qdrant indexing."""

    def __init__(
        self,
        vector_store: QdrantChunkStore,
        storage_manager: DocumentStorageManager | None = None,
        in_memory: bool = True,
        storage_root: Path | str | None = None,
        embedder: Embedder | None = None,
        max_upload_bytes: int = 25 * 1024 * 1024,
    ):
        self.vector_store = vector_store
        self.embedder = embedder
        self.storage = storage_manager or DocumentStorageManager(storage_root=storage_root)
        self.chunker = TokenAwareChunker()
        self.max_upload_bytes = max_upload_bytes

    # ------------------------------------------------------------------ ingest

    def ingest_file(
        self,
        filename: str,
        data: bytes,
        tenant_id: str = "default",
        title: str | None = None,
    ) -> IngestResult:
        """Ingest raw bytes transactionally; duplicates return ``duplicate_of``."""
        if len(data) > self.max_upload_bytes:
            raise IngestionError(
                f"{filename} exceeds the {self.max_upload_bytes // (1024 * 1024)} MB upload limit"
            )

        try:
            parsed = parse_file(filename, data, title=title)
        except Exception as error:
            raise IngestionError(f"Could not parse {filename}: {error}") from error
        if not parsed.text.strip() and not parsed.warnings:
            raise IngestionError(f"{filename} contains no extractable text")

        digest = hashlib.sha256(data).hexdigest()
        existing = self.storage.find_duplicate(digest, tenant_id)
        if existing is not None:
            warnings = []
            if not data.strip():
                warnings.append("Document contains no extractable text.")
            return IngestResult(
                filename=filename,
                status="duplicate",
                document_id=existing,
                duplicate_of=existing,
                warnings=warnings,
            )
        doc_id = f"doc-{uuid.uuid4().hex[:12]}"
        source_format = str(
            parsed.format.value if hasattr(parsed.format, "value") else parsed.format
        )
        # Captured before persisting so the new document cannot shadow it.
        previous_id = self.storage.find_by_filename(filename, tenant_id)

        chunks = self.chunker.chunk_document(
            parsed, doc_id=doc_id, source=filename, source_format=source_format, tenant_id=tenant_id
        )
        logger.info(
            "Chunked %s: %d chunks; chunk preview: %s",
            filename,
            len(chunks),
            (chunks[0].text[:200] if chunks else ""),
        )
        injection_found = self._flag_possible_injection(chunks)
        try:
            self._index_chunks(chunks, tenant_id=tenant_id)
            document = Document(
                id=doc_id,
                title=parsed.title,
                text=parsed.text,
                format=parsed.format,
                source=filename,
            )
            meta_record = self.storage.save_document(
                doc=document,
                chunks=chunks,
                entities=[],
                relationships=[],
                raw_bytes=data,
                tenant_id=tenant_id,
                content_hash=digest,
            )
            self._persist_relational(
                doc_id=doc_id,
                title=parsed.title,
                source=filename,
                source_format=source_format,
                tenant_id=tenant_id,
                chunks=chunks,
            )
            # Publish the final count before replacement. If publication fails,
            # the old version is still intact and the new one can be rolled back.
            if previous_id is not None and previous_id != doc_id:
                previous = self.storage.get_document(previous_id)
                previous_chunks = len(previous.get("chunks", [])) if previous else 0
                prev_total = self._manifest_chunk_count()
                final_count = (
                    prev_total + len(chunks) - previous_chunks
                    if prev_total is not None
                    else len(self.storage.load_all_chunks()) - previous_chunks
                )
                self._publish_manifest(chunk_count=final_count)
                self._delete_document(previous_id, publish_manifest=False)
            else:
                prev_total = self._manifest_chunk_count()
                self._publish_manifest(
                    chunk_count=prev_total + len(chunks) if prev_total is not None else None
                )
        except Exception as error:
            self._rollback(doc_id, tenant_id)
            if previous_id is not None:
                try:
                    self._publish_manifest()
                except Exception as manifest_error:  # noqa: BLE001 - preserve the ingest error
                    logger.error(
                        "Could not restore manifest after failed update: %s", manifest_error
                    )
            raise IngestionError(f"Failed to ingest {filename}: {error}") from error
        warnings = [*parsed.warnings]
        if not parsed.text.strip():
            warnings.append("Document contains no extractable text.")
        if injection_found:
            warnings.append("Possible prompt injection detected in one or more chunks.")
        status = "indexed_with_warnings" if warnings else "indexed"
        return IngestResult(
            filename=filename,
            status=status,
            document_id=doc_id,
            format=source_format,
            pages=len(parsed.pages),
            chunks=len(chunks),
            warnings=warnings,
            created_at=meta_record.get("created_at", ""),
        )

    def ingest_text(
        self,
        text: str,
        title: str,
        source: str = "manual",
        doc_format: DocumentFormat = DocumentFormat.MARKDOWN,
        persist: bool = True,
        tenant_id: str = "default",
        metadata: dict[str, Any] | None = None,
    ) -> IngestResult:
        """Ingest decoded text through the same transactional path as files."""
        parsed = parse_text(text, doc_format, title=title)
        if not parsed.text.strip():
            raise IngestionError("Document contains no extractable text")

        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        existing = self.storage.find_duplicate(digest, tenant_id)
        if existing is not None:
            return IngestResult(
                filename=title or "manual",
                status="duplicate",
                document_id=existing,
                duplicate_of=existing,
            )

        previous_id = self.storage.find_by_filename(source, tenant_id)

        doc_id = f"doc-{uuid.uuid4().hex[:12]}"
        source_format = str(
            parsed.format.value if hasattr(parsed.format, "value") else parsed.format
        )

        chunks = self.chunker.chunk_document(
            parsed,
            doc_id=doc_id,
            source=source,
            source_format=source_format,
            tenant_id=tenant_id,
        )
        logger.info(
            "Chunked %s: %d chunks; chunk preview: %s",
            source,
            len(chunks),
            (chunks[0].text[:200] if chunks else ""),
        )
        injection_found = self._flag_possible_injection(chunks)
        try:
            self._index_chunks(chunks, tenant_id=tenant_id)
            created_at = ""
            if persist:
                document = Document(
                    id=doc_id,
                    title=parsed.title,
                    text=parsed.text,
                    format=parsed.format,
                    source=source,
                    metadata=metadata or {},
                )
                meta_record = self.storage.save_document(
                    doc=document,
                    chunks=chunks,
                    entities=[],
                    relationships=[],
                    tenant_id=tenant_id,
                    content_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
                )
                created_at = meta_record.get("created_at", "")
                self._persist_relational(
                    doc_id=doc_id,
                    title=parsed.title,
                    source=source,
                    source_format=source_format,
                    tenant_id=tenant_id,
                    chunks=chunks,
                )
                prev_total = self._manifest_chunk_count()
                if previous_id is not None and previous_id != doc_id:
                    previous_doc = self.storage.get_document(previous_id, tenant_id=tenant_id)
                    previous_chunks = len(previous_doc.get("chunks", [])) if previous_doc else 0
                    final_count = (
                        prev_total - previous_chunks + len(chunks)
                        if prev_total is not None
                        else len(self.storage.load_all_chunks()) - previous_chunks
                    )
                    # Publish before deleting old so a publish failure cannot lose data.
                    self._publish_manifest(chunk_count=final_count)
                    try:
                        self._delete_document(
                            previous_id, publish_manifest=False, tenant_id=tenant_id
                        )
                    except Exception:  # noqa: BLE001
                        logger.warning("Could not delete previous document %s", previous_id)
                else:
                    self._publish_manifest(
                        chunk_count=prev_total + len(chunks) if prev_total is not None else None
                    )
        except Exception as error:
            self._rollback(doc_id, tenant_id)
            raise IngestionError(f"Failed to ingest text {title!r}: {error}") from error

        return IngestResult(
            filename=source if source != "manual" else f"{title}.{source_format}",
            status="indexed_with_warnings" if parsed.warnings or injection_found else "indexed",
            document_id=doc_id,
            format=source_format,
            chunks=len(chunks),
            warnings=[
                *parsed.warnings,
                *(
                    ["Possible prompt injection detected in one or more chunks."]
                    if injection_found
                    else []
                ),
            ],
            created_at=created_at,
        )

    # ------------------------------------------------------------------ index

    @staticmethod
    def _flag_possible_injection(chunks: list[Chunk]) -> bool:
        found = False
        for chunk in chunks:
            if has_possible_prompt_injection(chunk.text):
                flags = list(chunk.metadata.get("flags", []))
                if "possible_injection" not in flags:
                    flags.append("possible_injection")
                chunk.metadata["flags"] = flags
                found = True
        return found

    def _index_chunks(self, chunks: list[Chunk], tenant_id: str = "default") -> int:
        if self.embedder is None:
            raise RuntimeError("Embedder must be initialized at startup or explicitly injected")
        for chunk in chunks:
            # Fresh ingest stamps the caller's tenant; hydration keeps the
            # tenant already recorded on each persisted chunk.
            chunk.metadata.setdefault("tenant_id", tenant_id)
        if not chunks:
            return 0
        vectors: list[Any] = []
        for start in range(0, len(chunks), EMBED_BATCH_SIZE):
            batch = chunks[start : start + EMBED_BATCH_SIZE]
            vectors.extend(self.embedder.embed_passages([embedded_text(chunk) for chunk in batch]))
        return self.vector_store.upsert_chunks(chunks, vectors)

    def _rollback(self, doc_id: str, tenant_id: str) -> None:
        """Undo every partial artifact of a failed ingest."""
        try:
            self.vector_store.delete_document(doc_id, tenant_id=tenant_id)
        except Exception as error:  # noqa: BLE001 - rollback must not mask the original failure
            logger.error("Rollback could not delete Qdrant points for %s: %s", doc_id, error)
        try:
            self.storage.remove_document_files(doc_id)
        except Exception as error:  # noqa: BLE001 - preserve the original ingestion failure
            logger.error("Rollback could not remove disk files for %s: %s", doc_id, error)
        try:
            from packages.core.db import get_sync_session_factory, init_db_sync
            from packages.core.db_models import ORMDocument

            init_db_sync()
            with get_sync_session_factory()() as session:
                row = session.get(ORMDocument, doc_id)
                if row is not None:
                    session.delete(row)
                    session.commit()
        except Exception as error:  # noqa: BLE001 - preserve the original ingestion failure
            logger.error("Rollback could not remove ORM rows for %s: %s", doc_id, error)

    def _persist_relational(
        self,
        *,
        doc_id: str,
        title: str,
        source: str,
        source_format: str,
        tenant_id: str,
        chunks: list[Chunk],
        extracted_fields: list[dict[str, Any]] | None = None,
    ) -> None:
        """Upsert ORM rows so review/golden endpoints see ingested documents."""
        from packages.core.db import get_sync_session_factory, init_db_sync
        from packages.core.db_models import ExtractedField, ORMChunk, ORMDocument, ReviewItem

        init_db_sync()
        with get_sync_session_factory()() as session:
            existing = session.get(ORMDocument, doc_id)
            if existing is not None:
                session.delete(existing)
                session.flush()
            session.add(
                ORMDocument(
                    id=doc_id,
                    title=title,
                    file_type=source_format,
                    source_uri=source,
                    tenant_id=tenant_id,
                    processing_status="processed",
                )
            )
            for chunk in chunks:
                meta = chunk.metadata or {}
                raw_page = meta.get("page_start", meta.get("page", 1))
                try:
                    page = int(raw_page)
                except (TypeError, ValueError):
                    page = 1
                session.add(
                    ORMChunk(
                        id=chunk.id,
                        document_id=doc_id,
                        chunk_type=str(meta.get("chunk_type", "text")),
                        content=chunk.text,
                        page=page,
                        section=chunk.section_heading or "General",
                        bbox=meta.get("bbox"),
                        embedding_id=chunk.id,
                    )
                )
            for field_data in extracted_fields or []:
                field = ExtractedField(
                    id=str(field_data.get("id") or uuid.uuid4().hex),
                    document_id=doc_id,
                    field_name=str(field_data["field_name"]),
                    value=str(field_data.get("value", "")),
                    confidence=float(field_data.get("confidence", 0.0)),
                    provenance_chunk_id=field_data.get("provenance_chunk_id"),
                    provenance_page=int(field_data.get("provenance_page", 1)),
                    review_status="pending",
                )
                session.add(field)
                session.flush()
                session.add(
                    ReviewItem(
                        extracted_field_id=field.id,
                        tenant_id=tenant_id,
                        status="pending",
                    )
                )
            session.commit()

    def _delete_relational(self, doc_id: str) -> None:
        """Remove ORM rows for a document (idempotent)."""
        from packages.core.db import get_sync_session_factory, init_db_sync
        from packages.core.db_models import ORMDocument

        init_db_sync()
        with get_sync_session_factory()() as session:
            row = session.get(ORMDocument, doc_id)
            if row is not None:
                session.delete(row)
                session.commit()

    def _clear_relational(self, tenant_id: str | None = None) -> None:
        """Remove ORM document rows for one tenant or all tenants."""
        from packages.core.db import get_sync_session_factory, init_db_sync
        from packages.core.db_models import ORMDocument

        init_db_sync()
        with get_sync_session_factory()() as session:
            query = session.query(ORMDocument)
            if tenant_id is not None:
                query = query.filter(ORMDocument.tenant_id == tenant_id)
            for row in query.all():
                session.delete(row)
            session.commit()

    def _manifest_chunk_count(self) -> int | None:
        """Last published chunk total (O(1)); None when no manifest exists."""
        manifest = read_manifest(self.storage.root_dir)
        return manifest.chunk_count if manifest is not None else None

    def _publish_manifest(self, chunk_count: int | None = None) -> None:
        """Record index provenance after every successful mutation of disk chunks.

        The manifest records the configuration the index was built under, so a
        changed model, dimension, or chunker version makes the next boot refuse
        queries until scripts/reindex.py rebuilds the index.
        """
        from datetime import UTC, datetime

        from packages.core.settings import get_settings

        settings = get_settings()
        write_manifest(
            self.storage.root_dir,
            IndexManifest(
                embedding_model=settings.embedding_model,
                embedding_dim=settings.qdrant_vector_dim,
                chunker_version=CHUNKER_VERSION,
                parser_version=PARSER_VERSION,
                normalizer_version=NORMALIZER_VERSION,
                created_at=datetime.now(UTC).isoformat(),
                chunk_count=(
                    len(self.storage.load_all_chunks()) if chunk_count is None else chunk_count
                ),
            ),
        )

    def load_persisted_knowledge_base(self) -> int:
        """Hydrates the vector store from disk chunk records on startup."""
        all_chunks = self.storage.load_all_chunks()
        # Idempotent hydration: drop any stale points before re-indexing.
        try:
            self.vector_store.clear(tenant_id=None)
        except Exception:  # noqa: BLE001 - collection may not exist yet
            logger.debug("Vector store clear skipped during hydration.")
        if all_chunks:
            self._index_chunks(all_chunks)
            logger.info(
                "Hydrated %d documents (%d chunks) from dedicated storage.",
                len(self.storage.list_documents()),
                len(all_chunks),
            )
            return len(self.storage.list_documents())
        logger.info(
            "Hydrated %d documents from dedicated storage.", len(self.storage.list_documents())
        )
        return len(self.storage.list_documents())

    # ------------------------------------------------------------------ manage

    def get_documents(self, tenant_id: str | None = None) -> list[dict[str, Any]]:
        """Returns document summaries from dedicated storage for UI display."""
        return self.storage.list_documents(tenant_id=tenant_id)

    def get_document(self, doc_id: str, tenant_id: str | None = None) -> dict[str, Any] | None:
        """Retrieves full document record with chunks from storage."""
        return self.storage.get_document(doc_id, tenant_id=tenant_id)

    def delete_document(self, doc_id: str, tenant_id: str | None = None) -> bool:
        """Permanently removes a document from disk and Qdrant."""
        return self._delete_document(doc_id, publish_manifest=True, tenant_id=tenant_id)

    def _delete_document(
        self, doc_id: str, *, publish_manifest: bool, tenant_id: str | None = None
    ) -> bool:
        doc = self.storage.get_document(doc_id, tenant_id=tenant_id)
        if doc is None:
            return False
        tenant_id = str(doc.get("tenant_id", "default"))
        chunks = self.storage.get_document_chunks(doc_id)
        disk_snapshot: list[tuple[Path, bytes]] = []
        original_path = (
            Path(doc["original_path"])
            if doc.get("original_path")
            else self.storage.docs_dir / str(doc["filename"])
            if doc.get("filename")
            else None
        )
        for path in (
            self.storage.meta_dir / f"{doc_id}.json",
            self.storage.chunks_dir / f"{doc_id}.json",
            original_path,
        ):
            if path is not None and path.exists():
                disk_snapshot.append((path, path.read_bytes()))
        try:
            if publish_manifest:
                prev_total = self._manifest_chunk_count()
                remaining_count = (
                    prev_total - len(doc.get("chunks", []))
                    if prev_total is not None
                    else len(self.storage.load_all_chunks()) - len(doc.get("chunks", []))
                )
                self._publish_manifest(chunk_count=remaining_count)
            # Keep the catalog and original available if Qdrant rejects deletion.
            self.vector_store.delete_document(doc_id, tenant_id=tenant_id)
            if not self.storage.delete_document(doc_id, tenant_id=tenant_id):
                raise OSError(f"Disk records for {doc_id} disappeared during deletion")
            self._delete_relational(doc_id)
        except Exception as error:
            for path, contents in disk_snapshot:
                try:
                    from services.ingestion.storage import atomic_write_bytes

                    atomic_write_bytes(path, contents)
                except Exception as restore_error:  # noqa: BLE001 - preserve the delete error
                    logger.error("Could not restore disk file %s: %s", path, restore_error)
            if chunks:
                try:
                    self._index_chunks(chunks, tenant_id=tenant_id)
                except Exception as restore_error:  # noqa: BLE001 - preserve the delete error
                    logger.error(
                        "Could not restore Qdrant points for %s: %s", doc_id, restore_error
                    )
            if publish_manifest:
                try:
                    self._publish_manifest()
                except Exception as manifest_error:  # noqa: BLE001 - preserve the delete error
                    logger.error(
                        "Could not restore manifest after failed delete: %s", manifest_error
                    )
            raise IngestionError(f"Failed to delete document {doc_id}: {error}") from error
        return True

    def clear_all(self, tenant_id: str | None = None) -> int:
        """Removes all documents, chunks, and metadata files from dedicated storage.

        When ``tenant_id`` is provided, only that tenant's documents are removed.
        """
        docs = self.storage.list_documents(tenant_id=tenant_id)
        count = 0
        for doc in list(docs):
            doc_id = doc.get("id")
            doc_tenant = doc.get("tenant_id", "default")
            target_tenant = tenant_id if tenant_id is not None else doc_tenant
            if doc_id and self._delete_document(
                doc_id, publish_manifest=False, tenant_id=target_tenant
            ):
                count += 1
        try:
            self.vector_store.clear(tenant_id=tenant_id)
        except Exception:
            logger.exception("Vector store clear failed during clear_all")
        self._clear_relational(tenant_id=tenant_id)
        self._publish_manifest()
        return count

    def reindex_all(self) -> IndexManifest:
        """Rebuild Qdrant from disk chunk records, verifying counts before publishing."""
        if self.embedder is None:
            raise IngestionError("Embedder must be initialized before reindexing")
        from packages.core.settings import get_settings
        from scripts.reindex import reindex

        settings = get_settings()
        if (
            settings.qdrant_collection != self.vector_store.collection_name
            or settings.qdrant_vector_dim != self.vector_store.dim
        ):
            raise IngestionError(
                "Configured Qdrant collection does not match the active vector store"
            )
        return reindex(self.storage, self.vector_store.client, settings, self.embedder)
