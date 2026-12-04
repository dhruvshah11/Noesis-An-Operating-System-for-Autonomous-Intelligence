"""Redis and Qdrant are optional: reported ``disabled`` unless configured."""

from __future__ import annotations

import pytest

from noesis.api.routes import health


@pytest.fixture
def base_env(monkeypatch: pytest.MonkeyPatch, tmp_path) -> pytest.MonkeyPatch:  # type: ignore[no-untyped-def]
    from noesis.config import get_settings

    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("SECRET_KEY", "test-secret-key-change-me-for-tests-only")
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{(tmp_path / 'h.db').as_posix()}")
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("QDRANT_URL", raising=False)
    get_settings.cache_clear()
    yield monkeypatch
    get_settings.cache_clear()


async def test_unconfigured_services_are_disabled(base_env: pytest.MonkeyPatch) -> None:
    redis = await health._probe_redis()
    qdrant = await health._probe_qdrant()
    assert (redis.status, qdrant.status) == ("disabled", "disabled")
    assert redis.detail is not None and "REDIS_URL" in redis.detail
    assert qdrant.detail is not None and "QDRANT_URL" in qdrant.detail
    assert redis.error is None and qdrant.error is None


async def test_configured_qdrant_is_probed(base_env: pytest.MonkeyPatch) -> None:
    qdrant_client = pytest.importorskip("qdrant_client")
    from noesis.config import get_settings
    from noesis.database import qdrant as qdrant_mod

    base_env.setenv("QDRANT_URL", "http://localhost:6333")
    get_settings.cache_clear()
    store = qdrant_mod.QdrantStore(qdrant_client.AsyncQdrantClient(location=":memory:"))
    base_env.setattr(qdrant_mod, "get_qdrant", lambda settings=None: store)

    result = await health._probe_qdrant()
    assert result.status == "pass", result.error


async def test_configured_but_unreachable_redis_fails(base_env: pytest.MonkeyPatch) -> None:
    from noesis.config import get_settings
    from noesis.database import redis as redis_mod

    base_env.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    get_settings.cache_clear()
    base_env.setattr(redis_mod, "_CLIENT", None)

    result = await health._probe_redis()
    assert result.status == "fail"
    base_env.setattr(redis_mod, "_CLIENT", None)
