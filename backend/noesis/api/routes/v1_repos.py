"""Work on a git repository: attach one to a conversation, see and download what the agents changed."""

from __future__ import annotations

import asyncio
import tempfile
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from fastapi import APIRouter, File, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from noesis.api.auth import get_user, request_actor
from noesis.api.deps import RequestID, ok_envelope
from noesis.config import get_settings
from noesis.services import audit, repos
from noesis.types import APIEnvelope

if TYPE_CHECKING:
    from pathlib import Path

router = APIRouter(tags=["repositories"])


class AttachReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str = Field(min_length=3, max_length=500)
    ref: str | None = Field(default=None, max_length=100, description="Branch or tag; the default branch when omitted.")
    replace: bool = Field(default=False, description="Delete what is in the conversation's workspace first.")


async def _workspace(request: Request, conversation_id: UUID) -> Path:
    """The workspace of a conversation the caller owns (404 otherwise)."""
    from noesis.api.routes.v1_m5 import owned_conversation

    await owned_conversation(request, conversation_id)
    services = getattr(request.app.state, "services", None)
    if services is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "the agent runtime is not running")
    workspace: Path = services[1].workspace_for(str(conversation_id))
    return workspace


def _refuse_while_running(request: Request, conversation_id: UUID) -> None:
    mgr = getattr(request.app.state, "runs", None)
    if mgr is not None and any(r.conversation_id == conversation_id for r in mgr.active()):
        raise HTTPException(status.HTTP_409_CONFLICT, "a run is in progress for this conversation; wait for it or stop it first")


@router.get("/conversations/{conversation_id}/repository", response_model=APIEnvelope)
async def get_repository(request: Request, req_id: RequestID, conversation_id: UUID) -> APIEnvelope[object]:
    """Whether a repository is attached, its branch and commit, and which files have changed."""
    workspace = await _workspace(request, conversation_id)
    info = await asyncio.to_thread(repos.describe, workspace)
    settings = get_settings()
    return ok_envelope(info, request_id=req_id, meta={"allowed_hosts": repos.allowed_hosts(settings), "local_roots": repos.local_roots(settings)})


@router.post("/conversations/{conversation_id}/repository", response_model=APIEnvelope, status_code=status.HTTP_201_CREATED)
async def attach_repository(request: Request, req_id: RequestID, conversation_id: UUID, body: AttachReq) -> APIEnvelope[object]:
    """Clone a public repository into the conversation's workspace; later runs in this conversation work on it."""
    workspace = await _workspace(request, conversation_id)
    _refuse_while_running(request, conversation_id)
    try:
        repos.validate_source(body.url)
    except repos.RepoError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from None
    await _make_room(workspace, body.replace)
    try:
        await asyncio.to_thread(repos.clone, body.url, workspace, ref=body.ref)
    except repos.RepoError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from None
    info = await asyncio.to_thread(repos.describe, workspace)
    user = get_user(request)
    await audit.record_event(
        kind="repo.attached",
        action="clone",
        user_id=str(user.id),
        actor=request_actor(request),
        target=str(info.get("url") or body.url)[:255],
        detail=f"at {str(info.get('head'))[:12]}",
    )
    return ok_envelope(info, request_id=req_id)


async def _make_room(workspace: Path, replace: bool) -> None:
    if workspace.exists() and any(workspace.iterdir()):
        if not replace:
            raise HTTPException(status.HTTP_409_CONFLICT, "this conversation's workspace already has files; pass replace=true to delete them first")
        await asyncio.to_thread(repos.remove_tree, workspace)
    elif workspace.exists():
        workspace.rmdir()


@router.post("/conversations/{conversation_id}/repository/upload", response_model=APIEnvelope, status_code=status.HTTP_201_CREATED)
async def upload_repository(
    request: Request,
    req_id: RequestID,
    conversation_id: UUID,
    file: UploadFile = File(..., description="A zip of the project."),
    replace: bool = Query(default=False),
) -> APIEnvelope[object]:
    """Work on a project without the internet: upload it as a zip.  It becomes a repository with one commit."""
    workspace = await _workspace(request, conversation_id)
    _refuse_while_running(request, conversation_id)
    limit = get_settings().repo_max_mb * 1024 * 1024
    label = (file.filename or "project.zip").replace("\\", "/").rsplit("/", 1)[-1]
    with tempfile.TemporaryDirectory(prefix="noesis-upload-") as tmp:
        from pathlib import Path as _Path

        archive = _Path(tmp) / "upload.zip"
        size = 0
        with archive.open("wb") as out:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > limit:
                    raise HTTPException(
                        status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, f"the upload is larger than {get_settings().repo_max_mb} MB (REPO_MAX_MB)"
                    )
                out.write(chunk)
        if not replace and workspace.exists() and any(workspace.iterdir()):
            raise HTTPException(status.HTTP_409_CONFLICT, "this conversation's workspace already has files; pass replace=true to delete them first")
        # Unpack next to the workspace and swap only when the project is ready,
        # so a bad archive never costs the work that was there.
        incoming = workspace.parent / f".incoming-{uuid4().hex}"
        try:
            await asyncio.to_thread(repos.import_archive, archive, incoming, label=label)
            _refuse_while_running(request, conversation_id)  # a run may have started during a slow upload
            await _make_room(workspace, replace)
            workspace.parent.mkdir(parents=True, exist_ok=True)
            incoming.rename(workspace)
        except repos.RepoError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from None
        finally:
            if incoming.exists():
                await asyncio.to_thread(repos.remove_tree, incoming, quiet=True)
    info = await asyncio.to_thread(repos.describe, workspace)
    user = get_user(request)
    await audit.record_event(
        kind="repo.attached",
        action="upload",
        user_id=str(user.id),
        actor=request_actor(request),
        target=label[:255],
        detail=f"at {str(info.get('head'))[:12]}",
    )
    return ok_envelope(info, request_id=req_id)


@router.get("/conversations/{conversation_id}/repository/diff")
async def repository_diff(request: Request, conversation_id: UUID) -> Response:
    """Everything changed since the clone, as a patch that ``git apply`` accepts."""
    workspace = await _workspace(request, conversation_id)
    if not (workspace / ".git").exists():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no repository is attached to this conversation")
    try:
        text = await asyncio.to_thread(repos.patch, workspace)
    except repos.RepoError as exc:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, str(exc)) from None
    headers = {"Content-Disposition": 'attachment; filename="noesis-changes.patch"', "Cache-Control": "no-store"}
    return Response(content=text, media_type="text/x-diff; charset=utf-8", headers=headers)


@router.delete("/conversations/{conversation_id}/repository", response_model=APIEnvelope)
async def detach_repository(request: Request, req_id: RequestID, conversation_id: UUID) -> APIEnvelope[object]:
    """Remove the clone (and any uncommitted changes in it) from the conversation's workspace."""
    workspace = await _workspace(request, conversation_id)
    _refuse_while_running(request, conversation_id)
    if not (workspace / ".git").exists():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no repository is attached to this conversation")
    await asyncio.to_thread(repos.remove_tree, workspace)
    user = get_user(request)
    await audit.record_event(kind="repo.detached", action="remove", user_id=str(user.id), actor=request_actor(request), target=str(conversation_id))
    return ok_envelope({"attached": False}, request_id=req_id)
