"""Real Qdrant server parity: schema, tenant isolation, rewrite purge, delete.

The app-facing tests run against embedded ``qdrant_local``, which ignores
payload indexes. These tests exercise ``QdrantChunkStore`` against a real
server (``QDRANT_URL``) so server-only behaviour -- payload index presence on
the collection, filter deletes, stale-point purge -- cannot silently drift.
They skip cleanly when ``QDRANT_URL`` is unset; CI runs them in the dedicated
``qdrant-parity`` job with a ``qdrant/qdrant`` service container.
"""

import os
import uuid
from contextlib import closing

import pytest
from qdrant_client import QdrantClient, models

from packages.core.models import Chunk
from services.ingestion.vector_store import QdrantChunkStore

QDRANT_URL = os.environ.get("QDRANT_URL")
pytestmark = pytest.mark.skipif(
    not QDRANT_URL, reason="QDRANT_URL is only set for service integration runs"
)

DIM = 3
VEC = [1.0, 0.0, 0.0]
PAYLOAD_INDEX_FIELDS = ("document_id", "tenant_id", "filename")


def _chunk(identifier, document="doc", tenant="default", filename="guide.pdf", text="A chunk."):
    return Chunk(
        id=identifier,
        document_id=document,
        text=text,
        section_heading="Setup",
        metadata={"tenant_id": tenant, "filename": filename},
    )


def _ids(hits):
    return {hit.chunk.id for hit in hits}


@pytest.fixture
def server_store():
    collection = f"parity_{uuid.uuid4().hex}"
    with closing(QdrantClient(url=QDRANT_URL)) as client:
        store = QdrantChunkStore(client, collection, DIM)
        store.ensure_collection()
        try:
            yield client, store, collection
        finally:
            if client.collection_exists(collection):
                client.delete_collection(collection)


def test_server_collection_has_cosine_vectors_and_payload_indexes(server_store):
    client, store, collection = server_store
    store.ensure_collection()
    store.ensure_collection()  # second call exercises the existing-index branch

    info = client.get_collection(collection)
    vectors = info.config.params.vectors
    assert isinstance(vectors, models.VectorParams)
    assert vectors.size == DIM
    assert vectors.distance == models.Distance.COSINE
    for field in PAYLOAD_INDEX_FIELDS:
        schema = info.payload_schema.get(field)
        assert schema is not None, f"payload index {field!r} missing on server collection"
        assert schema.data_type == models.PayloadSchemaType.KEYWORD


def test_tenant_filter_never_cross_matches_same_chunk_id(server_store):
    _client, store, _collection = server_store
    shared_a = _chunk("shared-id", document="doc-shared", tenant="tenant-a")
    other_b = _chunk("other-b", document="doc-b", tenant="tenant-b")
    store.upsert_chunks([shared_a], [VEC])
    store.upsert_chunks([other_b], [VEC])

    assert _ids(store.search(VEC, 10, "tenant-a")) == {"shared-id"}
    assert _ids(store.search(VEC, 10, "tenant-b")) == {"other-b"}

    # Point identity derives from the chunk id alone (vector_store.point_id),
    # so the same chunk id under tenant-b replaces the point instead of
    # coexisting. The parity contract is that it never cross-matches tenant-a.
    shared_b = _chunk(
        "shared-id", document="doc-shared", tenant="tenant-b", text="Tenant B copy."
    )
    store.upsert_chunks([shared_b], [VEC])

    assert store.search(VEC, 10, "tenant-a") == []
    hits_b = store.search(VEC, 10, "tenant-b")
    assert _ids(hits_b) == {"shared-id", "other-b"}
    assert next(hit.chunk for hit in hits_b if hit.chunk.id == "shared-id") == shared_b
    assert store.count() == 2
    assert store.count(tenant_id="tenant-a") == 0
    assert store.count(tenant_id="tenant-b") == 2


def test_whole_document_rewrite_purges_stale_points(server_store):
    _client, store, _collection = server_store
    store.upsert_chunks(
        [
            _chunk("old-0", document="doc-rewrite", tenant="tenant-a"),
            _chunk("old-1", document="doc-rewrite", tenant="tenant-a"),
            _chunk("keep-0", document="doc-keep", tenant="tenant-a"),
        ],
        [VEC] * 3,
    )

    store.upsert_chunks([_chunk("new-0", document="doc-rewrite", tenant="tenant-a")], [VEC])

    assert {c.id for c in store.get_all_chunks("tenant-a")} == {"new-0", "keep-0"}
    assert store.count(tenant_id="tenant-a", document_id="doc-rewrite") == 1
    assert _ids(store.search(VEC, 10, "tenant-a")) == {"new-0", "keep-0"}


def test_delete_by_filter_removes_only_matching_tenant_document(server_store):
    _client, store, _collection = server_store
    store.upsert_chunks(
        [
            _chunk("a-0", document="doc-del", tenant="tenant-a"),
            _chunk("a-1", document="doc-del", tenant="tenant-a"),
            _chunk("b-0", document="doc-keep", tenant="tenant-a"),
            _chunk("c-0", document="doc-del", tenant="tenant-b"),
        ],
        [VEC] * 4,
    )

    assert store.delete_document("doc-del", "tenant-a") == 2

    assert store.count(tenant_id="tenant-a") == 1
    assert store.count(tenant_id="tenant-a", document_id="doc-del") == 0
    assert store.count(tenant_id="tenant-b", document_id="doc-del") == 1
    assert _ids(store.search(VEC, 10, "tenant-a")) == {"b-0"}
    assert _ids(store.search(VEC, 10, "tenant-b")) == {"c-0"}
    assert store.delete_document("doc-del", "tenant-a") == 0
