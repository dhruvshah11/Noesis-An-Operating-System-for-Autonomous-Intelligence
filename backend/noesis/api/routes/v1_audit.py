"""Audit log API: read, verify and export the permanent record of agent actions."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse

from noesis.api.auth import get_user
from noesis.api.deps import RequestID, ok_envelope
from noesis.services import audit
from noesis.types import APIEnvelope

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

router = APIRouter(tags=["audit"])

Everyone = Annotated[bool, Query(alias="all", description="Administrators: include every user's entries.")]


def _owner_filter(request: Request, everyone: bool) -> str | None:
    """The user whose entries the caller may see; ``None`` means all users (administrators only)."""
    user = get_user(request)
    if everyone:
        if not user.is_admin:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "only an administrator can read every user's audit entries")
        return None
    return str(user.id)


@router.get("/audit", response_model=APIEnvelope)
async def list_audit(
    request: Request,
    req_id: RequestID,
    everyone: Everyone = False,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    before_seq: Annotated[int | None, Query(ge=1)] = None,
    outcome: Annotated[str | None, Query(pattern="^(ok|denied|error)$")] = None,
    kind: Annotated[str | None, Query(max_length=48)] = None,
    actor: Annotated[str | None, Query(max_length=64)] = None,
) -> APIEnvelope[object]:
    """Newest entries first; page backwards with ``before_seq``."""
    owner = _owner_filter(request, everyone)
    entries = await audit.list_entries(user_id=owner, limit=limit, before_seq=before_seq, outcome=outcome, kind=kind, actor=actor)
    next_before = entries[-1]["seq"] if len(entries) == limit else None
    return ok_envelope(entries, request_id=req_id, meta={"summary": await audit.summary(user_id=owner), "next_before_seq": next_before})


@router.get("/audit/verify", response_model=APIEnvelope)
async def verify_audit(req_id: RequestID) -> APIEnvelope[object]:
    """Recompute the hash chain over the whole log.

    Open to every signed-in user: the result (intact or not, entry count, head
    hash) reveals nothing about other users' activity.
    """
    return ok_envelope(await audit.verify(), request_id=req_id)


@router.get("/audit/export")
async def export_audit(request: Request, everyone: Everyone = False) -> StreamingResponse:
    """The log as JSON Lines, oldest first, with each entry's hash and previous hash."""
    owner = _owner_filter(request, everyone)

    async def lines() -> AsyncIterator[str]:
        async for line in audit.export_jsonl(user_id=owner):
            yield line

    headers = {"Content-Disposition": 'attachment; filename="noesis-audit-log.jsonl"', "Cache-Control": "no-store"}
    return StreamingResponse(lines(), media_type="application/x-ndjson", headers=headers)
