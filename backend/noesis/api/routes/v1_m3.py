"""
M3 auth + observability routes.

Auth endpoints:
  * GET  /v1/auth/status    — public: auth mode + whether registration is open
  * POST /v1/auth/register  — create an account (first account becomes admin)
  * POST /v1/auth/login     — email + password → access + refresh JWTs
  * GET  /v1/auth/me        — the authenticated user's profile
  * POST /v1/auth/refresh   — present bearer refresh token → new access token

Observability endpoints (M3 gate):
  * GET /v1/observability/summary  — token costs, latency percentiles, tool-trace top-N

Both modules depend on :mod:`astra.security` (JWTService / PasswordHasher / RateLimiter)
and use the existing FastAPI ``Depends`` injection pattern from :mod:`astra.api.deps`.
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field

from noesis.security import (
    InMemoryRateLimiter,
    InputSanitiser,
    JWTDecodeError,
    JWTService,
    JWTSubject,
    PasswordHasher,
    RateLimitExceeded,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

# ---------------------------------------------------------------------------
# Shared dependencies
# ---------------------------------------------------------------------------


def get_jwt_service() -> JWTService:
    """JWT signer/verifier configured from settings (stateless)."""
    from noesis.api.auth import jwt_service

    return jwt_service()


def get_hasher() -> PasswordHasher:
    return PasswordHasher()


def get_sanitiser() -> InputSanitiser:
    return InputSanitiser()


# In-memory rate limiter shared across requests.  Production deployments can
# swap to SlowapiRateLimiter with Redis storage via DI-container override.
_SHARED_RATE_LIMITER = InMemoryRateLimiter()


def get_rate_limiter() -> InMemoryRateLimiter:
    return _SHARED_RATE_LIMITER


def _client_id(request: Request, authorization: str | None) -> str:
    # rate-limit key: request client IP + (optionally) user sub once authorised
    forwarded = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
    ip = forwarded or (request.client.host if request.client else "unknown")
    if authorization and authorization.lower().startswith("bearer "):
        return "user:" + authorization[-12:] + "@" + ip
    return "anon:" + ip


# ---------------------------------------------------------------------------
# Auth route models + router
# ---------------------------------------------------------------------------


class LoginRequest(BaseModel):
    """``email`` is the login name; ``user_id`` is accepted as an alias."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    email: str | None = Field(default=None, min_length=3, max_length=255)
    user_id: str | None = Field(default=None, min_length=2, max_length=255)
    password: str = Field(min_length=8, max_length=4096)

    @property
    def login(self) -> str:
        return (self.email or self.user_id or "").strip().lower()


class RegisterRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    email: str = Field(min_length=3, max_length=255, pattern=r"^[^@\s]+@[^@\s]+$")
    password: str = Field(min_length=10, max_length=4096)
    full_name: str | None = Field(default=None, max_length=255)


class TokenPair(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "Bearer"
    expires_in_s: int
    user: dict[str, Any] | None = None


class MeResponse(BaseModel):
    sub: str
    email: str
    full_name: str | None = None
    is_admin: bool = False
    roles: list[str]
    jti: str = ""
    issued_at: str = ""
    expires_at: str = ""
    token_use: str = "access"


auth_router = APIRouter(tags=["auth"])


def _user_public(user: Any) -> dict[str, Any]:
    return {"id": str(user.id), "email": user.email, "full_name": user.full_name, "is_admin": bool(user.is_admin)}


def _issue(jwt: JWTService, user: Any) -> TokenPair:
    roles = ("admin", "user") if user.is_admin else ("user",)
    return TokenPair(
        access_token=jwt.sign(subject=str(user.id), kind="access", roles=roles),
        refresh_token=jwt.sign(subject=str(user.id), kind="refresh", roles=roles),
        expires_in_s=int(jwt.access_ttl.total_seconds()),
        user=_user_public(user),
    )


async def _registration_open(repo: Any) -> tuple[bool, bool]:
    from noesis.config import get_settings
    from noesis.types import PageParams

    page = await repo.list(PageParams(limit=2))
    from noesis.api.auth import LOCAL_USER_ID

    has_users = any(u.id != LOCAL_USER_ID for u in page.items)
    return (not has_users) or bool(get_settings().allow_registration), has_users


@auth_router.get("/auth/status")
async def auth_status(request: Request) -> dict[str, Any]:
    """Public: tells the UI whether to show sign-in, first-run setup, or nothing."""
    from noesis.api.auth import user_repo
    from noesis.config import get_settings

    s = get_settings()
    open_, has_users = await _registration_open(await user_repo(request))
    return {"auth_mode": s.auth_mode, "registration_open": open_, "has_users": has_users}


@auth_router.post("/auth/register", response_model=TokenPair, status_code=status.HTTP_201_CREATED)
async def register(
    request: Request,
    payload: RegisterRequest,
    jwt: JWTService = Depends(get_jwt_service),
    hasher: PasswordHasher = Depends(get_hasher),
    rate: InMemoryRateLimiter = Depends(get_rate_limiter),
) -> TokenPair:
    from noesis.api.auth import user_repo
    from noesis.types import User

    try:
        rate.check(key=f"register:{_client_id(request, None)}", limit=10, window_s=300)
    except RateLimitExceeded as exc:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, detail={"retry_after_s": exc.retry_after_s}) from exc
    ok, reasons = InputSanitiser.validate_password_strength(payload.password)
    if not ok:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail={"msg": "weak password", "reasons": reasons})
    repo = await user_repo(request)
    open_, has_users = await _registration_open(repo)
    if not open_:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "registration is closed; ask an admin for an account")
    email = payload.email.lower()
    if await repo.get_by_email(email) is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "an account with this email already exists")
    user = await repo.create(User(email=email, full_name=payload.full_name, is_admin=not has_users, hashed_password=hasher.hash(payload.password)))
    return _issue(jwt, user)


@auth_router.post("/auth/login", response_model=TokenPair, status_code=status.HTTP_200_OK)
async def login(
    request: Request,
    payload: LoginRequest,
    jwt: JWTService = Depends(get_jwt_service),
    hasher: PasswordHasher = Depends(get_hasher),
    rate: InMemoryRateLimiter = Depends(get_rate_limiter),
) -> TokenPair:
    from noesis.api.auth import user_repo

    login_name = payload.login
    key = f"login:{_client_id(request, None)}:{login_name}"
    try:
        rate.check(key=key, limit=5, window_s=60)
    except RateLimitExceeded as exc:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, detail={"retry_after_s": exc.retry_after_s}) from exc
    repo = await user_repo(request)
    user = await repo.get_by_email(login_name) if login_name else None
    if user is None or not user.hashed_password or not user.is_active:
        hasher.verify("bad-password", hasher.hash("dummy-verify-salt"))  # equalise timing
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid credentials", headers={"WWW-Authenticate": "Bearer"})
    if not hasher.verify(payload.password, user.hashed_password):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid credentials", headers={"WWW-Authenticate": "Bearer"})
    return _issue(jwt, user)


def _bearer_token(authorization: str | None = Header(default=None)) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return authorization.split(maxsplit=1)[1].strip()


def require_auth(
    expected_use: str = "access",
    require_any_role: Iterable[str] | None = None,
) -> Any:
    """Build a ``Depends`` callable that enforces JWT validity + optional roles."""

    roles_needed = set(require_any_role) if require_any_role else set()

    def _inner(
        raw_token: str = Depends(_bearer_token),
        jwt: JWTService = Depends(get_jwt_service),
    ) -> JWTSubject:
        try:
            subject = jwt.decode(raw_token, expected_use=expected_use)
        except JWTDecodeError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=str(exc),
                headers={"WWW-Authenticate": "Bearer"},
            ) from exc
        if roles_needed and not roles_needed.intersection(subject.roles):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"requires any role: {sorted(roles_needed)}",
            )
        return subject

    return _inner


@auth_router.get("/auth/me", response_model=MeResponse)
async def me(request: Request, authorization: str | None = Header(default=None)) -> MeResponse:
    from noesis.api.auth import current_user

    user = await current_user(request, authorization)
    out = MeResponse(sub=str(user.id), email=user.email, full_name=user.full_name, is_admin=user.is_admin, roles=list(user.roles))
    if authorization and authorization.lower().startswith("bearer "):
        try:
            subject = get_jwt_service().decode(authorization.split(maxsplit=1)[1].strip())
            out.jti = subject.jti
            out.issued_at = subject.iat.isoformat().replace("+00:00", "Z")
            out.expires_at = subject.exp.isoformat().replace("+00:00", "Z")
        except JWTDecodeError:
            pass
    return out


@auth_router.post("/auth/refresh", response_model=TokenPair)
async def refresh(
    request: Request,
    raw_token: str = Depends(_bearer_token),
    jwt: JWTService = Depends(get_jwt_service),
    rate: InMemoryRateLimiter = Depends(get_rate_limiter),
) -> TokenPair:
    from uuid import UUID

    from noesis.api.auth import user_repo

    key = f"refresh:{raw_token[-10:]}"
    try:
        rate.check(key=key, limit=20, window_s=60)
    except RateLimitExceeded as exc:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, detail={"retry_after_s": exc.retry_after_s}) from exc
    try:
        subject = jwt.decode(raw_token, expected_use="refresh")
        user_id = UUID(subject.sub)
    except (JWTDecodeError, ValueError) as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    user = await (await user_repo(request)).get(user_id)
    if user is None or not user.is_active:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="account not found or disabled")
    roles = ("admin", "user") if user.is_admin else ("user",)
    access = jwt.sign(subject=str(user.id), kind="access", roles=roles, extra={"refresh_jti": subject.jti})
    return TokenPair(
        access_token=access,
        refresh_token=raw_token,  # reuse refresh (keep same jti / expiry)
        expires_in_s=int(jwt.access_ttl.total_seconds()),
        user=_user_public(user),
    )


# ---------------------------------------------------------------------------
# Observability route models + router
# ---------------------------------------------------------------------------


class ToolTraceSummary(BaseModel):
    tool_name: str
    invocations: int
    p50_ms: int
    p95_ms: int
    total_ms: int
    errors: int


class ObservabilitySummary(BaseModel):
    window_s: int
    total_requests: int
    total_token_cost_usd: float
    total_prompt_tokens: int
    total_completion_tokens: int
    latency_p50_ms: int
    latency_p95_ms: int
    tools: list[ToolTraceSummary]
    errors: int


# In-memory circular buffer — enough for the M3 alpha observability gate.
# Production replaces with Prometheus / ClickHouse via a `MetricsPort` adapter.
@dataclass
class _MetricsRing:
    lock: Any
    requests: deque
    tool_traces: deque


_METRICS: _MetricsRing = _MetricsRing(
    lock=__import__("threading").RLock(),
    requests=deque(maxlen=10_000),
    tool_traces=deque(maxlen=20_000),
)


def record_request(*, duration_ms: int, tokens_prompt: int = 0, tokens_completion: int = 0, cost_usd: float = 0.0, error: bool = False) -> None:
    """Called by the kernel / middleware after each request.  Thread-safe."""
    with _METRICS.lock:
        _METRICS.requests.append(
            {
                "ts": time.monotonic(),
                "duration_ms": int(duration_ms),
                "p": int(tokens_prompt),
                "c": int(tokens_completion),
                "$": float(cost_usd),
                "err": bool(error),
            }
        )


def record_tool_trace(*, tool_name: str, duration_ms: int, error: bool = False) -> None:
    with _METRICS.lock:
        _METRICS.tool_traces.append(
            {
                "ts": time.monotonic(),
                "tool": str(tool_name),
                "ms": int(duration_ms),
                "err": bool(error),
            }
        )


def _percentile(values: list[int], pct: float) -> int:
    if not values:
        return 0
    vs = sorted(values)
    if len(vs) == 1:
        return vs[0]
    k = (len(vs) - 1) * pct
    f = int(k)
    c = min(len(vs) - 1, f + 1)
    if f == c:
        return vs[f]
    return int(vs[f] + (vs[c] - vs[f]) * (k - f))


observability_router = APIRouter(tags=["observability"])


@observability_router.get("/observability/summary", response_model=ObservabilitySummary)
async def observability_summary(
    request: Request,
    window_s: int = 600,
    authorization: str | None = Header(default=None),
) -> ObservabilitySummary:
    from noesis.api.auth import admin_user

    await admin_user(request, authorization)
    now = time.monotonic()
    cutoff = now - max(1, window_s)
    with _METRICS.lock:
        reqs = [r for r in _METRICS.requests if r["ts"] >= cutoff]
        tools = [t for t in _METRICS.tool_traces if t["ts"] >= cutoff]
    latencies = [r["duration_ms"] for r in reqs]
    per_tool: dict[str, list[int]] = {}
    per_tool_errors: dict[str, int] = {}
    for t in tools:
        per_tool.setdefault(t["tool"], []).append(t["ms"])
        per_tool_errors[t["tool"]] = per_tool_errors.get(t["tool"], 0) + int(t["err"])
    tool_rows: list[ToolTraceSummary] = []
    for name in sorted(per_tool):
        lats = per_tool[name]
        tool_rows.append(
            ToolTraceSummary(
                tool_name=name,
                invocations=len(lats),
                p50_ms=_percentile(lats, 0.5),
                p95_ms=_percentile(lats, 0.95),
                total_ms=sum(lats),
                errors=per_tool_errors.get(name, 0),
            )
        )
    return ObservabilitySummary(
        window_s=window_s,
        total_requests=len(reqs),
        total_token_cost_usd=round(sum(r["$"] for r in reqs), 6),
        total_prompt_tokens=sum(r["p"] for r in reqs),
        total_completion_tokens=sum(r["c"] for r in reqs),
        latency_p50_ms=_percentile(latencies, 0.5),
        latency_p95_ms=_percentile(latencies, 0.95),
        tools=tool_rows,
        errors=sum(1 for r in reqs if r["err"]),
    )


# ---------------------------------------------------------------------------
# Module exports
# ---------------------------------------------------------------------------

__all__ = [
    "auth_router",
    "get_hasher",
    "get_jwt_service",
    "get_sanitiser",
    "observability_router",
    "record_request",
    "record_tool_trace",
    "require_auth",
]
