"""Model Context Protocol server (``POST /mcp``, Streamable HTTP, stateless).

Lets MCP clients (coding assistants, desktop chat apps, agent frameworks) use
a Noesis instance as a private knowledge base and agent runner.  Authenticate
with a Noesis API key: ``Authorization: Bearer nsk_...``.

The protocol surface is small on purpose: ``initialize``, ``ping``,
``tools/list`` and ``tools/call`` over JSON-RPC 2.0, answered as plain JSON.
No server-initiated messages are sent, so ``GET /mcp`` answers 405 as the
specification allows, and there is no session state to keep.

Every tool call runs as a kernel agent with the caller's identity, so it
passes the same capability check and leaves the same trace spans as a run.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.responses import JSONResponse

from noesis.api.auth import current_user, get_user, missing_scope_message, request_actor, request_scopes
from noesis.config import get_settings
from noesis.logging import get_logger
from noesis.services import audit
from noesis.services.assistant import ModelUnavailable, cited_sources, kernel_session, prepare_grounded_chat, sources_footer
from noesis.services.runs import TERMINAL

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from contextlib import AbstractAsyncContextManager

    from noesis.services.assistant import KernelSession
    from noesis.services.runs import RunManager, RunRecord

log = get_logger(__name__)
router = APIRouter(tags=["mcp"], dependencies=[Depends(current_user)])

SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
INSTRUCTIONS = (
    "Noesis is the user's self-hosted knowledge base and agent runtime. Use search_documents or ask for questions about "
    "the user's uploaded documents, recall_memory/remember for durable facts about the user and their projects, and "
    "run_agent for multi-step work such as writing and testing code."
)

PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = -32700, -32600, -32601, -32602, -32603


class ToolError(Exception):
    """A tool failed in a way the calling model should see and can react to."""


def _schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


_QUERY = {"type": "string", "minLength": 1, "maxLength": 2000}
_K = {"type": "integer", "minimum": 1, "maximum": 20, "default": 5, "description": "How many results to return."}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "search_documents",
        "title": "Search documents",
        "description": "Search the user's uploaded documents (hybrid keyword + semantic). Returns the best passages with their document titles.",
        "inputSchema": _schema({"query": {**_QUERY, "description": "What to look for."}, "k": _K}, ["query"]),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "list_documents",
        "title": "List documents",
        "description": "List the documents in the user's knowledge base.",
        "inputSchema": _schema({}, []),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "ask",
        "title": "Ask Noesis",
        "description": "Answer a question with the local model, grounded in the user's documents and memories, with [n] citations and a source list.",
        "inputSchema": _schema({"question": {**_QUERY, "description": "The question to answer."}}, ["question"]),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "recall_memory",
        "title": "Recall memories",
        "description": "Retrieve long-term memories about the user and their projects that are relevant to a query.",
        "inputSchema": _schema({"query": {**_QUERY, "description": "What to recall."}, "k": _K}, ["query"]),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "remember",
        "title": "Remember",
        "description": "Store a durable fact or preference in the user's long-term memory.",
        "inputSchema": _schema(
            {
                "content": {
                    "type": "string",
                    "minLength": 3,
                    "maxLength": 4000,
                    "description": "The fact to remember, as one self-contained statement.",
                },
                "importance": {"type": "number", "minimum": 0, "maximum": 1, "default": 0.5},
            },
            ["content"],
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    },
    {
        "name": "run_agent",
        "title": "Run the agents",
        "description": (
            "Start a full Noesis run for a multi-step goal (plan, specialist agents, tests for generated code, review). "
            "Waits up to wait_seconds for the result; if the run is still going, returns its run_id to pass to get_run."
        ),
        "inputSchema": _schema(
            {
                "goal": {"type": "string", "minLength": 5, "maxLength": 8000, "description": "What to accomplish."},
                "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 300, "default": 45},
            },
            ["goal"],
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
    },
    {
        "name": "get_run",
        "title": "Get a run",
        "description": "Status of a run started with run_agent, and its answer once finished. Optionally waits for it to finish.",
        "inputSchema": _schema(
            {
                "run_id": {"type": "string", "description": "The run_id returned by run_agent."},
                "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 300, "default": 0},
            },
            ["run_id"],
        ),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
]
_TOOL_NAMES = {t["name"] for t in TOOLS}

# The API-key scope each tool needs.  A caller is offered, and may call, only
# the tools its scopes cover; the kernel enforces the same limits underneath.
TOOL_SCOPES: dict[str, str] = {
    "search_documents": "documents:read",
    "list_documents": "documents:read",
    "ask": "chat",
    "recall_memory": "memory:read",
    "remember": "memory:write",
    "run_agent": "runs",
    "get_run": "runs",
}


# ---------------------------------------------------------------------------
# Tool implementations: (request, arguments) -> (text for the model, structured data)
# ---------------------------------------------------------------------------


def _kernel(request: Request) -> Any:
    kernel = getattr(request.app.state, "kernel", None)
    if kernel is None:
        raise ToolError("the Noesis kernel is not running")
    return kernel


def _session(request: Request) -> AbstractAsyncContextManager[KernelSession]:
    """A kernel agent limited to what the caller's scopes allow."""
    return kernel_session(
        _kernel(request), user_id=str(get_user(request).id), kind="mcp", scopes=request_scopes(request), actor=request_actor(request)
    )


def _str_arg(args: dict[str, Any], name: str, *, min_len: int = 1) -> str:
    value = args.get(name)
    if not isinstance(value, str) or len(value.strip()) < min_len:
        raise ToolError(f"'{name}' must be a string of at least {min_len} characters")
    return value.strip()


def _int_arg(args: dict[str, Any], name: str, default: int, lo: int, hi: int) -> int:
    value = args.get(name, default)
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ToolError(f"'{name}' must be a number")
    return max(lo, min(hi, int(value)))


async def _search_documents(request: Request, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    query, k = _str_arg(args, "query"), _int_arg(args, "k", 5, 1, 20)
    async with _session(request) as session:
        hits = await session.search_documents(query, k=k)
    results = [
        {
            "document_id": h.get("document_id"),
            "document_title": h.get("document_title"),
            "chunk_index": h.get("chunk_index"),
            "text": h.get("text"),
            "score": h.get("score"),
        }
        for h in hits
    ]
    if not results:
        return "No matching passages. The knowledge base may be empty: upload documents in the Noesis dashboard.", {"results": []}
    text = "\n\n".join(f"[{i}] {r['document_title']} (passage {r['chunk_index']})\n{r['text']}" for i, r in enumerate(results, start=1))
    return text, {"results": results}


async def _list_documents(request: Request, _args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    from sqlalchemy import select

    from noesis.database.models import Document as ORMDocument
    from noesis.database.sql import session_scope

    user = get_user(request)
    async with session_scope() as s:
        rows = (
            await s.execute(select(ORMDocument).where(ORMDocument.user_id == user.id).order_by(ORMDocument.created_at.desc()).limit(200))
        ).scalars()
        docs = [{"id": str(d.id), "title": d.title, "mime_type": d.mime_type, "chunks": d.chunk_count, "status": d.ingestion_status} for d in rows]
    if not docs:
        return "The knowledge base is empty.", {"documents": []}
    return "\n".join(f"- {d['title']} ({d['chunks']} passage{'' if d['chunks'] == 1 else 's'}, {d['status']})" for d in docs), {"documents": docs}


async def _ask(request: Request, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    question = _str_arg(args, "question")
    async with _session(request) as session:
        if not session.has_model:
            raise ToolError("no chat model is available on this Noesis instance; use search_documents instead")
        prompt = await prepare_grounded_chat(session, [{"role": "user", "content": question}])
        try:
            result = await session.chat(prompt.messages, system_prompt=prompt.system_prompt)
        except ModelUnavailable as exc:
            raise ToolError(f"the model call failed: {exc}") from exc
    cited = cited_sources(result.content, prompt.sources)
    return result.content + sources_footer(cited), {"answer": result.content, "sources": cited, "model": result.model}


async def _recall_memory(request: Request, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    query, k = _str_arg(args, "query"), _int_arg(args, "k", 5, 1, 20)
    async with _session(request) as session:
        hits = await session.search_memory(query, k=k)
    memories = [
        {"id": h.get("id"), "content": h.get("summary") or h.get("content"), "memory_type": h.get("memory_type"), "importance": h.get("importance")}
        for h in hits
    ]
    if not memories:
        return "Nothing relevant is remembered.", {"memories": []}
    return "\n".join(f"- {m['content']}" for m in memories), {"memories": memories}


async def _remember(request: Request, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    content = _str_arg(args, "content", min_len=3)
    importance = args.get("importance", 0.5)
    if isinstance(importance, bool) or not isinstance(importance, int | float) or not 0 <= float(importance) <= 1:
        raise ToolError("'importance' must be a number between 0 and 1")
    async with _session(request) as session:
        memory = await session.store_memory(content[:4000], importance=float(importance))
    return "Remembered.", {"id": memory.get("id")}


def _run_view(record: RunRecord) -> tuple[str, dict[str, Any]]:
    outcome = record.outcome or {}
    data: dict[str, Any] = {"run_id": str(record.run_id), "status": record.status, "steps_done": record.steps_done, "steps_total": record.steps_total}
    if record.status not in TERMINAL:
        progress = f"{record.steps_done}/{record.steps_total} steps"
        return f"The run is still {record.status} ({progress}). Call get_run with run_id {record.run_id} to check again.", data
    data.update(
        answer=outcome.get("final_answer"),
        decision=(outcome.get("verdict") or {}).get("decision"),
        files=outcome.get("files") or [],
        error=record.error,
    )
    if record.status in {"failed", "cancelled"} and not outcome.get("final_answer"):
        return f"The run {record.status}: {record.error or 'no answer was produced'}", data
    return str(outcome.get("final_answer") or ""), data


def _runs(request: Request) -> RunManager:
    mgr: RunManager | None = getattr(request.app.state, "runs", None)
    if mgr is None:
        raise ToolError("the run manager is not running")
    return mgr


async def _run_agent(request: Request, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    goal, wait_s = _str_arg(args, "goal", min_len=5), _int_arg(args, "wait_seconds", 45, 0, 300)
    mgr = _runs(request)
    record = await mgr.start(goal[:8000], user_id=str(get_user(request).id), actor=request_actor(request))
    if wait_s:
        await mgr.wait(record.run_id, timeout_s=wait_s)
    return _run_view(record)


async def _get_run(request: Request, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    wait_s = _int_arg(args, "wait_seconds", 0, 0, 300)
    try:
        run_id = UUID(_str_arg(args, "run_id"))
    except ValueError:
        raise ToolError("'run_id' is not a valid id") from None
    mgr = _runs(request)
    record = mgr.get(run_id)
    user = get_user(request)
    if record is None or not user.can_access(record.user_id):
        raise ToolError("run not found (runs are kept in memory and are lost when Noesis restarts)")
    if wait_s and record.status not in TERMINAL:
        await mgr.wait(run_id, timeout_s=wait_s)
    return _run_view(record)


_HANDLERS: dict[str, Callable[[Request, dict[str, Any]], Awaitable[tuple[str, dict[str, Any]]]]] = {
    "search_documents": _search_documents,
    "list_documents": _list_documents,
    "ask": _ask,
    "recall_memory": _recall_memory,
    "remember": _remember,
    "run_agent": _run_agent,
    "get_run": _get_run,
}


# ---------------------------------------------------------------------------
# JSON-RPC plumbing
# ---------------------------------------------------------------------------


def _result(msg_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _rpc_error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


async def _call_tool(request: Request, params: dict[str, Any]) -> dict[str, Any]:
    name = params.get("name")
    args = params.get("arguments") or {}
    if name not in _TOOL_NAMES or not isinstance(args, dict):
        raise LookupError(f"unknown tool: {name}")
    needed = TOOL_SCOPES[str(name)]
    if needed not in request_scopes(request):
        await audit.record_event(
            kind="scope.denied",
            user_id=str(get_user(request).id),
            actor=request_actor(request),
            action="tools/call",
            target=str(name),
            outcome="denied",
            detail=f"needs {needed}",
        )
        return {"content": [{"type": "text", "text": missing_scope_message((needed,))}], "isError": True}
    try:
        text, structured = await _HANDLERS[str(name)](request, args)
    except ToolError as exc:
        return {"content": [{"type": "text", "text": str(exc)}], "isError": True}
    except (PermissionError, RuntimeError, ValueError) as exc:
        log.warning("mcp.tool_failed", tool=name, error=str(exc)[:300])
        return {"content": [{"type": "text", "text": f"{name} failed: {exc}"[:500]}], "isError": True}
    return {"content": [{"type": "text", "text": text}], "structuredContent": structured, "isError": False}


async def _dispatch(request: Request, msg: Any) -> dict[str, Any] | None:
    """Handle one JSON-RPC message; ``None`` means nothing is sent back."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return _rpc_error(msg.get("id") if isinstance(msg, dict) else None, INVALID_REQUEST, "not a JSON-RPC 2.0 message")
    method, msg_id, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if not isinstance(method, str):
        return None  # a response from the client to a request we never send
    if "id" not in msg:
        return None  # notification (notifications/initialized, notifications/cancelled, ...)
    if not isinstance(params, dict):
        return _rpc_error(msg_id, INVALID_PARAMS, "params must be an object")
    if method == "initialize":
        wanted = params.get("protocolVersion")
        version = wanted if wanted in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
        return _result(
            msg_id,
            {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "noesis", "title": "Noesis", "version": get_settings().app_version},
                "instructions": INSTRUCTIONS,
            },
        )
    if method == "ping":
        return _result(msg_id, {})
    if method == "tools/list":
        allowed = request_scopes(request)
        return _result(msg_id, {"tools": [t for t in TOOLS if TOOL_SCOPES[t["name"]] in allowed]})
    if method == "tools/call":
        try:
            return _result(msg_id, await _call_tool(request, params))
        except LookupError as exc:
            return _rpc_error(msg_id, INVALID_PARAMS, str(exc))
        except Exception as exc:  # last resort: never let a tool take the endpoint down
            log.error("mcp.tool_crashed", tool=params.get("name"), error=f"{type(exc).__name__}: {exc}"[:300])
            return _rpc_error(msg_id, INTERNAL_ERROR, "internal error while running the tool")
    return _rpc_error(msg_id, METHOD_NOT_FOUND, f"method not found: {method}")


def _transport_error(request: Request, payload: Any) -> Response | None:
    """Checks the Streamable HTTP transport asks of a server before it dispatches."""
    # A browser always sends Origin on a POST.  Only pages served from a
    # configured dashboard origin may call this endpoint, which stops a web
    # page from reaching a local Noesis through DNS rebinding.
    origin = request.headers.get("origin")
    if origin and origin.rstrip("/") not in {str(o).rstrip("/") for o in get_settings().cors_origins}:
        return JSONResponse(_rpc_error(None, INVALID_REQUEST, "origin not allowed"), status_code=status.HTTP_403_FORBIDDEN)
    # After initialize the client names the negotiated protocol version on every request.
    version = request.headers.get("mcp-protocol-version")
    is_initialize = isinstance(payload, dict) and payload.get("method") == "initialize"
    if version and version not in SUPPORTED_PROTOCOLS and not is_initialize:
        message = f"unsupported MCP-Protocol-Version {version!r}; supported: {', '.join(SUPPORTED_PROTOCOLS)}"
        return JSONResponse(_rpc_error(None, INVALID_REQUEST, message), status_code=status.HTTP_400_BAD_REQUEST)
    return None


@router.post("/mcp")
async def mcp_endpoint(request: Request) -> Response:
    try:
        payload = json.loads(await request.body())
    except ValueError:
        return JSONResponse(_rpc_error(None, PARSE_ERROR, "invalid JSON"), status_code=status.HTTP_400_BAD_REQUEST)
    refused = _transport_error(request, payload)
    if refused is not None:
        return refused
    if isinstance(payload, list):  # JSON-RPC batch (protocol 2025-03-26)
        if not payload:
            return JSONResponse(_rpc_error(None, INVALID_REQUEST, "empty batch"), status_code=status.HTTP_400_BAD_REQUEST)
        replies = [r for r in [await _dispatch(request, m) for m in payload] if r is not None]
        return JSONResponse(replies) if replies else Response(status_code=status.HTTP_202_ACCEPTED)
    reply = await _dispatch(request, payload)
    return JSONResponse(reply) if reply is not None else Response(status_code=status.HTTP_202_ACCEPTED)


@router.get("/mcp")
@router.delete("/mcp")
async def mcp_no_stream() -> Response:
    """No server-initiated stream and no sessions: only POST is supported."""
    return Response(status_code=status.HTTP_405_METHOD_NOT_ALLOWED, headers={"Allow": "POST"})
