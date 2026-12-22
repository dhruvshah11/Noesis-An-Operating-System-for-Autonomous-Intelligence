"""Background runs, live progress, workspace files, chat and model status.

* POST /v1/runs                         start a run for a goal (202 + run summary)
* GET  /v1/runs                         recent runs (in-memory, newest first)
* GET  /v1/runs/{id}                    run detail (plan, outcome, events)
* GET  /v1/runs/{id}/events             Server-Sent Events stream of run progress
* POST /v1/runs/{id}/cancel             cancel a queued/running run
* GET  /v1/runs/{id}/files              files in the run's workspace
* GET  /v1/runs/{id}/files/content      one file's content (?path=)
* POST /v1/conversations/{id}/chat      append a user message and start a run on it
* GET  /v1/llm/status                   is a model wired in, which, and why not
* POST /v1/llm/probe                    re-check the model (e.g. after `ollama pull`)
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID  # noqa: TC003 - FastAPI resolves path param types at runtime

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from noesis.api.auth import request_actor
from noesis.api.deps import RequestID, ok_envelope
from noesis.core import ports
from noesis.types import APIEnvelope, ConversationStatus, Message, MessageRole, PageParams, TaskStatus

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from noesis.core.di import Container
    from noesis.services.runs import RunManager, RunRecord

router = APIRouter(tags=["runs"])


def _manager(request: Request) -> RunManager:
    mgr: RunManager | None = getattr(request.app.state, "runs", None)
    if mgr is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "run manager not initialised")
    return mgr


async def _container(request: Request) -> Container:
    from noesis.api.routes.v1_m5 import _get_container

    return await _get_container(request)


def _subject(request: Request) -> str:
    from noesis.api.auth import get_user

    return str(get_user(request).id)


def _owned_record(request: Request, run_id: UUID) -> RunRecord | None:
    from noesis.api.auth import get_user

    record = _manager(request).get(run_id)
    if record is not None and not get_user(request).can_access(record.user_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Run {run_id} not found")
    return record


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------


class RunStartReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    goal: str = Field(min_length=5, max_length=8000)
    conversation_id: UUID | None = None
    seed: int | None = None


@router.post("/runs", response_model=APIEnvelope, status_code=status.HTTP_202_ACCEPTED)
async def start_run(request: Request, req_id: RequestID, body: RunStartReq) -> APIEnvelope[object]:
    mgr = _manager(request)
    if body.conversation_id is not None:
        from noesis.api.routes.v1_m5 import owned_conversation

        await owned_conversation(request, body.conversation_id)
    record = await mgr.start(body.goal, conversation_id=body.conversation_id, user_id=_subject(request), seed=body.seed, actor=request_actor(request))
    return ok_envelope(record.summary(), request_id=req_id, meta={"llm": mgr.llm_enabled})


@router.get("/runs", response_model=APIEnvelope)
async def list_runs(
    request: Request,
    req_id: RequestID,
    limit: int = Query(default=50, ge=1, le=200),
    conversation_id: UUID | None = Query(default=None),
) -> APIEnvelope[object]:
    from noesis.api.auth import get_user

    mgr = _manager(request)
    user = get_user(request)
    rows = mgr.list(limit=limit, conversation_id=conversation_id, user_id=None if user.is_admin else str(user.id))
    return ok_envelope([r.summary() for r in rows], request_id=req_id, meta={"active": len(mgr.active())})


async def _archived_run(request: Request, run_id: UUID) -> dict[str, Any] | None:
    """Rebuild a run view from persisted task executions (after a restart)."""
    container = await _container(request)
    repo: ports.TaskExecutionRepositoryPort = await container.get(ports.TaskExecutionRepositoryPort)
    page = await repo.list_for_run(run_id, PageParams(limit=200))
    if not page.items:
        return None
    items = sorted(page.items, key=lambda t: int((t.metadata or {}).get("step_index", 0)))
    steps = [
        {
            "step_id": t.plan_step_id,
            "index": int((t.metadata or {}).get("step_index", i)),
            "agent_type": t.agent_type,
            "description": t.description,
            "status": TaskStatus(t.status).name,
            "status_code": t.status,
            "duration_ms": t.duration_ms,
            "tokens_in": t.input_tokens,
            "tokens_out": t.output_tokens,
            "result_preview": t.result_preview,
            "report_type": (t.metadata or {}).get("report_type"),
            "report": (t.metadata or {}).get("report"),
            "error": t.error,
            "mode": (t.metadata or {}).get("mode", "heuristic"),
        }
        for i, t in enumerate(items)
    ]
    first = items[0]
    from noesis.api.auth import get_user

    if not get_user(request).can_access((first.metadata or {}).get("user_id")):
        return None
    return {
        "run_id": str(run_id),
        "goal": (first.metadata or {}).get("goal") or first.description,
        "conversation_id": first.conversation_id,
        "status": "archived",
        "created_at": first.created_at.isoformat(),
        "updated_at": items[-1].created_at.isoformat(),
        "steps_total": len(steps),
        "steps_done": len(steps),
        "plan": None,
        "outcome": {"steps": steps, "final_answer": "", "verdict": {}},
        "events": [],
    }


@router.get("/runs/{run_id}", response_model=APIEnvelope)
async def get_run(request: Request, req_id: RequestID, run_id: UUID) -> APIEnvelope[object]:
    record = _owned_record(request, run_id)
    if record is not None:
        return ok_envelope(record.detail(), request_id=req_id)
    archived = await _archived_run(request, run_id)
    if archived is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Run {run_id} not found")
    return ok_envelope(archived, request_id=req_id)


@router.get("/runs/{run_id}/events")
async def run_events(request: Request, run_id: UUID) -> StreamingResponse:
    mgr = _manager(request)
    if _owned_record(request, run_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Run {run_id} not found")

    async def stream() -> AsyncIterator[str]:
        agen = mgr.subscribe(run_id)
        pending: asyncio.Task[dict[str, Any]] | None = None
        try:
            while True:
                if await request.is_disconnected():
                    return
                if pending is None:
                    pending = asyncio.ensure_future(agen.__anext__())
                done, _ = await asyncio.wait({pending}, timeout=15)
                if not done:
                    yield ": keep-alive\n\n"
                    continue
                try:
                    event = pending.result()
                except StopAsyncIteration:
                    yield "event: end\ndata: {}\n\n"
                    return
                finally:
                    pending = None
                yield f"event: {event.get('type', 'message')}\ndata: {json.dumps(event, default=str)}\n\n"
        finally:
            if pending is not None:
                pending.cancel()
            await agen.aclose()

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.post("/runs/{run_id}/cancel", response_model=APIEnvelope)
async def cancel_run(request: Request, req_id: RequestID, run_id: UUID) -> APIEnvelope[object]:
    if _owned_record(request, run_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Run {run_id} not found")
    ok = await _manager(request).cancel(run_id)
    if not ok:
        raise HTTPException(status.HTTP_409_CONFLICT, "Run is not active")
    return ok_envelope({"cancelled": True}, request_id=req_id)


def _workspace_of(request: Request, run_id: UUID) -> Path:
    mgr = _manager(request)
    record = _owned_record(request, run_id)
    if record is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Run {run_id} not found")
    if record is not None and record.outcome and record.outcome.get("workspace"):
        return Path(record.outcome["workspace"])
    key = str(record.conversation_id) if record is not None and record.conversation_id else run_id.hex
    return mgr._agents.workspace_for(key)


@router.get("/runs/{run_id}/files", response_model=APIEnvelope)
async def run_files(request: Request, req_id: RequestID, run_id: UUID) -> APIEnvelope[object]:
    root = _workspace_of(request, run_id)
    if not root.is_dir():
        return ok_envelope([], request_id=req_id)
    skip = {"__pycache__", ".pytest_cache"}
    files = []
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if p.is_file() and not (skip & set(rel.parts)):
            files.append({"path": rel.as_posix(), "size": p.stat().st_size})
    return ok_envelope(files[:500], request_id=req_id)


@router.get("/runs/{run_id}/files/content", response_model=APIEnvelope)
async def run_file_content(request: Request, req_id: RequestID, run_id: UUID, path: str = Query(min_length=1)) -> APIEnvelope[object]:
    root = _workspace_of(request, run_id).resolve()
    target = (root / path).resolve()
    if root != target and root not in target.parents:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "path escapes the workspace")
    if not target.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "file not found")
    if target.stat().st_size > 512_000:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "file too large to preview")
    try:
        text = target.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "binary file") from None
    return ok_envelope({"path": path, "content": text}, request_id=req_id)


# ---------------------------------------------------------------------------
# Chat: user message → run on the conversation
# ---------------------------------------------------------------------------


class ChatReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1, max_length=8000)


@router.post("/conversations/{conversation_id}/chat", response_model=APIEnvelope, status_code=status.HTTP_202_ACCEPTED)
async def chat(request: Request, req_id: RequestID, conversation_id: UUID, body: ChatReq) -> APIEnvelope[object]:
    from noesis.api.routes.v1_m5 import owned_conversation

    container = await _container(request)
    conv_repo: ports.ConversationRepositoryPort = await container.get(ports.ConversationRepositoryPort)
    msg_repo: ports.MessageRepositoryPort = await container.get(ports.MessageRepositoryPort)
    conv = await owned_conversation(request, conversation_id)
    mgr = _manager(request)
    busy = [r for r in mgr.active() if r.conversation_id == conversation_id]
    if busy:
        raise HTTPException(status.HTTP_409_CONFLICT, {"msg": "a run is already in progress for this conversation", "run_id": str(busy[0].run_id)})
    goal = body.content.strip()
    if len(goal) < 5:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "message must be at least 5 characters")
    msg = await msg_repo.create(
        Message(conversation_id=conversation_id, role=MessageRole.USER.value, content=goal, tool_calls=[], created_at=datetime.now(UTC))
    )
    conv.metadata["preview"] = goal[:160]
    conv.metadata["status"] = ConversationStatus.ACTIVE.value
    conv.metadata["message_count"] = int(conv.metadata.get("message_count", 0)) + 1
    conv.updated_at = msg.created_at
    await conv_repo.update(conv)
    record = await mgr.start(goal, conversation_id=conversation_id, user_id=_subject(request), actor=request_actor(request))
    return ok_envelope({"message": msg.model_dump(mode="json"), "run": record.summary()}, request_id=req_id, meta={"llm": mgr.llm_enabled})


# ---------------------------------------------------------------------------
# Model status
# ---------------------------------------------------------------------------


@router.get("/llm/status", response_model=APIEnvelope)
async def llm_status(request: Request, req_id: RequestID) -> APIEnvelope[object]:
    st = getattr(request.app.state, "llm_status", None) or {"enabled": False, "reason": "not configured"}
    return ok_envelope(st, request_id=req_id)


@router.post("/llm/probe", response_model=APIEnvelope)
async def llm_probe(request: Request, req_id: RequestID) -> APIEnvelope[object]:
    from noesis.api.auth import get_user
    from noesis.config import get_settings

    if not get_user(request).is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "admin role required")
    from noesis.services.llm_setup import configure_llm

    kernel = getattr(request.app.state, "kernel", None)
    if kernel is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "kernel not running")
    st = await configure_llm(kernel, get_settings())
    request.app.state.llm_status = st
    return ok_envelope(st, request_id=req_id)
