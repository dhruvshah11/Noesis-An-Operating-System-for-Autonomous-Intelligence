"""
SQLAlchemy async engine and session management.

Uses the SQLAlchemy 2.0 async API (``async_sessionmaker`` +
``AsyncEngine``).  The same code runs against SQLite in development and
PostgreSQL in production — only ``DATABASE_URL`` changes.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from noesis.config import get_settings
from noesis.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

log = get_logger(__name__)


class Base(DeclarativeBase):
    """Declarative base for all ORM models in Noesis."""


_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def sql_engine() -> AsyncEngine:
    """Return the singleton :class:`AsyncEngine`, creating it on first use."""
    global _engine
    if _engine is None:
        settings = get_settings()
        url = settings.database_url
        connect_args: dict = {}
        is_sqlite = url.startswith("sqlite")
        if is_sqlite:
            # SQLite async requires ``check_same_thread=False``.
            connect_args["check_same_thread"] = False
        engine_kwargs: dict[str, Any] = {
            "echo": settings.debug,
            "future": True,
            "connect_args": connect_args,
        }
        if not is_sqlite:
            # SQLite's StaticPool doesn't accept pool_size / max_overflow —
            # skip those for SQLite and keep them for Postgres / MySQL.
            engine_kwargs["pool_pre_ping"] = True
            engine_kwargs["pool_size"] = 5
            engine_kwargs["max_overflow"] = 10
        _engine = create_async_engine(url, **engine_kwargs)
        if is_sqlite:
            from sqlalchemy import event

            event.listen(_engine.sync_engine, "connect", _tune_sqlite)
        log.info("db.engine_created", url=url)
    return _engine


def async_session() -> async_sessionmaker[AsyncSession]:
    """Return the singleton session factory, bound to :func:`sql_engine`."""
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(
            bind=sql_engine(),
            expire_on_commit=False,
            autoflush=False,
        )
    return _session_factory


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """Transaction-managed async session context.

    Commits on clean exit, rolls back on exception, always closes.::

        async with session_scope() as sess:
            sess.add(...)
    """
    s = async_session()()
    try:
        yield s
        await s.commit()
    except Exception:
        await s.rollback()
        raise
    finally:
        await s.close()


async def dispose_engine() -> None:
    """Close every pooled connection and forget the singleton engine."""
    global _engine, _session_factory
    engine, _engine, _session_factory = _engine, None, None
    if engine is not None:
        await engine.dispose()


async def init_database(*, create_tables: bool = True) -> None:
    """Create all schemas / tables + ensure filesystem directories exist.

    Parameters
    ----------
    create_tables:
        If ``True`` (dev convenience) run ``Base.metadata.create_all``.
        In production this parameter should be ``False`` and schema changes
        go through Alembic migrations only.
    """
    import os

    settings = get_settings()
    url = settings.database_url

    # For local SQLite file databases, ensure the directory exists BEFORE we
    # try to create a connection (previously this was done as a side effect
    # inside a Pydantic validator — a code smell we fixed in audit §3.1).
    if url.startswith("sqlite") and ("/" in url or "\\" in url):
        # Typical shape: sqlite+aiosqlite:///./data/noesis.db
        raw_path = url.split("://", 1)[-1].lstrip("/")
        # Remove any query strings (none today, but future-proof)
        raw_path = raw_path.split("?", 1)[0]
        parent = os.path.dirname(os.path.abspath(raw_path))
        if parent and not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
            log.info("db.data_dir_created", path=parent)

    engine = sql_engine()
    if create_tables:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            # create_all() never alters existing tables; add columns that newer
            # models declare so an old dev database keeps working.  Production
            # schemas change through Alembic only.
            await conn.run_sync(_add_missing_nullable_columns)
    log.info("db.initialised", create_tables=create_tables)


def _tune_sqlite(dbapi_connection: Any, _record: Any) -> None:
    """Per-connection SQLite settings for a server that writes often and is read concurrently.

    * ``journal_mode=WAL``: readers are not blocked by a writer (the dashboard
      polls while runs write audit entries and checkpoints).
    * ``synchronous=NORMAL``: with WAL this is safe against application
      crashes and syncs at checkpoints instead of on every commit, which is
      what makes many small commits cheap on SD cards and eMMC.
    * ``busy_timeout``: wait for a competing writer instead of failing with
      "database is locked".
    * ``foreign_keys=ON``: SQLite ignores ``ON DELETE CASCADE`` without it.
    """
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()


def _add_missing_nullable_columns(sync_conn: Any) -> None:
    from sqlalchemy import inspect

    insp = inspect(sync_conn)
    existing_tables = set(insp.get_table_names())
    for table in Base.metadata.sorted_tables:
        if table.name not in existing_tables:
            continue
        have = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name in have:
                continue
            # A NOT NULL column can only be added when it carries a plain text default.
            default = getattr(col.server_default, "arg", None)
            if not col.nullable and not (isinstance(default, str) and default.replace("_", "").replace(":", "").isalnum()):
                continue
            ddl_type = col.type.compile(dialect=sync_conn.dialect)
            suffix = "" if col.nullable else f" NOT NULL DEFAULT '{default}'"
            sync_conn.exec_driver_sql(f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {ddl_type}{suffix}')
            log.info("db.column_added", table=table.name, column=col.name)
