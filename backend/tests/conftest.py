"""
Pytest plugin + shared fixtures.

Keep this file small; every milestone adds fixtures to the appropriate
``tests/unit/conftest.py`` or ``tests/integration/conftest.py`` below it.

Test marker semantics (registered in pyproject.toml):
    unit        — pure Python, no network / external services (fast, always runs)
    integration — needs DB/Qdrant/Redis up (slower, runs in CI if services are up)
    e2e         — full system (manual trigger + staging env only)
    slow        — anything over ~1s; excluded by default on local dev
"""

from __future__ import annotations

import asyncio
import os
import tempfile
from typing import TYPE_CHECKING

import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

    from noesis.config import Settings

# Unit tests never call a real model and never write into the repo: agents
# run their deterministic heuristics and workspaces live in a temp dir.
os.environ.setdefault("LLM_MODE", "off")
os.environ.setdefault("WORKSPACE_ROOT", tempfile.mkdtemp(prefix="noesis-test-ws-"))

# ---------------------------------------------------------------------------
# Async event loop: scope=session avoids re-creating the loop per module.
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture(scope="session")
def event_loop_policy() -> Iterator[asyncio.AbstractEventLoopPolicy]:  # pragma: no cover
    """Return the default event loop policy (overrides pytest-asyncio default)."""
    yield asyncio.DefaultEventLoopPolicy()


# ---------------------------------------------------------------------------
# Minimal test Settings — per-test SQLite file, no external provider keys required.
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
def test_settings(monkeypatch, tmp_path) -> Settings:  # type: ignore[no-untyped-def]
    """Isolated test settings.  Real provider keys are never needed for unit tests."""
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("SECRET_KEY", "test-secret-key-change-me-for-tests-only")
    # A fresh file per test, not ``:memory:``.  An in-memory aiosqlite engine
    # shares ONE connection between all sessions, so a background run's
    # uncommitted INSERT can be rolled back when a concurrent request's
    # session ends -- the API's own pool never behaves like that.
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{(tmp_path / 'noesis-test.db').as_posix()}")
    monkeypatch.setenv("QDRANT_URL", "http://localhost:6333")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setenv("LLM_DEFAULT_PROVIDER", "ollama")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://localhost:11434")
    monkeypatch.setenv("DEBUG", "true")

    from noesis.config import get_settings

    get_settings.cache_clear()
    return get_settings()


@pytest_asyncio.fixture
async def in_memory_sql(test_settings: Settings) -> AsyncIterator[AsyncSession]:
    """Per-test SQLite session + schema."""
    from noesis.database.sql import Base

    engine = create_async_engine(test_settings.database_url, echo=False, future=True)
    TestSession = async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with TestSession() as sess:
        yield sess

    await engine.dispose()


@pytest_asyncio.fixture
def test_client(test_settings: Settings) -> Iterator[TestClient]:
    """``TestClient`` against the real FastAPI app wired with test settings.

    Uses the context-manager form of ``TestClient`` so FastAPI's lifespan
    actually runs (container, kernel start, init_database).  This is
    required for any endpoint that reads ``app.state.kernel``.
    """
    from noesis.api.main import create_app
    from noesis.database import sql as _sql

    # Ensure singleton engine / session factory state from a prior test
    # (same process) doesn't leak state between tests.
    _sql._engine = None
    _sql._session_factory = None

    app = create_app()
    with TestClient(app, raise_server_exceptions=False) as client:
        # Every resource route requires a user: register the first (admin)
        # account and send its token by default.
        client.headers.update(auth_headers(client, "admin@example.com"))
        yield client


TEST_PASSWORD = "Str0ng!Passw0rd-xyz"


def auth_headers(client: TestClient, email: str, password: str = TEST_PASSWORD) -> dict[str, str]:
    """Register (or log in) ``email`` and return an Authorization header."""
    from noesis.api.routes import v1_m3

    v1_m3._SHARED_RATE_LIMITER.reset()  # many test clients log in within a minute
    r = client.post("/v1/auth/register", json={"email": email, "password": password})
    if r.status_code not in (200, 201):
        r = client.post("/v1/auth/login", json={"email": email, "password": password})
    assert r.status_code in (200, 201), r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}
