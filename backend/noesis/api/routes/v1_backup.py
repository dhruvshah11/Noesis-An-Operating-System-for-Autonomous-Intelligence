"""Database backup (``GET /v1/backup``).

For a signed-in session only: the file holds every account's data, so an
API key cannot download it, even one with full access.
"""

from __future__ import annotations

import asyncio
import shutil
import sqlite3
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import StreamingResponse

from noesis.api.auth import get_user, request_actor
from noesis.config import get_settings
from noesis.services import audit

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

router = APIRouter(tags=["system"])


def _require_session(request: Request) -> None:
    if getattr(request.state, "auth_kind", "session") != "session":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "sign in to download a backup; an API key cannot do this")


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


@router.get("/backup")
async def download_backup(request: Request) -> StreamingResponse:
    """Download a consistent snapshot of the database: accounts, conversations, runs, memory and the audit log."""
    _require_session(request)
    source = _sqlite_path()
    if source is None or not source.exists():
        raise HTTPException(status.HTTP_409_CONFLICT, "backup download is for the built-in SQLite database; use your database's own backup tools")
    tmp = Path(tempfile.mkdtemp(prefix="noesis-backup-"))
    target = tmp / "noesis.db"

    def cleanup() -> None:
        # The copy holds password hashes: it must not outlive the download, however that ends.
        shutil.rmtree(tmp, ignore_errors=True)

    try:
        await audit.flush()  # entries still queued belong in the backup
        await asyncio.to_thread(_snapshot, source, target)
        size = target.stat().st_size
        user = get_user(request)
        await audit.record_event(
            kind="backup.downloaded", action="download", user_id=str(user.id), actor=request_actor(request), target="database", detail=f"{size} bytes"
        )
    except BaseException:
        cleanup()
        raise

    async def stream() -> AsyncIterator[bytes]:
        try:
            with target.open("rb") as fh:
                while chunk := await asyncio.to_thread(fh.read, 1024 * 1024):
                    yield chunk
        finally:
            cleanup()  # also when the client goes away mid-download

    name = f"noesis-backup-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}.db"
    headers = {"Content-Disposition": f'attachment; filename="{name}"', "Content-Length": str(size)}
    return StreamingResponse(stream(), media_type="application/vnd.sqlite3", headers=headers)


__all__ = ["router"]
