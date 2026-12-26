"""Tests for core domain models and configuration."""

from packages.core.config import get_settings
from packages.core.models import (
    Chunk,
    Document,
    DocumentFormat,
    Entity,
    QueryRequest,
    QueryResponse,
    Relationship,
    SearchResult,
    VerificationSummary,
)


def test_document_creation():
    doc = Document(
        id="doc-1",
        title="Enterprise Architecture Guide",
        text="Sample document text",
        format=DocumentFormat.MARKDOWN,
        source="docs/architecture.md",
        metadata={"author": "Team"},
    )
    assert doc.id == "doc-1"
    assert doc.format == DocumentFormat.MARKDOWN
    assert doc.title == "Enterprise Architecture Guide"


def test_chunk_and_embedding():
    chunk = Chunk(
        id="chunk-1",
        document_id="doc-1",
        text="Section 1 content",
        chunk_index=0,
        section_heading="Overview",
        embedding=[0.1, 0.2, 0.3],
    )
    assert chunk.section_heading == "Overview"
    assert len(chunk.embedding) == 3


def test_graph_entities_and_relationships():
    entity_a = Entity(name="LiteLLM", entity_type="Gateway", properties={"version": "1.35"})
    entity_b = Entity(name="FastAPI", entity_type="Framework", properties={"async": True})
    assert entity_a.name == "LiteLLM"
    assert entity_b.name == "FastAPI"
    rel = Relationship(
        source_entity="FastAPI",
        target_entity="LiteLLM",
        relation_type="ROUTES_TO",
        properties={"protocol": "HTTP"},
    )
    assert rel.source_entity == "FastAPI"
    assert rel.relation_type == "ROUTES_TO"


def test_query_request_and_response():
    req = QueryRequest(query="What is the gateway architecture?", top_k=5, max_cycles=3)
    assert req.top_k == 5
    assert req.max_cycles == 3


def test_whitespace_only_query_rejected():
    import pytest
    from pydantic import ValidationError

    from services.rag_engine.routers.query import RetrieveRequest

    with pytest.raises(ValidationError):
        QueryRequest(query="   ")
    with pytest.raises(ValidationError):
        RetrieveRequest(query=" \t\n")
    assert QueryRequest(query="  hi  ").query == "hi"


def test_query_response_verified():
    req = QueryRequest(query="What is the gateway architecture?", top_k=5, max_cycles=3)
    resp = QueryResponse(
        query=req.query,
        answer="The gateway uses LiteLLM proxy containers.",
        source_chunks=[
            SearchResult(
                chunk_id="c1",
                document_id="d1",
                text="Gateway docs",
                score=0.95,
                retrieval_method="hybrid_rrf",
            )
        ],
        cycle_count=1,
        verified=True,
        verification=VerificationSummary(status="supported", scope="llm_judgment"),
    )
    assert resp.verified is True
    assert len(resp.source_chunks) == 1


def test_settings():
    settings = get_settings()
    assert settings.api_port == 8000
    assert settings.qdrant_collection == "meridian_documents"


def test_chunk_dim_mismatch():
    import pytest

    from packages.core.models import Chunk

    with pytest.raises(ValueError):
        Chunk(id="c", document_id="d", text="t", embedding=[0.1] * 3).validate_dim(1024)


def test_models_module_has_no_sqlalchemy_imports():
    """Issue #66: packages/core/models.py stays Pydantic-only, with no ORM coupling."""
    import ast
    from pathlib import Path

    source_path = Path(__file__).resolve().parents[1] / "packages" / "core" / "models.py"
    tree = ast.parse(source_path.read_text())

    imported_modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.append(node.module)

    sqlalchemy_imports = [m for m in imported_modules if m.split(".")[0] == "sqlalchemy"]
    assert not sqlalchemy_imports, (
        f"models.py must not import SQLAlchemy, found {sqlalchemy_imports}"
    )


def test_orm_models_live_in_db_models_and_stay_reexported():
    """Issue #66: tables live in db_models and remain importable from models.

    Dead answer/claim/citation tables were pruned (no runtime readers/writers);
    review/query paths still read+write the remaining four tables.
    """
    from packages.core import db_models
    from packages.core.db_models import Base

    assert set(Base.metadata.tables) == {
        "documents",
        "chunks",
        "extracted_fields",
        "review_items",
    }
    for dead in ("answers", "claims", "citations"):
        assert dead not in Base.metadata.tables
        assert not hasattr(db_models, "ORMAnswer") if dead == "answers" else True
        assert not hasattr(db_models, "ORMClaim") if dead == "claims" else True
        assert not hasattr(db_models, "ORMCitation") if dead == "citations" else True

    # Backward-compatible re-exports must keep working for active models.
    from packages.core.models import Base as ReexportedBase
    from packages.core.models import ExtractedField, ORMChunk, ORMDocument, ReviewItem

    assert ReexportedBase is db_models.Base
    assert ORMDocument is db_models.ORMDocument
    assert ORMChunk is db_models.ORMChunk
    assert ReviewItem is db_models.ReviewItem
    assert ExtractedField is db_models.ExtractedField

    # Dead models are not re-exported.
    from packages.core import models

    for name in ("ORMAnswer", "ORMClaim", "ORMCitation"):
        assert not hasattr(models, name)
