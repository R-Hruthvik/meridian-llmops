"""Manifest point-id scheme: new writes record tenant_v2, old files read legacy."""

import json
from dataclasses import asdict, replace

from packages.core.settings import Settings
from services.ingestion.manifest import (
    CHUNKER_VERSION,
    IndexManifest,
    check_consistency,
    read_manifest,
    write_manifest,
)
from services.ingestion.vector_store import LEGACY_POINT_ID_SCHEME, POINT_ID_SCHEME


def _settings():
    return Settings(_env_file=None, embedding_model="model", qdrant_vector_dim=8)


def _manifest():
    return IndexManifest("model", 8, CHUNKER_VERSION, "2026-01-01T00:00:00+00:00", 0)


def test_new_manifest_records_tenant_v2(tmp_path):
    write_manifest(tmp_path, _manifest())
    assert read_manifest(tmp_path).point_id_scheme == POINT_ID_SCHEME
    report = check_consistency(_settings(), 0, 0, storage_root=tmp_path)
    assert report.ok, report.reasons


def test_manifest_without_scheme_reads_as_legacy_and_fails_check(tmp_path):
    data = asdict(_manifest())
    del data["point_id_scheme"]
    (tmp_path / "index_manifest.json").write_text(json.dumps(data))
    manifest = read_manifest(tmp_path)
    assert manifest.point_id_scheme == LEGACY_POINT_ID_SCHEME
    report = check_consistency(_settings(), 0, 0, storage_root=tmp_path)
    assert not report.ok
    assert "point_id_scheme mismatch" in " ".join(report.reasons)


def test_explicit_wrong_scheme_fails_check(tmp_path):
    write_manifest(tmp_path, replace(_manifest(), point_id_scheme="tenant_v9"))
    report = check_consistency(_settings(), 0, 0, storage_root=tmp_path)
    assert not report.ok
    assert "point_id_scheme mismatch" in " ".join(report.reasons)
