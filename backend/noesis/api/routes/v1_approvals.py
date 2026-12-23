"""Approval gates API: see and decide the agent actions waiting for a person."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict

from noesis.api.auth import get_user
from noesis.api.deps import RequestID, ok_envelope
from noesis.types import APIEnvelope

if TYPE_CHECKING:
    from noesis.services.approvals import ApprovalGate

router = APIRouter(tags=["approvals"])


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approve: bool


def _gate(request: Request) -> ApprovalGate:
    gate: ApprovalGate | None = getattr(request.app.state, "approvals", None)
    if gate is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "approvals are not available")
    return gate


@router.get("/approvals", response_model=APIEnvelope)
async def list_approvals(
    request: Request,
    req_id: RequestID,
    everyone: Annotated[bool, Query(alias="all")] = False,
    history: Annotated[bool, Query(description="Include requests that were already decided.")] = False,
) -> APIEnvelope[object]:
    """Requests waiting for the caller (administrators may ask for everyone's with ``all=true``)."""
    gate, user = _gate(request), get_user(request)
    if everyone and not user.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "only an administrator can see every user's approval requests")
    rows = gate.listing(user_id=None if everyone else str(user.id), pending_only=not history)
    return ok_envelope(rows, request_id=req_id, meta={"enabled": gate.enabled, "rules": gate.describe_rules(), "timeout_s": gate.timeout_s})


@router.post("/approvals/{approval_id}", response_model=APIEnvelope)
async def decide_approval(request: Request, req_id: RequestID, approval_id: str, body: Decision) -> APIEnvelope[object]:
    """Approve or deny one request.  Needs a dashboard session: an API key cannot approve what it asked for."""
    if getattr(request.state, "auth_kind", "session") != "session":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "sign in to approve or deny; an API key cannot do this")
    gate, user = _gate(request), get_user(request)
    item = gate.get(approval_id)
    if item is None or not (user.is_admin or item.user_id == str(user.id)):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "approval request not found")
    decided = await gate.decide(approval_id, approve=body.approve, decided_by=user.email)
    if decided is None:
        raise HTTPException(status.HTTP_409_CONFLICT, f"this request was already {item.status}")
    return ok_envelope(decided.to_dict(), request_id=req_id)
