"""Administration (``/v1/admin``): accounts and database backup.

Admins only, and only from a signed-in session: an API key cannot manage
accounts or download the database, even an admin's key with full access.
"""

from __future__ import annotations

import asyncio
import sqlite3
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID  # noqa: TC003 - FastAPI resolves the path parameter type at runtime

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from starlette.background import BackgroundTask

from noesis.api.auth import get_user, request_actor
from noesis.api.deps import RequestID, ok_envelope
from noesis.config import get_settings
from noesis.database import models
from noesis.database.sql import session_scope
from noesis.security import InputSanitiser, PasswordHasher
from noesis.services import audit
from noesis.types import APIEnvelope

router = APIRouter(tags=["admin"])

_EMAIL = r"^[^@\s]+@[^@\s]+$"


class CreateUserReq(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    email: str = Field(min_length=3, max_length=255, pattern=_EMAIL)
    password: str = Field(min_length=10, max_length=4096)
    full_name: str | None = Field(default=None, max_length=255)
    is_admin: bool = False


class UpdateUserReq(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    full_name: str | None = Field(default=None, max_length=255)
    is_admin: bool | None = None
    is_active: bool | None = None
    password: str | None = Field(default=None, min_length=10, max_length=4096)


def _require_admin_session(request: Request) -> None:
    if not get_user(request).is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "admin role required")
    if getattr(request.state, "auth_kind", "session") != "session":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "sign in as an admin to do this; an API key cannot")


def _check_password(password: str) -> None:
    ok, reasons = InputSanitiser.validate_password_strength(password)
    if not ok:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "weak password: " + "; ".join(reasons))


def _public(user: models.User) -> dict[str, object]:
    return {
        "id": str(user.id),
        "email": user.email,
        "full_name": user.full_name,
        "is_admin": user.is_admin,
        "is_active": user.is_active,
        "created_at": user.created_at.isoformat() if user.created_at else None,
    }


@router.get("/admin/users", response_model=APIEnvelope)
async def list_users(request: Request, req_id: RequestID) -> APIEnvelope[object]:
    _require_admin_session(request)
    async with session_scope() as session:
        users = (await session.execute(select(models.User).order_by(models.User.created_at))).scalars().all()
        return ok_envelope([_public(u) for u in users], request_id=req_id, meta={"you": str(get_user(request).id)})


@router.post("/admin/users", response_model=APIEnvelope, status_code=status.HTTP_201_CREATED)
async def create_user(request: Request, req_id: RequestID, body: CreateUserReq) -> APIEnvelope[object]:
    """Create an account.  This is how people get in when registration is closed."""
    _require_admin_session(request)
    _check_password(body.password)
    email = body.email.lower()
    async with session_scope() as session:
        taken = (await session.execute(select(func.count()).select_from(models.User).where(models.User.email == email))).scalar_one()
        if taken:
            raise HTTPException(status.HTTP_409_CONFLICT, "an account with this email already exists")
        user = models.User(email=email, full_name=body.full_name, is_admin=body.is_admin, hashed_password=PasswordHasher().hash(body.password))
        session.add(user)
        await session.flush()
        created = _public(user)
    admin = get_user(request)
    detail = "role: admin" if body.is_admin else "role: user"
    await audit.record_event(kind="user.created", action="create", user_id=str(admin.id), actor=request_actor(request), target=email, detail=detail)
    return ok_envelope(created, request_id=req_id)


@router.patch("/admin/users/{user_id}", response_model=APIEnvelope)
async def update_user(request: Request, req_id: RequestID, user_id: UUID, body: UpdateUserReq) -> APIEnvelope[object]:
    """Rename, promote or demote, disable or enable an account, or set a new password."""
    _require_admin_session(request)
    admin = get_user(request)
    if user_id == admin.id and (body.is_admin is False or body.is_active is False):
        # Whoever is making the change stays an active admin, so there is always one left.
        raise HTTPException(status.HTTP_409_CONFLICT, "you cannot disable or demote your own account; ask another admin")
    if body.password is not None:
        _check_password(body.password)
    changes: list[str] = []
    async with session_scope() as session:
        user = await session.get(models.User, user_id)
        if user is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such account")
        if "full_name" in body.model_fields_set and body.full_name != user.full_name:
            user.full_name = body.full_name
            changes.append("renamed")
        if body.is_admin is not None and body.is_admin != user.is_admin:
            user.is_admin = body.is_admin
            changes.append("made admin" if body.is_admin else "admin removed")
        if body.is_active is not None and body.is_active != user.is_active:
            user.is_active = body.is_active
            changes.append("enabled" if body.is_active else "disabled")
        if body.password is not None:
            user.hashed_password = PasswordHasher().hash(body.password)
            changes.append("password reset")
        await session.flush()
        updated, email = _public(user), user.email
    if changes:
        await audit.record_event(
            kind="user.updated", action="update", user_id=str(admin.id), actor=request_actor(request), target=email, detail=", ".join(changes)
        )
    return ok_envelope(updated, request_id=req_id, meta={"changes": changes})


def _sqlite_path() -> Path | None:
    url = get_settings().database_url
    if not url.startswith("sqlite") or ":memory:" in url:
        return None
    return Path(url.split("///", 1)[1].split("?", 1)[0])


def _snapshot(source: Path, target: Path) -> None:
    """A consistent copy of a live database, taken with SQLite's online backup (safe while the server is writing)."""
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


@router.get("/admin/backup")
async def download_backup(request: Request) -> FileResponse:
    """Download a consistent snapshot of the database: accounts, conversations, runs, memory and the audit log."""
    _require_admin_session(request)
    source = _sqlite_path()
    if source is None or not source.exists():
        raise HTTPException(
            status.HTTP_409_CONFLICT, "backup download is for the built-in SQLite database; back up an external database with its own tools"
        )
    tmp = Path(tempfile.mkdtemp(prefix="noesis-backup-"))
    target = tmp / "noesis.db"
    await audit.flush()  # entries still queued belong in the backup
    await asyncio.to_thread(_snapshot, source, target)
    admin = get_user(request)
    size = target.stat().st_size
    await audit.record_event(
        kind="backup.downloaded", action="download", user_id=str(admin.id), actor=request_actor(request), target="database", detail=f"{size} bytes"
    )

    def cleanup() -> None:
        target.unlink(missing_ok=True)
        tmp.rmdir()

    name = f"noesis-backup-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}.db"
    return FileResponse(target, media_type="application/vnd.sqlite3", filename=name, background=BackgroundTask(cleanup))


__all__ = ["router"]
