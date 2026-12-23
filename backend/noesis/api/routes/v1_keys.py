"""Personal API keys: create, list and revoke (``/v1/auth/api-keys``).

Managing keys requires a signed-in session; an API key cannot create or
revoke keys.
"""

from __future__ import annotations

from uuid import UUID  # noqa: TC003 - FastAPI resolves the path parameter type at runtime

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field

from noesis.api.auth import get_user
from noesis.api.deps import RequestID, ok_envelope
from noesis.services import api_keys, audit
from noesis.types import APIEnvelope

router = APIRouter(tags=["auth"])


class CreateKeyReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    # Omitted or empty = full access ("api").
    scopes: list[str] | None = Field(default=None, max_length=len(api_keys.SCOPES))
    expires_in_days: int | None = Field(default=None, ge=1, le=api_keys.MAX_EXPIRY_DAYS)


def _require_session(request: Request) -> None:
    if getattr(request.state, "auth_kind", "session") != "session":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "sign in to manage API keys; an API key cannot do this")


@router.get("/auth/api-keys", response_model=APIEnvelope)
async def list_api_keys(request: Request, req_id: RequestID) -> APIEnvelope[object]:
    _require_session(request)
    scopes = [{"name": name, "description": text} for name, text in api_keys.SCOPES.items()]
    return ok_envelope(await api_keys.list_keys(get_user(request).id), request_id=req_id, meta={"scopes": scopes})


@router.post("/auth/api-keys", response_model=APIEnvelope, status_code=status.HTTP_201_CREATED)
async def create_api_key(request: Request, req_id: RequestID, body: CreateKeyReq) -> APIEnvelope[object]:
    """Create a key.  The secret is in the response once and cannot be read again."""
    _require_session(request)
    user = get_user(request)
    try:
        record, secret = await api_keys.create_key(user.id, body.name, scopes=body.scopes, expires_in_days=body.expires_in_days)
    except api_keys.ApiKeyLimitReached:
        raise HTTPException(status.HTTP_409_CONFLICT, f"at most {api_keys.MAX_KEYS_PER_USER} active keys per account; revoke one first") from None
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from None
    detail = f"scopes: {' '.join(record['scopes'])}" + (f"; expires {record['expires_at']}" if record["expires_at"] else "")
    await audit.record_event(
        kind="key.created", action="create", user_id=str(user.id), target=f"{record['prefix']} ({record['name']})", detail=detail
    )
    return ok_envelope({**record, "key": secret}, request_id=req_id)


@router.delete("/auth/api-keys/{key_id}", response_model=APIEnvelope)
async def revoke_api_key(request: Request, req_id: RequestID, key_id: UUID) -> APIEnvelope[object]:
    _require_session(request)
    user = get_user(request)
    record = await api_keys.revoke_key(user.id, key_id)
    if record is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "API key not found")
    await audit.record_event(kind="key.revoked", action="revoke", user_id=str(user.id), target=f"{record['prefix']} ({record['name']})")
    return ok_envelope({"revoked": True}, request_id=req_id)
