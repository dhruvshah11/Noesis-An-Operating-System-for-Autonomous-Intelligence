"""OpenAI-compatible API: ``/v1/models`` and ``/v1/chat/completions``.

Point any OpenAI SDK or OpenAI-compatible tool at ``http://<host>:8000/v1``
with a Noesis API key and pick one of two models:

* ``noesis-chat``: one model call, grounded in the caller's uploaded
  documents and long-term memories, with ``[n]`` citations.  Streams tokens.
* ``noesis-agent``: a full Noesis run (plan, specialist agents, tests for
  generated code, executor verdict).  Slower; progress is streamed as
  ``reasoning_content`` and the final answer as ``content``.

Responses use OpenAI's wire format, not the Noesis envelope, so existing
clients work unchanged.  Unknown request fields are accepted and ignored.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from noesis.api.auth import get_user, missing_scope_message, request_actor, request_scopes
from noesis.logging import get_logger
from noesis.services import audit
from noesis.services.assistant import (
    ModelUnavailable,
    cited_sources,
    kernel_session,
    prepare_grounded_chat,
    sources_footer,
    split_history,
)
from noesis.services.runs import TERMINAL

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from noesis.services.runs import RunManager, RunRecord

log = get_logger(__name__)
router = APIRouter(tags=["openai-compatible"])

CHAT_MODEL = "noesis-chat"
AGENT_MODEL = "noesis-agent"
MODELS = {
    CHAT_MODEL: "Fast answers grounded in your documents and memories, with citations.",
    AGENT_MODEL: "Full multi-agent run: plans, writes and tests code, reviews the result.",
}
_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
_KEEPALIVE_S = 15.0


class ChatCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    model: str
    messages: list[dict[str, Any]] = Field(min_length=1)
    stream: bool = False
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=None, ge=1)
    max_completion_tokens: int | None = Field(default=None, ge=1)
    stream_options: dict[str, Any] | None = None


def _error(code: int, message: str, *, kind: str = "invalid_request_error", err_code: str | None = None, param: str | None = None) -> JSONResponse:
    return JSONResponse(status_code=code, content={"error": {"message": message, "type": kind, "param": param, "code": err_code}})


def _model_card(model_id: str) -> dict[str, Any]:
    return {"id": model_id, "object": "model", "created": 1_765_000_000, "owned_by": "noesis", "description": MODELS[model_id]}


@router.get("/models")
async def list_models() -> dict[str, Any]:
    return {"object": "list", "data": [_model_card(m) for m in MODELS]}


@router.get("/models/{model_id}")
async def get_model(model_id: str) -> Any:
    if model_id not in MODELS:
        return _error(status.HTTP_404_NOT_FOUND, f"The model '{model_id}' does not exist", err_code="model_not_found", param="model")
    return _model_card(model_id)


def _usage(prompt_tokens: int, completion_tokens: int) -> dict[str, int]:
    return {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens, "total_tokens": prompt_tokens + completion_tokens}


def _completion(cid: str, model: str, content: str, usage: dict[str, int], extra: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": cid,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop", "logprobs": None}],
        "usage": usage,
        "noesis": extra,
    }


class _Chunker:
    """Builds ``chat.completion.chunk`` SSE frames for one response."""

    def __init__(self, cid: str, model: str) -> None:
        self._base = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()), "model": model}

    def _frame(self, body: dict[str, Any]) -> str:
        return f"data: {json.dumps({**self._base, **body}, ensure_ascii=False)}\n\n"

    def delta(self, delta: dict[str, Any], finish_reason: str | None = None) -> str:
        return self._frame({"choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason, "logprobs": None}]})

    def role(self) -> str:
        return self.delta({"role": "assistant", "content": ""})

    def usage(self, usage: dict[str, int]) -> str:
        return self._frame({"choices": [], "usage": usage})

    def error(self, message: str) -> str:
        return f"data: {json.dumps({'error': {'message': message, 'type': 'server_error', 'param': None, 'code': None}})}\n\n"

    @staticmethod
    def done() -> str:
        return "data: [DONE]\n\n"


def _approx_tokens(text: str) -> int:
    return max(1, len(text) // 4) if text else 0


@router.post("/chat/completions")
async def chat_completions(request: Request, body: ChatCompletionRequest) -> Any:
    if body.model not in MODELS:
        known = ", ".join(MODELS)
        return _error(
            status.HTTP_404_NOT_FOUND, f"The model '{body.model}' does not exist. Available: {known}", err_code="model_not_found", param="model"
        )
    _system, turns, query = split_history(body.messages)
    if not query:
        return _error(status.HTTP_400_BAD_REQUEST, "messages must contain a user message with text", param="messages")
    user_id = str(get_user(request).id)
    needed = "runs" if body.model == AGENT_MODEL else "chat"
    if needed not in request_scopes(request):
        await audit.record_event(
            kind="scope.denied",
            user_id=user_id,
            actor=request_actor(request),
            action="chat.completions",
            target=body.model,
            outcome="denied",
            detail=f"needs {needed}",
        )
        return _error(status.HTTP_403_FORBIDDEN, missing_scope_message((needed,)), kind="permission_error", err_code="insufficient_scope")
    cid = f"chatcmpl-{uuid4().hex}"
    include_usage = bool((body.stream_options or {}).get("include_usage"))
    if body.model == AGENT_MODEL:
        return await _agent_completion(request, body, cid, user_id, turns, query, include_usage)
    return await _grounded_completion(request, body, cid, user_id, include_usage)


# ---------------------------------------------------------------------------
# noesis-chat
# ---------------------------------------------------------------------------


async def _grounded_completion(request: Request, body: ChatCompletionRequest, cid: str, user_id: str, include_usage: bool) -> Any:
    kernel = getattr(request.app.state, "kernel", None)
    if kernel is None or not kernel.has_chat_port:
        reason = (getattr(request.app.state, "llm_status", None) or {}).get("reason") or "no chat model is available"
        return _error(
            status.HTTP_503_SERVICE_UNAVAILABLE, f"{CHAT_MODEL} needs a chat model: {reason}", kind="server_error", err_code="model_unavailable"
        )
    max_tokens = body.max_completion_tokens or body.max_tokens
    scopes, actor = request_scopes(request), request_actor(request)

    if not body.stream:
        async with kernel_session(kernel, user_id=user_id, scopes=scopes, actor=actor) as session:
            prompt = await prepare_grounded_chat(session, body.messages)
            try:
                result = await session.chat(prompt.messages, system_prompt=prompt.system_prompt, max_tokens=max_tokens, temperature=body.temperature)
            except ModelUnavailable as exc:
                return _error(status.HTTP_502_BAD_GATEWAY, f"the model call failed: {exc}", kind="server_error", err_code="model_error")
        cited = cited_sources(result.content, prompt.sources)
        content = result.content + sources_footer(cited)
        usage = _usage(result.prompt_tokens, result.completion_tokens or _approx_tokens(content))
        extra = {"backing_model": result.model, "sources": cited, "memories_used": len(prompt.memories)}
        return _completion(cid, CHAT_MODEL, content, usage, extra)

    async def stream() -> AsyncIterator[str]:
        chunks = _Chunker(cid, CHAT_MODEL)
        yield chunks.role()
        answer = ""
        prompt_text = ""
        try:
            async with kernel_session(kernel, user_id=user_id, scopes=scopes, actor=actor) as session:
                prompt = await prepare_grounded_chat(session, body.messages)
                prompt_text = prompt.system_prompt + "".join(m["content"] for m in prompt.messages)
                async for delta in session.chat_stream(
                    prompt.messages, system_prompt=prompt.system_prompt, max_tokens=max_tokens, temperature=body.temperature
                ):
                    answer += delta
                    yield chunks.delta({"content": delta})
            footer = sources_footer(cited_sources(answer, prompt.sources))
            if footer:
                answer += footer
                yield chunks.delta({"content": footer})
            yield chunks.delta({}, finish_reason="stop")
            if include_usage:
                yield chunks.usage(_usage(_approx_tokens(prompt_text), _approx_tokens(answer)))
        except (ModelUnavailable, PermissionError) as exc:
            log.warning("openai_compat.stream_failed", error=str(exc)[:300])
            yield chunks.error(f"the model call failed: {exc}")
        yield chunks.done()

    return StreamingResponse(stream(), media_type="text/event-stream", headers=_SSE_HEADERS)


# ---------------------------------------------------------------------------
# noesis-agent
# ---------------------------------------------------------------------------


def _progress_line(event: dict[str, Any], total: int) -> str | None:
    kind = event.get("type")
    if kind == "planning":
        return "Planning…\n"
    if kind == "run_started":
        steps = (event.get("plan") or {}).get("steps") or []
        lines = [f"  {s.get('index', i) + 1}. [{s.get('assigned_agent')}] {s.get('description')}" for i, s in enumerate(steps)]
        return "Plan:\n" + "\n".join(lines) + "\n"
    if kind == "step_started":
        return f"▸ Step {int(event.get('index') or 0) + 1}/{total or '?'} ({event.get('agent_type')}): {event.get('description')}\n"
    if kind == "step_finished":
        step = event.get("step") or {}
        return f"  {str(step.get('status') or '').lower()} in {float(step.get('duration_ms') or 0) / 1000:.1f} s\n"
    return None


def _agent_answer(record: RunRecord) -> tuple[str, dict[str, Any]]:
    outcome = record.outcome or {}
    answer = str(outcome.get("final_answer") or "").strip()
    if record.status == "cancelled":
        answer = answer or "The run was cancelled."
    elif not answer:
        answer = f"The run failed: {record.error or 'no answer was produced'}"
    verdict = outcome.get("verdict") or {}
    extra = {
        "run_id": str(record.run_id),
        "status": record.status,
        "decision": verdict.get("decision"),
        "files": outcome.get("files") or [],
        "backing_model": outcome.get("llm_model"),
    }
    return answer, extra


async def _agent_completion(
    request: Request, body: ChatCompletionRequest, cid: str, user_id: str, turns: list[dict[str, str]], query: str, include_usage: bool
) -> Any:
    mgr: RunManager | None = getattr(request.app.state, "runs", None)
    if mgr is None:
        return _error(status.HTTP_503_SERVICE_UNAVAILABLE, "the run manager is not running", kind="server_error")
    if len(query) < 5:
        return _error(status.HTTP_400_BAD_REQUEST, f"{AGENT_MODEL} needs a goal of at least 5 characters", param="messages")
    earlier = turns[:-1] if turns and turns[-1]["role"] == "user" else turns
    context = "\n".join(f"{t['role']}: {t['content'][:600]}" for t in earlier[-6:]) or None
    record = await mgr.start(query[:8000], user_id=user_id, context=context, actor=request_actor(request))

    def usage_of(rec: RunRecord) -> dict[str, int]:
        outcome = rec.outcome or {}
        return _usage(int(outcome.get("tokens_in") or 0), int(outcome.get("tokens_out") or 0))

    if not body.stream:
        try:
            await mgr.wait(record.run_id)
        except asyncio.CancelledError:
            await mgr.cancel(record.run_id)
            raise
        answer, extra = _agent_answer(record)
        return _completion(cid, AGENT_MODEL, answer, usage_of(record), extra)

    async def stream() -> AsyncIterator[str]:
        chunks = _Chunker(cid, AGENT_MODEL)
        yield chunks.role()
        agen = mgr.subscribe(record.run_id)
        pending: asyncio.Task[dict[str, Any]] | None = None
        total = 0
        try:
            while True:
                if await request.is_disconnected():
                    return
                if pending is None:
                    pending = asyncio.ensure_future(agen.__anext__())
                done, _ = await asyncio.wait({pending}, timeout=_KEEPALIVE_S)
                if not done:
                    yield ": keep-alive\n\n"
                    continue
                try:
                    event = pending.result()
                except StopAsyncIteration:
                    break
                finally:
                    pending = None
                if event.get("type") == "run_started":
                    total = len((event.get("plan") or {}).get("steps") or [])
                line = _progress_line(event, total)
                if line:
                    yield chunks.delta({"reasoning_content": line})
            answer, _extra = _agent_answer(record)
            yield chunks.delta({"content": answer})
            yield chunks.delta({}, finish_reason="stop")
            if include_usage:
                yield chunks.usage(usage_of(record))
            yield chunks.done()
        finally:
            if pending is not None:
                pending.cancel()
            await agen.aclose()
            # A client that stops listening does not want the run to keep the model busy.
            if record.status not in TERMINAL:
                await mgr.cancel(record.run_id)

    return StreamingResponse(stream(), media_type="text/event-stream", headers=_SSE_HEADERS)
