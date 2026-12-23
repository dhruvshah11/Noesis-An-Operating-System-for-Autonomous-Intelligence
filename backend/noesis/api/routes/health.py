"""
Health + Readiness probes.

Three endpoints (standard for Kubernetes-style deployments):

* ``GET  /health/livez``    — Liveness: 200 if the Python process is alive.
* ``GET  /health/readyz``   — Readiness: 200 when the SQL database answers.
                              Redis and Qdrant are optional: they are probed
                              only when their URL is configured and are
                              reported as ``disabled`` otherwise.
* ``GET  /health``          — Convenience alias for readyz, including a
                              pretty summary of subsystem statuses.
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, Literal

from fastapi import APIRouter, Request
from sqlalchemy import text

from noesis.api.deps import RequestID, err_envelope, ok_envelope
from noesis.config import get_settings
from noesis.database.sql import async_session
from noesis.logging import get_logger
from noesis.types import APIEnvelope

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

log = get_logger(__name__)
router = APIRouter(prefix="/health", tags=["health"])


Status = Literal["pass", "warn", "fail", "disabled"]


@dataclass(slots=True)
class SubsystemHealth:
    name: str
    status: Status
    latency_ms: float
    error: str | None = None
    detail: str | None = None


def _disabled(name: str, env_var: str) -> SubsystemHealth:
    return SubsystemHealth(name, "disabled", 0.0, detail=f"Not configured (set {env_var} to enable)")


async def _probe_sqlite() -> SubsystemHealth:
    try:
        t0 = asyncio.get_event_loop().time()
        async with async_session()() as sess:
            (await sess.execute(text("SELECT 1"))).scalar_one()
        return SubsystemHealth("sql", "pass", round((asyncio.get_event_loop().time() - t0) * 1000, 2))
    except Exception as exc:
        log.warning("health.sql.fail", error=str(exc))
        return SubsystemHealth("sql", "fail", 0.0, error=str(exc))


async def _probe_redis() -> SubsystemHealth:
    if not get_settings().redis_url:
        return _disabled("redis", "REDIS_URL")
    try:
        from noesis.database.redis import get_redis

        t0 = asyncio.get_event_loop().time()
        client = get_redis()
        await client.ping()
        return SubsystemHealth("redis", "pass", round((asyncio.get_event_loop().time() - t0) * 1000, 2))
    except Exception as exc:
        log.warning("health.redis.fail", error=str(exc))
        return SubsystemHealth("redis", "fail", 0.0, error=str(exc))


async def _probe_qdrant() -> SubsystemHealth:
    if not get_settings().qdrant_url:
        return _disabled("qdrant", "QDRANT_URL")
    try:
        from noesis.database.qdrant import get_qdrant

        t0 = asyncio.get_event_loop().time()
        store = get_qdrant()
        # Listing collections is the lightest "does the server respond?" call.
        await store.client.get_collections()
        return SubsystemHealth("qdrant", "pass", round((asyncio.get_event_loop().time() - t0) * 1000, 2))
    except Exception as exc:
        log.warning("health.qdrant.fail", error=str(exc))
        return SubsystemHealth("qdrant", "fail", 0.0, error=str(exc))


@router.get("/livez", response_model=APIEnvelope[dict])
async def livez(request_id: RequestID) -> APIEnvelope[object]:
    """Liveness probe — always responds 200 while the app is alive."""
    return ok_envelope({"status": "pass"}, request_id=request_id)


async def _bounded(probe: Callable[[], Awaitable[SubsystemHealth]], name: str, timeout_s: float = 2.0) -> SubsystemHealth:
    try:
        return await asyncio.wait_for(probe(), timeout=timeout_s)
    except TimeoutError:
        return SubsystemHealth(name, "fail", timeout_s * 1000, error="timed out")


@router.get("/readyz", response_model=APIEnvelope[dict])
async def readyz(request_id: RequestID, request: Request) -> Any:
    """Readiness: the SQL database must answer.  Redis and Qdrant are optional
    accelerators (the knowledge base runs on SQL alone) and are reported, not
    required; the model status is included for operators."""
    sql, redis, qdrant = await asyncio.gather(_bounded(_probe_sqlite, "sql"), _bounded(_probe_redis, "redis"), _bounded(_probe_qdrant, "qdrant"))
    llm = getattr(request.app.state, "llm_status", None) or {}
    checks: dict[str, Any] = {
        "sql": {**asdict(sql), "required": True},
        "redis": {**asdict(redis), "required": False},
        "qdrant": {**asdict(qdrant), "required": False},
        "llm": {
            "name": "llm",
            "status": "pass" if llm.get("enabled") else "degraded",
            "required": False,
            "detail": llm.get("reason", ""),
            "model": llm.get("model"),
        },
        "sandbox": await asyncio.to_thread(_sandbox_check),
    }
    overall: Status = "pass" if sql.status == "pass" else "fail"
    payload = {"status": overall, "checks": checks}
    if overall == "pass":
        return ok_envelope(payload, request_id=request_id)
    from fastapi.responses import JSONResponse

    body = err_envelope("SQL database is unavailable", request_id=request_id, meta=payload)
    return JSONResponse(status_code=503, content=body.model_dump(mode="json"))


def _sandbox_check() -> dict[str, Any]:
    """How generated code is isolated on this host (probed once, then cached)."""
    from noesis.config import get_settings
    from noesis.tools import sandbox

    try:
        current = sandbox.effective(get_settings().sandbox_mode)
    except sandbox.SandboxUnavailable as exc:
        return {"name": "sandbox", "status": "fail", "required": False, "level": "unavailable", "detail": str(exc)}
    detail = current.detail + (f" ({current.reason})" if current.reason else "")
    return {"name": "sandbox", "status": "pass" if current.isolated else "degraded", "required": False, "level": current.level, "detail": detail}


@router.get("", response_model=APIEnvelope[dict])
async def health(request_id: RequestID, request: Request) -> Any:
    """Combined health view (convenience alias for /readyz)."""
    return await readyz(request_id, request)
