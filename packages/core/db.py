"""Database connection engine and session provider using SQLAlchemy 2.0 async session."""

from collections.abc import AsyncGenerator
from typing import Any

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from packages.core.config import get_settings
from packages.core.retry_config import retry_on_connection_failure

SCHEMA_VERSION = 1


def _configure_sqlite(dbapi_connection: Any, _connection_record: Any) -> None:
    """Enforce foreign keys, WAL, and a busy timeout on every SQLite connection."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=5000")
    finally:
        cursor.close()


def create_engine_for(url: str) -> AsyncEngine:
    """Create a driver-aware async engine: NullPool for SQLite, pooled otherwise."""
    if url.startswith("sqlite"):
        engine = create_async_engine(
            url,
            poolclass=NullPool,
            connect_args={"timeout": 60, "check_same_thread": False},
        )
        event.listen(engine.sync_engine, "connect", _configure_sqlite)
        return engine
    return create_async_engine(url, pool_size=10, max_overflow=20, pool_pre_ping=True)


_engine: AsyncEngine | None = None
_engine_url: str | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def get_engine() -> AsyncEngine:
    """Return the lazily created process engine for the configured database URL."""
    global _engine, _engine_url, _session_factory
    url = get_settings().database_url
    if _engine is None or _engine_url != url:
        _engine = create_engine_for(url)
        _engine_url = url
        _session_factory = async_sessionmaker(_engine, class_=AsyncSession, expire_on_commit=False)
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """Return the session factory bound to the current lazy engine."""
    get_engine()
    assert _session_factory is not None
    return _session_factory


async def reset_engine() -> None:
    """Dispose the cached engine so a later call rebuilds it from current settings."""
    global _engine, _engine_url, _session_factory
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _engine_url = None
    _session_factory = None
    reset_sync_engine()


def _sync_sqlite_url(url: str) -> str:
    if url.startswith("sqlite+aiosqlite"):
        return "sqlite" + url[len("sqlite+aiosqlite") :]
    return url


_sync_engine: Any = None
_sync_engine_url: str | None = None
_sync_session_factory: sessionmaker[Session] | None = None


def get_sync_engine():
    """Lazy sync engine for ingestion-side relational writes (SQLite-safe)."""
    global _sync_engine, _sync_engine_url, _sync_session_factory
    url = _sync_sqlite_url(get_settings().database_url)
    if _sync_engine is None or _sync_engine_url != url:
        kwargs: dict[str, Any] = {}
        if url.startswith("sqlite"):
            kwargs["connect_args"] = {"timeout": 60, "check_same_thread": False}
        _sync_engine = create_engine(url, **kwargs)
        if url.startswith("sqlite"):
            event.listen(_sync_engine, "connect", _configure_sqlite)
        _sync_engine_url = url
        _sync_session_factory = sessionmaker(_sync_engine, expire_on_commit=False)
    return _sync_engine


def get_sync_session_factory() -> sessionmaker[Session]:
    get_sync_engine()
    assert _sync_session_factory is not None
    return _sync_session_factory


_sync_db_initialized = False


def init_db_sync() -> None:
    """Create relational schema for sync ingestion paths (idempotent)."""
    global _sync_db_initialized
    from packages.core.db_models import Base

    eng = get_sync_engine()
    Base.metadata.create_all(eng)
    with eng.begin() as conn:
        _migrate_legacy_columns(conn)
        if str(eng.url).startswith("sqlite"):
            _set_schema_version(conn)
    _sync_db_initialized = True


def reset_sync_engine() -> None:
    global _sync_engine, _sync_engine_url, _sync_session_factory, _sync_db_initialized
    if _sync_engine is not None:
        _sync_engine.dispose()
    _sync_engine = None
    _sync_engine_url = None
    _sync_session_factory = None
    _sync_db_initialized = False


class _LazyEngine:
    """Deferred module-level ``engine`` alias for legacy importers."""

    def __getattr__(self, name: str) -> Any:
        return getattr(get_engine(), name)


class _LazySessionMaker:
    """Deferred module-level ``AsyncSessionLocal`` alias for legacy importers."""

    def __call__(self, *args: Any, **kwargs: Any) -> AsyncSession:
        return get_session_factory()(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(get_session_factory(), name)


engine = _LazyEngine()
AsyncSessionLocal = _LazySessionMaker()


@retry_on_connection_failure(max_attempts=3)
async def init_db(url: str | None = None):
    """Initializes relational database schema and records the schema version."""
    from packages.core.db_models import Base

    target = create_engine_for(url) if url is not None else get_engine()
    async with target.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_migrate_legacy_columns)
        if url is None or url.startswith("sqlite"):
            await conn.run_sync(_set_schema_version)
    if url is not None:
        await target.dispose()


def _set_schema_version(connection) -> None:
    """Stamp ``PRAGMA user_version`` so schema migrations can be tracked."""
    version = connection.execute(text("PRAGMA user_version")).scalar()
    if not version:
        connection.execute(text(f"PRAGMA user_version = {SCHEMA_VERSION}"))


def _migrate_legacy_columns(connection) -> None:
    """Add tenant ownership to pre-existing document and review item tables."""
    columns = {column["name"] for column in inspect(connection).get_columns("documents")}
    if "tenant_id" not in columns:
        connection.execute(
            text(
                "ALTER TABLE documents ADD COLUMN tenant_id VARCHAR(255) NOT NULL DEFAULT 'default'"
            )
        )
    review_columns = {column["name"] for column in inspect(connection).get_columns("review_items")}
    if "tenant_id" not in review_columns:
        connection.execute(
            text(
                "ALTER TABLE review_items ADD COLUMN tenant_id VARCHAR(255) NOT NULL DEFAULT 'default'"
            )
        )
        rows = connection.execute(
            text(
                "SELECT review_items.id, documents.tenant_id FROM review_items "
                "JOIN extracted_fields ON extracted_fields.id = review_items.extracted_field_id "
                "JOIN documents ON documents.id = extracted_fields.document_id "
                "WHERE review_items.tenant_id = 'default' AND documents.tenant_id != 'default'"
            )
        ).all()
        for item_id, tenant_id in rows:
            connection.execute(
                text("UPDATE review_items SET tenant_id = :tenant_id WHERE id = :item_id"),
                {"tenant_id": tenant_id, "item_id": item_id},
            )


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Dependency generator providing async database session."""
    async with get_session_factory()() as session:
        try:
            yield session
        finally:
            await session.close()
