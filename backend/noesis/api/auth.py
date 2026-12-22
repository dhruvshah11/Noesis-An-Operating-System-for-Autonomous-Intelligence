"""Authentication + authorisation for the HTTP API.

* Users live in the ``users`` table; passwords are bcrypt/scrypt hashed.
* The first account registered on an empty database becomes the admin.
  After that, self-registration is closed unless ``ALLOW_REGISTRATION=true``.
* ``ADMIN_EMAIL`` + ``ADMIN_PASSWORD`` (optional) create the admin at startup
  for unattended deployments (e.g. a Jetson that boots straight into Noesis).
* Access tokens are HS256 JWTs whose ``sub`` is the user's UUID.
* ``AUTH_MODE=disabled`` is a single-user mode for a trusted local machine:
  every request acts as a built-in local admin.  Never expose that mode on a
  network.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID, uuid5

from fastapi import Header, HTTPException, Request, status

from noesis.config import get_settings
from noesis.logging import get_logger
from noesis.security import JWTDecodeError, JWTService, PasswordHasher
from noesis.services import api_keys, audit
from noesis.types import User

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from noesis.core.ports import UserRepositoryPort

log = get_logger(__name__)

LOCAL_USER_ID = uuid5(UUID("6ba7b810-9dad-11d1-80b4-00c04fd430c8"), "noesis:local-admin")
LOCAL_USER_EMAIL = "local@noesis.local"


@dataclass(frozen=True, slots=True)
class CurrentUser:
    id: UUID
    email: str
    full_name: str | None
    is_admin: bool

    @property
    def roles(self) -> tuple[str, ...]:
        return ("admin", "user") if self.is_admin else ("user",)

    def can_access(self, owner_id: str | UUID | None) -> bool:
        """Admins see everything; users only what they own (or unowned legacy rows)."""
        if self.is_admin:
            return True
        if owner_id is None or owner_id == "":
            return False
        return str(owner_id) == str(self.id)


def jwt_service() -> JWTService:
    s = get_settings()
    raw = s.secret_key.get_secret_value()
    secret = raw if len(raw) >= 32 else hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
    from datetime import timedelta

    return JWTService(
        secret=secret,
        issuer=f"noesis:{s.app_env}",
        access_token_ttl=timedelta(minutes=s.jwt_expire_minutes),
    )


async def user_repo(request: Request) -> UserRepositoryPort:
    from noesis.api.routes.v1_m5 import _get_container
    from noesis.core import ports

    container = await _get_container(request)
    return await container.get(ports.UserRepositoryPort)


def _to_current(u: User) -> CurrentUser:
    return CurrentUser(id=u.id, email=u.email, full_name=u.full_name, is_admin=u.is_admin)


async def ensure_local_user(repo: UserRepositoryPort) -> User:
    existing = await repo.get(LOCAL_USER_ID)
    if existing is not None:
        return existing
    return await repo.create(User(id=LOCAL_USER_ID, email=LOCAL_USER_EMAIL, full_name="Local admin", is_admin=True))


async def bootstrap_admin(repo: UserRepositoryPort) -> None:
    """Create the env-configured admin once (idempotent)."""
    s = get_settings()
    if s.auth_mode == "disabled":
        await ensure_local_user(repo)
        return
    if not s.admin_email or s.admin_password is None:
        return
    email = s.admin_email.strip().lower()
    if await repo.get_by_email(email) is not None:
        return
    pw = s.admin_password.get_secret_value()
    await repo.create(User(email=email, full_name="Administrator", is_admin=True, hashed_password=PasswordHasher().hash(pw)))
    log.info("auth.admin_bootstrapped", email=email)


async def current_user(request: Request, authorization: str | None = Header(default=None)) -> CurrentUser:
    """FastAPI dependency: the authenticated caller (raises 401/403)."""
    cached = getattr(request.state, "user", None)
    if isinstance(cached, CurrentUser):
        return cached
    s = get_settings()
    repo = await user_repo(request)
    if s.auth_mode == "disabled":
        user = _to_current(await ensure_local_user(repo))
        request.state.user = user
        request.state.auth_kind = "session"
        request.state.scopes = api_keys.ALL_SCOPES
        request.state.actor = "session"
        return user
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing bearer token", headers={"WWW-Authenticate": "Bearer"})
    token = authorization.split(maxsplit=1)[1].strip()
    auth_kind, scopes, actor = "session", api_keys.ALL_SCOPES, "session"
    if api_keys.looks_like_api_key(token):
        identity = await api_keys.authenticate(token)
        if identity is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid, expired or revoked API key", headers={"WWW-Authenticate": "Bearer"})
        user_id, auth_kind, scopes, actor = identity.user_id, "api_key", identity.scopes, f"api_key:{identity.prefix}"
    else:
        try:
            subject = jwt_service().decode(token, expected_use="access")
            user_id = UUID(subject.sub)
        except (JWTDecodeError, ValueError) as exc:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, f"invalid token: {exc}", headers={"WWW-Authenticate": "Bearer"}) from exc
    record = await repo.get(user_id)
    if record is None or not record.is_active:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "account not found or disabled", headers={"WWW-Authenticate": "Bearer"})
    user = _to_current(record)
    request.state.user = user
    request.state.auth_kind = auth_kind
    request.state.scopes = scopes
    request.state.actor = actor
    return user


def request_scopes(request: Request) -> frozenset[str]:
    """Scopes of the authenticated caller (a dashboard session has all of them)."""
    scopes = getattr(request.state, "scopes", None)
    return scopes if isinstance(scopes, frozenset) else api_keys.ALL_SCOPES


def request_actor(request: Request) -> str:
    """``"session"`` or ``"api_key:<prefix>"`` for the audit log."""
    return str(getattr(request.state, "actor", "session"))


def missing_scope_message(needed: tuple[str, ...]) -> str:
    wanted = " or ".join(f"'{s}'" for s in needed)
    return f"this API key does not have the {wanted} scope; create a key with it in Settings"


def require_scope(*any_of: str) -> Callable[[Request], Awaitable[None]]:
    """Dependency: the caller holds at least one of ``any_of`` (use after ``current_user``)."""

    async def check(request: Request) -> None:
        if request_scopes(request).isdisjoint(any_of):
            await audit.record_event(
                kind="scope.denied",
                user_id=str(get_user(request).id),
                actor=request_actor(request),
                action=request.method,
                target=request.url.path,
                outcome="denied",
                detail=f"needs {' or '.join(any_of)}",
            )
            raise HTTPException(status.HTTP_403_FORBIDDEN, missing_scope_message(any_of))

    return check


async def admin_user(request: Request, authorization: str | None = Header(default=None)) -> CurrentUser:
    user = await current_user(request, authorization)
    if not user.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "admin role required")
    return user


def get_user(request: Request) -> CurrentUser:
    """Read the user a router-level ``Depends(current_user)`` already resolved."""
    user = getattr(request.state, "user", None)
    if not isinstance(user, CurrentUser):  # pragma: no cover - programming error
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "not authenticated")
    return user


__all__ = [
    "LOCAL_USER_ID",
    "CurrentUser",
    "admin_user",
    "bootstrap_admin",
    "current_user",
    "ensure_local_user",
    "get_user",
    "jwt_service",
    "user_repo",
]
