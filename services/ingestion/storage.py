"""Dedicated disk storage manager for ingested documents, structural chunks, and metadata."""

import json
import logging
import os
import re
import tempfile
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from packages.core.models import Chunk, Document, Entity, Relationship

logger = logging.getLogger("meridian.ingestion.storage")

_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")
_SAFE_DOC_ID = re.compile(r"^[A-Za-z0-9._-]+$")


def _safe_filename(name: str) -> str:
    return _SAFE_NAME.sub("_", Path(name).name)[:120] or "upload"


def _validate_doc_id(doc_id: str) -> str:
    """Reject traversal or unexpected characters before building any path."""
    if not isinstance(doc_id, str) or doc_id in {".", ".."} or not _SAFE_DOC_ID.fullmatch(doc_id):
        raise ValueError(f"Invalid document id: {doc_id!r}")
    return doc_id


def _safe_doc_path(directory: Path, doc_id: str) -> Path:
    """Resolve ``<directory>/<doc_id>.json`` and assert it stays inside directory."""
    _validate_doc_id(doc_id)
    base = directory.resolve()
    target = (base / f"{doc_id}.json").resolve()
    if not target.is_relative_to(base) or target.parent != base:
        raise ValueError(f"Document path escapes storage: {doc_id!r}")
    return target


def _delete_db_rows_for_document(doc_id: str, tenant_id: str | None = None) -> None:
    """Best-effort relational cleanup; ignores missing DB during isolated tests/tools."""
    try:
        from packages.core.db import get_sync_session_factory, init_db_sync
        from packages.core.db_models import ORMDocument
    except Exception:  # noqa: BLE001 - best-effort cleanup when DB unavailable
        return
    try:
        init_db_sync()
        with get_sync_session_factory()() as session:
            row = session.get(ORMDocument, doc_id)
            if row is None:
                return
            if tenant_id is not None and row.tenant_id != tenant_id:
                return
            session.delete(row)
            session.commit()
    except Exception:
        logger.warning("Could not delete DB rows for document %s", doc_id, exc_info=True)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write via unique temp file + fsync + os.replace so a crash never leaves a half file."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        path.parent.chmod(0o700)
    except OSError:
        pass
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temporary = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def get_default_storage_root() -> Path:
    """Returns test storage directory during pytest runs or production storage path."""
    override = os.environ.get("MERIDIAN_STORAGE_ROOT")
    if override:
        return Path(override)
    if os.environ.get("APP_ENV") == "testing":
        return Path("/tmp/meridian_test_storage")
    return Path(__file__).parents[2] / "storage"


class DocumentStorageManager:
    """Manages dedicated, organized physical disk storage for ingested files, chunks, and metadata."""

    def __init__(self, storage_root: Path | str | None = None):
        self.root_dir = Path(storage_root) if storage_root else get_default_storage_root()
        self.docs_dir = self.root_dir / "documents"
        self.meta_dir = self.root_dir / "metadata"
        self.chunks_dir = self.root_dir / "chunks"
        self.originals_dir = self.root_dir / "originals"

        # Lazily built (tenant, hash) / (tenant, source) -> doc_id indexes so
        # duplicate/filename lookups are O(1) instead of a metadata scan per
        # ingest (#264). Built once on first use; kept in sync on save/delete
        # through this instance. External writers while this process runs are
        # not observed (same single-process assumption as the BM25 corpus).
        self._hash_index: dict[tuple[str, str], str] | None = None
        self._filename_index: dict[tuple[str, str], str] | None = None
        self._index_lock = threading.Lock()

        # Ensure all dedicated storage directories exist
        self.root_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        for d in (self.docs_dir, self.meta_dir, self.chunks_dir, self.originals_dir):
            d.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                d.chmod(0o700)
            except OSError:
                pass

    def save_document(
        self,
        doc: Document,
        chunks: list[Chunk],
        entities: list[Entity],
        relationships: list[Relationship],
        raw_bytes: bytes | None = None,
        tenant_id: str = "default",
        content_hash: str | None = None,
    ) -> dict[str, Any]:
        """Saves raw file content, structural chunks, and metadata records permanently to disk.

        All writes are atomic; any failure raises (the caller rolls the ingest back).
        """
        now = datetime.now(UTC).isoformat()
        doc_format_str = str(doc.format.value if hasattr(doc.format, "value") else doc.format)

        # 1. Save the original file under originals/<tenant>/<document_id>/
        original_name = _safe_filename(
            doc.source if doc.source != "manual" else f"{doc.title}.{doc_format_str}"
        )
        original_path = self.originals_dir / _safe_filename(tenant_id) / doc.id / original_name
        if raw_bytes:
            atomic_write_bytes(original_path, raw_bytes)
        else:
            atomic_write_bytes(original_path, doc.text.encode("utf-8"))

        # 2. Save structural chunks to storage/chunks/{doc_id}.json
        chunks_payload = [
            {
                "id": c.id,
                "document_id": doc.id,
                "chunk_index": c.chunk_index,
                "section_heading": c.section_heading,
                "text": c.text,
                "char_count": len(c.text),
                "metadata": c.metadata,
            }
            for c in chunks
        ]
        chunks_file_path = self.chunks_dir / f"{doc.id}.json"
        atomic_write_bytes(chunks_file_path, json.dumps(chunks_payload, indent=2).encode("utf-8"))

        # 3. Save document metadata record to storage/metadata/{doc_id}.json
        meta_record = {
            "id": doc.id,
            "tenant_id": tenant_id,
            "title": doc.title,
            "format": doc_format_str,
            "source": doc.source,
            "metadata": getattr(doc, "metadata", {}) or {},
            "filename": original_name,
            "original_path": str(original_path),
            "content_hash": content_hash,
            "created_at": now,
            "updated_at": now,
            "char_count": len(doc.text),
            "chunk_count": len(chunks),
            "entities_count": len(entities),
            "relationships_count": len(relationships),
            "entities": [e.name for e in entities],
            "relationships": [
                f"{r.source_entity} -[{r.relation_type}]-> {r.target_entity}" for r in relationships
            ],
            "snippet": doc.text[:220] + ("..." if len(doc.text) > 220 else ""),
            "text": doc.text,
        }
        meta_file_path = self.meta_dir / f"{doc.id}.json"
        atomic_write_bytes(meta_file_path, json.dumps(meta_record, indent=2).encode("utf-8"))
        self._index_document(meta_record)

        return meta_record

    def _ensure_indexes(self) -> None:
        if self._hash_index is not None and self._filename_index is not None:
            return
        with self._index_lock:
            if self._hash_index is not None and self._filename_index is not None:
                return
            hash_index: dict[tuple[str, str], str] = {}
            filename_index: dict[tuple[str, str], str] = {}
            for meta_file in self.meta_dir.glob("*.json"):
                try:
                    data = json.loads(meta_file.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                self._index_document_unlocked(data, hash_index, filename_index, _build=True)
            self._hash_index = hash_index
            self._filename_index = filename_index

    def _index_document_unlocked(
        self,
        record: dict,
        hash_index: dict[tuple[str, str], str] | None = None,
        filename_index: dict[tuple[str, str], str] | None = None,
        *,
        _build: bool = False,
    ) -> None:
        hash_index = self._hash_index if hash_index is None else hash_index
        filename_index = self._filename_index if filename_index is None else filename_index
        if hash_index is None or filename_index is None:
            return
        doc_id = str(record.get("id") or "")
        if not doc_id:
            return
        tenant = str(record.get("tenant_id", "default"))
        # Drop stale keys for a re-saved document id before re-indexing.
        # Skipped during the initial build (fresh indexes, unique doc ids).
        if not _build:
            for index in (hash_index, filename_index):
                for key in [k for k, v in index.items() if v == doc_id]:
                    del index[key]
        content_hash = record.get("content_hash")
        if content_hash:
            hash_index[(tenant, str(content_hash))] = doc_id
        source = record.get("source")
        if source:
            filename_index[(tenant, str(source))] = doc_id

    def _index_document(self, record: dict, *, _build: bool = False) -> None:
        with self._index_lock:
            if not _build and (self._hash_index is None or self._filename_index is None):
                return
            self._index_document_unlocked(record, _build=_build)

    def _deindex_document(self, doc_id: str) -> None:
        with self._index_lock:
            for index in (self._hash_index, self._filename_index):
                if index is None:
                    continue
                for key in [k for k, v in index.items() if v == doc_id]:
                    del index[key]

    def find_duplicate(self, content_hash: str, tenant_id: str) -> str | None:
        """Return the document_id of an existing document with the same content hash."""
        self._ensure_indexes()
        with self._index_lock:
            assert self._hash_index is not None
            return self._hash_index.get((tenant_id, content_hash))

    def find_by_filename(self, filename: str, tenant_id: str) -> str | None:
        """Return the document_id stored under this exact filename for the tenant."""
        self._ensure_indexes()
        with self._index_lock:
            assert self._filename_index is not None
            return self._filename_index.get((tenant_id, filename))

    def list_documents(self, tenant_id: str | None = None) -> list[dict[str, Any]]:
        """Scans storage/metadata/ and returns all stored documents sorted by creation date."""
        documents: list[dict[str, Any]] = []

        for meta_file in self.meta_dir.glob("*.json"):
            try:
                with open(meta_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if tenant_id is None or data.get("tenant_id", "default") == tenant_id:
                        data.pop("text", None)
                        documents.append(data)
            except (OSError, ValueError, KeyError) as e:
                logger.warning("Could not read document metadata %s: %s", meta_file, e)

        documents.sort(key=lambda d: d.get("created_at", ""), reverse=True)
        return documents

    def get_document(self, doc_id: str, tenant_id: str | None = None) -> dict[str, Any] | None:
        """Retrieves full document metadata, raw text, and all constituent chunks."""
        try:
            meta_file = _safe_doc_path(self.meta_dir, doc_id)
            chunks_file = _safe_doc_path(self.chunks_dir, doc_id)
        except ValueError:
            return None
        if not meta_file.exists():
            return None

        try:
            with open(meta_file, "r", encoding="utf-8") as f:
                meta = json.load(f)
            if tenant_id is not None and meta.get("tenant_id", "default") != tenant_id:
                return None

            # Load chunks
            chunks = []
            if chunks_file.exists():
                with open(chunks_file, "r", encoding="utf-8") as f:
                    chunks = json.load(f)
                    for chunk in chunks:
                        chunk.pop("embedding", None)

            # Load raw document text
            filename = meta.get("filename")
            raw_text = ""
            if isinstance(meta.get("text"), str) and meta.get("text"):
                raw_text = meta["text"]
            else:
                original_path = meta.get("original_path")
                if original_path:
                    candidate_path = Path(original_path).resolve()
                    storage_root = self.root_dir.resolve()
                    if candidate_path.is_file() and storage_root in candidate_path.parents:
                        raw_text = candidate_path.read_text(encoding="utf-8", errors="ignore")
                if not raw_text and filename:
                    for candidate in self.originals_dir.glob(f"*/{doc_id}/{filename}"):
                        cand_resolved = candidate.resolve()
                        if (
                            self.root_dir.resolve() in cand_resolved.parents
                            or cand_resolved == self.root_dir.resolve()
                        ):
                            raw_text = cand_resolved.read_text(encoding="utf-8", errors="ignore")
                            break
                    else:
                        legacy = self.docs_dir / filename
                        try:
                            legacy_resolved = legacy.resolve()
                        except (OSError, RuntimeError):
                            legacy_resolved = None
                        if (
                            legacy.exists()
                            and legacy_resolved is not None
                            and (self.root_dir.resolve() in legacy_resolved.parents)
                        ):
                            raw_text = legacy.read_text(encoding="utf-8", errors="ignore")

            meta["chunks"] = chunks  # type: ignore[typeddict-unknown-key]
            meta["text"] = raw_text  # type: ignore[typeddict-unknown-key]
            return meta  # type: ignore[no-any-return]
        except (OSError, ValueError, KeyError) as e:
            logger.error("Failed to load document %s: %s", doc_id, e)
            return None

    def get_document_chunks(self, doc_id: str, *, strict: bool = False) -> list[Chunk]:
        """Loads and reconstructs Chunk domain objects for a document from storage."""
        try:
            chunks_file = _safe_doc_path(self.chunks_dir, doc_id)
        except ValueError:
            if strict:
                raise
            return []
        if not chunks_file.exists():
            return []

        chunks: list[Chunk] = []
        try:
            with open(chunks_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if strict and not isinstance(data, list):
                raise ValueError(f"Chunk records in {chunks_file} must be a list")
            for c in data:
                chunks.append(
                    Chunk(
                        id=c["id"],
                        document_id=c.get("document_id", doc_id),
                        text=c["text"],
                        chunk_index=c.get("chunk_index", 0),
                        section_heading=c.get("section_heading"),
                        metadata=c.get("metadata", {}),
                    )
                )
        except (OSError, ValueError, KeyError) as e:
            if strict:
                raise
            logger.error("Failed to load chunks for doc %s: %s", doc_id, e)

        return chunks

    def load_all_chunks(self, *, strict: bool = False) -> list[Chunk]:
        """Loads all chunks across all stored documents in storage/chunks/."""
        all_chunks: list[Chunk] = []
        for chunks_file in sorted(self.chunks_dir.glob("*.json")):
            doc_id = chunks_file.stem
            chunks = self.get_document_chunks(doc_id, strict=strict)
            all_chunks.extend(chunks)
        return all_chunks

    def has_legacy_embeddings(self) -> bool:
        """Legacy disk vectors cannot prove semantic index provenance."""
        for path in self.chunks_dir.glob("*.json"):
            try:
                records = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(records, list) and any(
                isinstance(r, dict) and "embedding" in r for r in records
            ):
                return True
        return False

    def remove_legacy_embeddings(self) -> None:
        """Strip old vectors only after a successful reindex."""
        for path in self.chunks_dir.glob("*.json"):
            try:
                records = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(records, list) or not any(
                isinstance(r, dict) and "embedding" in r for r in records
            ):
                continue
            for record in records:
                if isinstance(record, dict):
                    record.pop("embedding", None)
            atomic_write_bytes(path, json.dumps(records, indent=2).encode("utf-8"))

    def remove_document_files(self, doc_id: str) -> None:
        """Remove every disk artifact of a document (transaction rollback and delete)."""
        meta_file = _safe_doc_path(self.meta_dir, doc_id)
        chunks_file = _safe_doc_path(self.chunks_dir, doc_id)
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
        tenant_id = str(meta.get("tenant_id")) if meta.get("tenant_id") else None
        self._deindex_document(doc_id)
        # The metadata write is last, so a failed save may leave an original
        # without a catalog record. Find it by document id as well.
        for document_dir in self.originals_dir.glob(f"*/{doc_id}"):
            if document_dir.is_dir():
                for path in document_dir.iterdir():
                    if path.is_file():
                        path.unlink(missing_ok=True)
                document_dir.rmdir()
                tenant_dir = document_dir.parent
                if not any(tenant_dir.iterdir()):
                    tenant_dir.rmdir()
        if not meta.get("original_path") and meta.get("filename"):
            (self.docs_dir / Path(str(meta["filename"])).name).unlink(missing_ok=True)
        meta_file.unlink(missing_ok=True)
        chunks_file.unlink(missing_ok=True)
        _delete_db_rows_for_document(doc_id, tenant_id=tenant_id)

    def delete_document(self, doc_id: str, tenant_id: str | None = None) -> bool:
        """Permanently deletes a document, its raw file, chunks, and metadata from disk."""
        try:
            meta_file = _safe_doc_path(self.meta_dir, doc_id)
        except ValueError:
            return False
        if not meta_file.exists():
            return False
        if tenant_id is not None:
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return False
            if meta.get("tenant_id", "default") != tenant_id:
                return False
        self.remove_document_files(doc_id)
        return True

    def clear_all(self, tenant_id: str | None = None) -> int:
        """Removes all documents, chunks, and metadata files from dedicated storage.

        When ``tenant_id`` is provided, only that tenant's documents are removed.
        """
        count = 0
        for meta_file in list(self.meta_dir.glob("*.json")):
            try:
                data = json.loads(meta_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
            if tenant_id is not None and data.get("tenant_id", "default") != tenant_id:
                continue
            doc_id = meta_file.stem
            if self.delete_document(doc_id, tenant_id=tenant_id):
                count += 1
        return count
