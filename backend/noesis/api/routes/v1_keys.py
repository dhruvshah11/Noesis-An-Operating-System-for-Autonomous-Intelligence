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
from noesis.services import api_keys
from noesis.types import APIEnvelope

router = APIRouter(tags=["auth"])


class CreateKeyReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)


def _require_session(request: Request) -> None:
    if getattr(request.state, "auth_kind", "session") != "session":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "sign in to manage API keys; an API key cannot do this")


@router.get("/auth/api-keys", response_model=APIEnvelope)
async def list_api_keys(request: Request, req_id: RequestID) -> APIEnvelope[object]:
    _require_session(request)
    return ok_envelope(await api_keys.list_keys(get_user(request).id), request_id=req_id)


@router.post("/auth/api-keys", response_model=APIEnvelope, status_code=status.HTTP_201_CREATED)
async def create_api_key(request: Request, req_id: RequestID, body: CreateKeyReq) -> APIEnvelope[object]:
    """Create a key.  The secret is in the response once and cannot be read again."""
    _require_session(request)
    try:
        record, secret = await api_keys.create_key(get_user(request).id, body.name)
    except api_keys.ApiKeyLimitReached:
        raise HTTPException(status.HTTP_409_CONFLICT, f"at most {api_keys.MAX_KEYS_PER_USER} active keys per account; revoke one first") from None
    return ok_envelope({**record, "key": secret}, request_id=req_id)


@router.delete("/auth/api-keys/{key_id}", response_model=APIEnvelope)
async def revoke_api_key(request: Request, req_id: RequestID, key_id: UUID) -> APIEnvelope[object]:
    _require_session(request)
    if not await api_keys.revoke_key(get_user(request).id, key_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "API key not found")
    return ok_envelope({"revoked": True}, request_id=req_id)
