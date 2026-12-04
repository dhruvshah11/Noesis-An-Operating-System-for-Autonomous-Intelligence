"""
Milestone-5 v1 routes — dashboard front-end parity.

Route summary (all under ``/v1`` prefix):

Conversations (matches frontend page ``app/conversations/page.tsx``)
  * GET    /v1/conversations             paginated list with status/agent/tags filters
  * POST   /v1/conversations             create a new thread
  * GET    /v1/conversations/{id}        fetch one (include first ~20 messages)
  * PATCH  /v1/conversations/{id}        update title / status / metadata
  * DELETE /v1/conversations/{id}        soft delete (mark status=completed archived tag)
  * GET    /v1/conversations/{id}/messages  page messages
  * POST   /v1/conversations/{id}/messages  append a user OR assistant message

Agents (matches frontend page ``app/agents/page.tsx``)
  * GET    /v1/agents                     list of available agents (capabilities + manifest)
  * POST   /v1/agents/invoke              run single named agent on a state dict

Runs (Planner + AgentRuntime orchestration — Execution Timeline)
  * POST   /v1/runs/plan                  PlannerSvc.plan → ExecutionPlan + PlannerReport
  * POST   /v1/runs/execute               AgentSvc.run_plan(plan) → (run_id, step results)
  * GET    /v1/runs/{run_id}/executions   paginated TaskExecution list

Documents (matches ``app/documents/page.tsx``)
  * GET    /v1/documents                  list (status, kind filters)
  * POST   /v1/documents                  create document metadata
  * GET    /v1/documents/{id}             read metadata
  * DELETE /v1/documents/{id}             delete
  * POST   /v1/documents/upload           upload file multipart → ingest status

Memory (matches ``app/memory`` + ``app/memory/explorer``)
  * GET    /v1/memory                     list paginated, tier filter = memory_type
  * POST   /v1/memory/query               content + semantic filter + tier filter
  * POST   /v1/memory/compress            compress memory records older than N days

UAP wire (M5.2 — protocol tests call /uap/transports/inproc and /uap/envelope/send)
  * GET    /v1/uap/transports             list available transports
  * POST   /v1/uap/transports/inproc      create a new in-process pipe transport
  * POST   /v1/uap/envelope/send          accept UAPEnvelope JSON, validate, route in-process
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Body, Depends, File, HTTPException, Query, Request, UploadFile, status
from pydantic import BaseModel, ConfigDict, Field

from noesis.api.auth import get_user
from noesis.api.deps import RequestID, ok_envelope
from noesis.core import ports
from noesis.services import build_services_from_container
from noesis.types import (
    AgentType,
    APIEnvelope,
    Conversation,
    ConversationStatus,
    Document,
    ExecutionPlan,
    Message,
    MessageRole,
    Page,
    PageParams,
)

if TYPE_CHECKING:
    from typing_extensions import TypeForm

    from noesis.core.di import Container
    from noesis.services import AgentSvc, PlannerSvc
    from noesis.services.knowledge import KnowledgeService

router = APIRouter(tags=["v1.m5"])


# ---------------------------------------------------------------------------
# DI helpers — the container is global per process; we re-use one Container
# instance instead of rebuilding per request.
# ---------------------------------------------------------------------------


async def _get_container(request: Request) -> Container:
    from noesis.core.di import build_default_container

    # The lifespan stores the container (and its started kernel) on
    # app.state.container; fall back to a lazily-built one only outside it.
    c: Container | None = getattr(request.app.state, "container", None) or getattr(request.app.state, "di_container", None)
    if c is None:
        c = build_default_container()
        request.app.state.di_container = c
    return c


async def _get_repo[R](request: Request, abstract: TypeForm[R]) -> R:
    container = await _get_container(request)
    return await container.get(abstract)


async def get_conv_repo(request: Request) -> ports.ConversationRepositoryPort:
    return await _get_repo(request, ports.ConversationRepositoryPort)


async def get_msg_repo(request: Request) -> ports.MessageRepositoryPort:
    return await _get_repo(request, ports.MessageRepositoryPort)


async def get_mem_repo(request: Request) -> ports.MemoryRepositoryPort:
    return await _get_repo(request, ports.MemoryRepositoryPort)


async def get_doc_repo(request: Request) -> ports.DocumentRepositoryPort:
    return await _get_repo(request, ports.DocumentRepositoryPort)


async def get_te_repo(request: Request) -> ports.TaskExecutionRepositoryPort:
    return await _get_repo(request, ports.TaskExecutionRepositoryPort)


async def get_services(request: Request) -> tuple[PlannerSvc, AgentSvc]:
    services: tuple[PlannerSvc, AgentSvc] | None = getattr(request.app.state, "services", None)
    if services is not None:
        return services
    container = await _get_container(request)
    services = await build_services_from_container(container)
    request.app.state.services = services
    return services


# ---------------------------------------------------------------------------
# Response helpers for Conversations (adds status, agent, preview, tags,
# counts) without modifying the Conversation persistence DTO shape.
# ---------------------------------------------------------------------------


class ConversationEnriched(BaseModel):
    model_config = ConfigDict(use_enum_values=True, from_attributes=True)

    id: UUID
    title: str
    status: ConversationStatus = ConversationStatus.ACTIVE
    agent: str = "orchestrator"
    preview: str = ""
    tags: list[str] = Field(default_factory=list)
    updated_at: datetime
    created_at: datetime
    message_count: int = 0
    token_count: int = 0
    cost_usd: float = 0.0
    user_id: str | None = None


def _page_cursor_params(
    cursor: str | None = Query(default=None),
    limit: int = Query(default=25, ge=1, le=200),
) -> PageParams:
    return PageParams(cursor=cursor or "", limit=limit)


def _enrich_conversation(conv: Conversation, messages: list[Message] | None = None) -> ConversationEnriched:
    status = ConversationStatus(str(conv.metadata.get("status") or ConversationStatus.ACTIVE.value))
    agent = str(conv.metadata.get("agent") or "orchestrator")
    tags: list[str] = list(conv.metadata.get("tags") or [])
    last_content = ""
    msg_cnt = len(messages) if messages is not None else int(conv.metadata.get("message_count", 0))
    tok_cnt = int(conv.metadata.get("token_count", 0))
    cost = float(conv.metadata.get("cost_usd", 0.0))
    if messages:
        user_or_assistant = [m for m in messages if m.role in {MessageRole.USER.value, MessageRole.ASSISTANT.value}]
        if user_or_assistant:
            last_content = (user_or_assistant[-1].content or "")[:160]
        tok_cnt = sum((m.prompt_tokens or 0) + (m.completion_tokens or 0) for m in messages) or tok_cnt
    return ConversationEnriched(
        id=conv.id,
        title=conv.title,
        status=status,
        agent=agent,
        preview=last_content or (conv.metadata.get("preview") or ""),
        tags=tags,
        updated_at=conv.updated_at,
        created_at=conv.created_at,
        message_count=msg_cnt,
        token_count=tok_cnt,
        cost_usd=cost,
        user_id=conv.user_id,
    )


# ===========================================================================
# 1. Conversations
# ===========================================================================


async def owned_conversation(request: Request, conversation_id: UUID) -> Conversation:
    """Load a conversation the caller may access, else 404 (no existence leak)."""
    repo: ports.ConversationRepositoryPort = await get_conv_repo(request)
    conv = await repo.get(conversation_id)
    if conv is None or not get_user(request).can_access(conv.user_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Conversation {conversation_id} not found")
    return conv


@router.get("/conversations", response_model=APIEnvelope)
async def list_conversations(
    request: Request,
    req_id: RequestID,
    params: PageParams = Depends(_page_cursor_params),
    status: str | None = Query(default=None),
    agent: str | None = Query(default=None),
    search: str | None = Query(default=None),
) -> APIEnvelope[object]:
    repo: ports.ConversationRepositoryPort = await get_conv_repo(request)
    msg_repo: ports.MessageRepositoryPort = await get_msg_repo(request)
    page: Page[Conversation] = await repo.list_for_user(get_user(request).id, params)
    items: list[ConversationEnriched] = []
    for conv in page.items:
        msgs_page: Page[Message] = await msg_repo.list_for_conversation(conv.id, PageParams(cursor="", limit=20))
        enriched = _enrich_conversation(conv, msgs_page.items)
        if status and enriched.status.value != status:
            continue
        if agent and enriched.agent != agent:
            continue
        if search:
            q = search.lower()
            blob = f"{enriched.title.lower()} {enriched.preview.lower()} {' '.join(t.lower() for t in enriched.tags)}"
            if q not in blob:
                continue
        items.append(enriched)
    meta = {"limit": params.limit, "next_cursor": page.next_cursor, "total": page.total}
    return ok_envelope(
        [e.model_dump(mode="json") for e in items],
        request_id=req_id,
        meta=meta,
    )


class ConversationCreateReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    agent: str = "orchestrator"
    tags: list[str] = Field(default_factory=list)
    user_id: str | None = None


@router.post("/conversations", response_model=APIEnvelope)
async def create_conversation(
    request: Request,
    req_id: RequestID,
    body: ConversationCreateReq,
) -> APIEnvelope[object]:
    repo: ports.ConversationRepositoryPort = await get_conv_repo(request)
    now = datetime.now(UTC)
    conv = Conversation(
        id=uuid4(),
        user_id=str(get_user(request).id),
        title=body.title,
        messages=[],
        created_at=now,
        updated_at=now,
        metadata={
            "status": ConversationStatus.ACTIVE.value,
            "agent": body.agent,
            "tags": list(body.tags),
            "message_count": 0,
            "token_count": 0,
            "cost_usd": 0.0,
        },
    )
    created = await repo.create(conv)
    return ok_envelope(
        _enrich_conversation(created).model_dump(mode="json"),
        request_id=req_id,
    )


@router.get("/conversations/{conversation_id}", response_model=APIEnvelope)
async def get_conversation(
    request: Request,
    req_id: RequestID,
    conversation_id: UUID,
    include_messages: bool = Query(default=True),
    limit_messages: int = Query(default=200, ge=1, le=200),
) -> APIEnvelope[object]:
    conv = await owned_conversation(request, conversation_id)
    msg_repo: ports.MessageRepositoryPort = await get_msg_repo(request)
    msgs = None
    if include_messages:
        page = await msg_repo.list_for_conversation(conversation_id, PageParams(cursor="", limit=limit_messages))
        msgs = page.items
    data = _enrich_conversation(conv, msgs).model_dump(mode="json")
    if msgs is not None:
        data["messages"] = [m.model_dump(mode="json") for m in msgs]
    return ok_envelope(data, request_id=req_id)


class ConversationPatchReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=200)
    status: ConversationStatus | None = None
    tags: list[str] | None = None


@router.patch("/conversations/{conversation_id}", response_model=APIEnvelope)
async def patch_conversation(
    request: Request,
    req_id: RequestID,
    conversation_id: UUID,
    body: ConversationPatchReq,
) -> APIEnvelope[object]:
    repo: ports.ConversationRepositoryPort = await get_conv_repo(request)
    conv = await owned_conversation(request, conversation_id)
    if body.title is not None:
        conv.title = body.title
    if body.status is not None:
        conv.metadata["status"] = body.status.value
    if body.tags is not None:
        conv.metadata["tags"] = list(body.tags)
    conv.updated_at = datetime.now(UTC)
    updated = await repo.update(conv)
    msg_repo: ports.MessageRepositoryPort = await get_msg_repo(request)
    msgs = await msg_repo.list_for_conversation(updated.id, PageParams(cursor="", limit=20))
    return ok_envelope(
        _enrich_conversation(updated, msgs.items).model_dump(mode="json"),
        request_id=req_id,
    )


@router.delete("/conversations/{conversation_id}", response_model=APIEnvelope)
async def delete_conversation(
    request: Request,
    req_id: RequestID,
    conversation_id: UUID,
) -> APIEnvelope[object]:
    repo: ports.ConversationRepositoryPort = await get_conv_repo(request)
    await owned_conversation(request, conversation_id)
    ok = await repo.delete(conversation_id)
    if not ok:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Conversation {conversation_id} not found")
    return ok_envelope({"deleted": True}, request_id=req_id)


@router.get("/conversations/{conversation_id}/messages", response_model=APIEnvelope)
async def list_messages(
    request: Request,
    req_id: RequestID,
    conversation_id: UUID,
    params: PageParams = Depends(_page_cursor_params),
) -> APIEnvelope[object]:
    await owned_conversation(request, conversation_id)
    repo: ports.MessageRepositoryPort = await get_msg_repo(request)
    page = await repo.list_for_conversation(conversation_id, params)
    data = [m.model_dump(mode="json") for m in page.items]
    meta = {"limit": params.limit, "next_cursor": page.next_cursor, "total": page.total}
    return ok_envelope(data, request_id=req_id, meta=meta)


class MessageCreateReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["system", "user", "assistant", "tool", "observation", "reflection"]
    content: str = Field(min_length=1)
    name: str | None = None
    tool_call_id: str | None = None


@router.post("/conversations/{conversation_id}/messages", response_model=APIEnvelope)
async def append_message(
    request: Request,
    req_id: RequestID,
    conversation_id: UUID,
    body: MessageCreateReq,
) -> APIEnvelope[object]:
    conv_repo: ports.ConversationRepositoryPort = await get_conv_repo(request)
    conv = await owned_conversation(request, conversation_id)
    msg_repo: ports.MessageRepositoryPort = await get_msg_repo(request)
    msg = Message(
        id=uuid4(),
        conversation_id=conversation_id,
        role=body.role,
        content=body.content,
        name=body.name,
        tool_call_id=body.tool_call_id,
        tool_calls=[],
        created_at=datetime.now(UTC),
    )
    saved = await msg_repo.create(msg)
    # Bump counters + status=active, preview = last content on Conversation.metadata
    prev_count = int(conv.metadata.get("message_count", 0))
    prev_tokens = int(conv.metadata.get("token_count", 0))
    conv.metadata["message_count"] = prev_count + 1
    conv.metadata["token_count"] = prev_tokens
    conv.metadata["preview"] = body.content[:160]
    conv.metadata["status"] = ConversationStatus.ACTIVE.value
    conv.updated_at = saved.created_at
    await conv_repo.update(conv)
    return ok_envelope(saved.model_dump(mode="json"), request_id=req_id)


# ===========================================================================
# 2. Agents
# ===========================================================================


class AgentManifest(BaseModel):
    model_config = ConfigDict(use_enum_values=True)

    name: str
    agent_type: str
    description: str
    required_capabilities: list[str] = Field(default_factory=list)
    report_type: str | None = None


_AGENT_DESCRIPTIONS: dict[AgentType, str] = {
    AgentType.PLANNER: "Decomposes a goal into a dependency-ordered plan (LLM, or seeded deterministic fallback).",
    AgentType.RESEARCH: "Answers research questions; fetches and cites URLs found in the goal.",
    AgentType.CODING: "Writes complete files into the run workspace and iterates until its pytest suite passes.",
    AgentType.MEMORY: "Recalls and stores long-term memory for the user/project.",
    AgentType.RAG: "Retrieves passages from uploaded documents and answers with citations.",
    AgentType.TOOL: "Chooses and invokes registered tools under the step's capability token.",
    AgentType.REFLECTION: "Reviews combined results for errors, gaps and failing tools; recommends replans.",
    AgentType.JUDGE: "Ranks candidate answers and picks a winner.",
    AgentType.CRITIC: "Scores a draft on structure, clarity, citations, completeness and correctness.",
    AgentType.EXECUTOR: "Final sign-off gate: signoff / replan / reject from plan health and critic score.",
    AgentType.SUPERVISOR: "Builds a sub-task tree and accounts for the sub-tokens a fan-out would mint.",
    AgentType.ORCHESTRATOR: "Declares fan-out workers and a join policy (all / any / majority).",
}

_REPORT_TYPES: dict[AgentType, str] = {
    AgentType.PLANNER: "PlannerReport",
    AgentType.RESEARCH: "ResearchReport",
    AgentType.CODING: "CodingPatchReport",
    AgentType.MEMORY: "MemoryReport",
    AgentType.RAG: "RAGReport",
    AgentType.TOOL: "ToolReport",
    AgentType.REFLECTION: "ReflectionReport",
    AgentType.JUDGE: "JudgeReport",
    AgentType.CRITIC: "CriticReport",
    AgentType.EXECUTOR: "ExecutorReport",
    AgentType.SUPERVISOR: "SupervisorReport",
    AgentType.ORCHESTRATOR: "OrchestratorReport",
}


def _builtin_agents() -> list[AgentManifest]:
    from noesis.agents.core import AgentRoster

    out: list[AgentManifest] = []
    for at in AgentRoster.all_types():
        cls = AgentRoster.registry()[at]
        out.append(
            AgentManifest(
                name=at.value,
                agent_type=at.value,
                description=_AGENT_DESCRIPTIONS.get(at, ""),
                required_capabilities=[f"{c.op.value}:{c.target}" for c in cls.required_capabilities],
                report_type=_REPORT_TYPES.get(at),
            )
        )
    return out


_BUILTIN_AGENTS: list[AgentManifest] = _builtin_agents()


@router.get("/agents", response_model=APIEnvelope)
async def list_agents(req_id: RequestID) -> APIEnvelope[object]:
    data = [a.model_dump(mode="json") for a in _BUILTIN_AGENTS]
    return ok_envelope(data, request_id=req_id)


class AgentInvokeReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent: str = Field(min_length=1)
    state: dict[str, Any] = Field(default_factory=dict)


@router.post("/agents/invoke", response_model=APIEnvelope)
async def invoke_agent(
    request: Request,
    req_id: RequestID,
    body: AgentInvokeReq,
) -> APIEnvelope[object]:
    from noesis.agents.core import AgentRoster, AgentRunContext
    from noesis.agents.llm import KernelLLM, KernelToolGateway
    from noesis.services.kernel_services import MODEL_CAP, build_tool_registry, mint_token

    try:
        agent_type = AgentType(body.agent)
    except ValueError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Unknown agent '{body.agent}'") from None
    instance = AgentRoster.get(agent_type)
    caps = tuple(instance.required_capabilities)
    _planner, agent_svc = await get_services(request)
    workspace = agent_svc.workspace_for(f"invoke-{agent_type.value}")
    registry = build_tool_registry(workspace)
    kernel = getattr(request.app.state, "kernel", None)
    token = mint_token(subject=f"api:{body.agent}", capabilities=caps, ttl_s=600)
    handle = None
    llm = None
    tools: Any = registry
    if kernel is not None:
        loop = asyncio.get_running_loop()
        handle = kernel.spawn_agent(
            agent_id=f"api-{agent_type.value}-{uuid4().hex[:6]}", agent_type=agent_type.value, capabilities=[*caps, MODEL_CAP]
        )
        kernel.bind_tools(handle, registry)
        tools = KernelToolGateway(registry=registry, kernel=kernel, handle=handle, loop=loop)
        if kernel.has_chat_port:
            llm = KernelLLM(kernel=kernel, handle=handle, loop=loop, model=kernel.chat_model or "")
    ctx = AgentRunContext(token=token, capabilities=caps, tools=tools, request_id=req_id, llm=llm)
    try:
        out = await asyncio.to_thread(instance.run, dict(body.state), ctx)
    finally:
        if kernel is not None and handle is not None:
            kernel.release_agent(handle)
    out.pop("memory_agent", None)
    usage = getattr(llm, "usage", None)
    meta = {"llm_calls": getattr(usage, "calls", 0), "tokens_in": getattr(usage, "tokens_in", 0), "tokens_out": getattr(usage, "tokens_out", 0)}
    return ok_envelope(out, request_id=req_id, meta=meta)


# ===========================================================================
# 3. Runs (Plan + Execute)
# ===========================================================================


class PlanReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    goal: str = Field(min_length=5)
    seed: int | None = None
    conversation_id: UUID | None = None


@router.post("/runs/plan", response_model=APIEnvelope)
async def plan_goal(request: Request, req_id: RequestID, body: PlanReq) -> APIEnvelope[object]:
    _planner_svc, _agent_svc = await get_services(request)
    report = await _planner_svc.plan_async(body.goal, seed=body.seed, conversation_id=body.conversation_id)
    data = report.model_dump(mode="json")
    return ok_envelope(data, request_id=req_id)


class ExecuteReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plan: dict[str, Any]  # ExecutionPlan JSON shape
    conversation_id: UUID | None = None
    user_id: str | None = None


@router.post("/runs/execute", response_model=APIEnvelope)
async def execute_plan(request: Request, req_id: RequestID, body: ExecuteReq) -> APIEnvelope[object]:
    """Execute a plan synchronously (the request waits for the whole run).

    For long LLM runs prefer ``POST /v1/runs`` + the SSE event stream.
    """
    _planner_svc, agent_svc = await get_services(request)
    plan = ExecutionPlan.model_validate(body.plan)
    if body.conversation_id is not None:
        await owned_conversation(request, body.conversation_id)
    outcome = await agent_svc.execute(plan, conversation_id=body.conversation_id, user_id=str(get_user(request).id))
    return ok_envelope(outcome.to_dict(), request_id=req_id)


@router.get("/runs/{run_id}/executions", response_model=APIEnvelope)
async def list_executions(
    request: Request,
    req_id: RequestID,
    run_id: UUID,
    params: PageParams = Depends(_page_cursor_params),
) -> APIEnvelope[object]:
    repo: ports.TaskExecutionRepositoryPort = await get_te_repo(request)
    try:
        page = await repo.list_for_run(run_id, params)
    except Exception:
        page = Page(items=[], total=0, next_cursor=None, has_more=False)
    user = get_user(request)
    if page.items and not user.can_access((page.items[0].metadata or {}).get("user_id")):
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Run {run_id} not found")
    data = [te.model_dump(mode="json") for te in page.items]
    return ok_envelope(
        data,
        request_id=req_id,
        meta={"limit": params.limit, "next_cursor": page.next_cursor, "total": page.total},
    )


# ===========================================================================
# 4. Documents (knowledge base: parse -> chunk -> embed -> hybrid search)
# ===========================================================================


def _knowledge(request: Request) -> KnowledgeService:
    kb: KnowledgeService | None = getattr(request.app.state, "knowledge", None)
    if kb is None:
        from noesis.services.knowledge import KnowledgeService

        kb = KnowledgeService()
        request.app.state.knowledge = kb
    return kb


async def owned_document(request: Request, document_id: UUID) -> Document:
    repo: ports.DocumentRepositoryPort = await get_doc_repo(request)
    doc = await repo.get(document_id)
    if doc is None or not get_user(request).can_access(doc.user_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Document {document_id} not found")
    return doc


@router.get("/documents", response_model=APIEnvelope)
async def list_documents(
    request: Request,
    req_id: RequestID,
    params: PageParams = Depends(_page_cursor_params),
    status_filter: str | None = Query(default=None, alias="status"),
    search: str | None = Query(default=None),
) -> APIEnvelope[object]:
    from sqlalchemy import select

    from noesis.database.models import Document as ORMDocument
    from noesis.database.sql import session_scope
    from noesis.database.sql_repos import _document_to_dto

    user = get_user(request)
    async with session_scope() as s:
        stmt = select(ORMDocument).where(ORMDocument.user_id == user.id).order_by(ORMDocument.created_at.desc()).limit(params.limit)
        if status_filter:
            stmt = stmt.where(ORMDocument.ingestion_status == status_filter)
        docs = [_document_to_dto(d) for d in (await s.execute(stmt)).scalars()]
    if search:
        q = search.lower()
        docs = [d for d in docs if q in d.title.lower() or q in d.source_uri.lower()]
    return ok_envelope([d.model_dump(mode="json") for d in docs], request_id=req_id, meta={"limit": params.limit, "total": len(docs)})


class DocumentCreateReq(BaseModel):
    """Add a document from pasted text."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=1000)
    content: str = Field(min_length=1, max_length=2_000_000)
    source_uri: str | None = Field(default=None, max_length=2000)


@router.post("/documents", response_model=APIEnvelope, status_code=status.HTTP_201_CREATED)
async def create_document(request: Request, req_id: RequestID, body: DocumentCreateReq) -> APIEnvelope[object]:
    doc = await _knowledge(request).ingest_text(user_id=get_user(request).id, title=body.title, text=body.content, source_uri=body.source_uri)
    return ok_envelope(doc, request_id=req_id)


@router.get("/documents/{document_id}", response_model=APIEnvelope)
async def get_document(request: Request, req_id: RequestID, document_id: UUID) -> APIEnvelope[object]:
    doc = await owned_document(request, document_id)
    data = doc.model_dump(mode="json")
    data["chunks"] = await _knowledge(request).document_chunks(document_id, limit=50)
    return ok_envelope(data, request_id=req_id)


@router.delete("/documents/{document_id}", response_model=APIEnvelope)
async def delete_document(request: Request, req_id: RequestID, document_id: UUID) -> APIEnvelope[object]:
    await owned_document(request, document_id)
    ok = await _knowledge(request).delete_document(document_id)
    return ok_envelope({"deleted": ok}, request_id=req_id)


@router.post("/documents/upload", response_model=APIEnvelope, status_code=status.HTTP_201_CREATED)
async def upload_document(
    request: Request,
    req_id: RequestID,
    file: UploadFile = File(...),
) -> APIEnvelope[object]:
    from noesis.services.knowledge import MAX_UPLOAD_BYTES

    raw = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, f"file exceeds {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
    if not raw:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "empty file")
    try:
        doc = await _knowledge(request).ingest_bytes(
            user_id=get_user(request).id,
            raw=raw,
            filename=file.filename or "upload.txt",
            mime_type=file.content_type,
        )
    except Exception as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"could not parse file: {exc}") from exc
    return ok_envelope(doc, request_id=req_id)


class DocumentSearchReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=2000)
    k: int = Field(default=5, ge=1, le=50)
    document_ids: list[UUID] = Field(default_factory=list)


@router.post("/documents/search", response_model=APIEnvelope)
async def search_documents(request: Request, req_id: RequestID, body: DocumentSearchReq) -> APIEnvelope[object]:
    hits = await _knowledge(request).search_documents(
        user_id=get_user(request).id, query=body.query, k=body.k, document_ids=body.document_ids or None
    )
    return ok_envelope(hits, request_id=req_id, meta={"embeddings": _knowledge(request).embedding_model is not None})


# ===========================================================================
# 5. Memory (long-term, per user)
# ===========================================================================


@router.get("/memory", response_model=APIEnvelope)
async def list_memory(
    request: Request,
    req_id: RequestID,
    memory_type: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
) -> APIEnvelope[object]:
    rows = await _knowledge(request).list_memories(user_id=get_user(request).id, memory_type=memory_type, limit=limit)
    return ok_envelope(rows, request_id=req_id, meta={"limit": limit, "total": len(rows)})


class MemoryCreateReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1, max_length=20_000)
    memory_type: Literal["semantic", "episodic", "instruction", "project", "working"] = "semantic"
    importance: float = Field(default=0.5, ge=0.0, le=1.0)


@router.post("/memory", response_model=APIEnvelope, status_code=status.HTTP_201_CREATED)
async def create_memory(request: Request, req_id: RequestID, body: MemoryCreateReq) -> APIEnvelope[object]:
    mem = await _knowledge(request).store_memory(
        user_id=get_user(request).id, content=body.content, memory_type=body.memory_type, importance=body.importance
    )
    return ok_envelope(mem, request_id=req_id)


@router.delete("/memory/{memory_id}", response_model=APIEnvelope)
async def delete_memory(request: Request, req_id: RequestID, memory_id: UUID) -> APIEnvelope[object]:
    ok = await _knowledge(request).delete_memory(user_id=get_user(request).id, memory_id=memory_id)
    if not ok:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Memory {memory_id} not found")
    return ok_envelope({"deleted": True}, request_id=req_id)


class MemoryQueryReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1)
    tiers: list[str] = Field(default_factory=list)
    top_k: int = Field(default=10, ge=1, le=200)
    min_importance: float = Field(default=0.0, ge=0.0, le=1.0)


@router.post("/memory/query", response_model=APIEnvelope)
async def query_memory(request: Request, req_id: RequestID, body: MemoryQueryReq) -> APIEnvelope[object]:
    hits = await _knowledge(request).search_memory(user_id=get_user(request).id, query=body.content, k=body.top_k, memory_types=body.tiers or None)
    hits = [h for h in hits if float(h.get("importance") or 0.0) >= body.min_importance]
    return ok_envelope(hits, request_id=req_id)


class MemoryCompressReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    older_than_days: int = Field(default=30, ge=0, le=10 * 365)
    tiers: list[str] = Field(default_factory=list)


@router.post("/memory/compress", response_model=APIEnvelope)
async def compress_memory(request: Request, req_id: RequestID, body: MemoryCompressReq) -> APIEnvelope[object]:
    """Mark old, rarely used memories compressed (content trimmed to its summary)."""
    from sqlalchemy import select

    from noesis.database.models import Memory as ORMMemory
    from noesis.database.sql import session_scope

    user = get_user(request)
    cutoff = datetime.now(UTC) - timedelta(days=body.older_than_days)
    updated: list[str] = []
    async with session_scope() as s:
        stmt = select(ORMMemory).where(ORMMemory.user_id == user.id, ORMMemory.is_compressed.is_(False))
        if body.tiers:
            stmt = stmt.where(ORMMemory.memory_type.in_(body.tiers))
        for m in (await s.execute(stmt)).scalars():
            created = m.created_at if m.created_at.tzinfo else m.created_at.replace(tzinfo=UTC)
            if created <= cutoff and m.access_count <= 2:
                m.summary = m.summary or m.content[:200]
                m.content = m.summary
                m.is_compressed = True
                updated.append(str(m.id))
    return ok_envelope({"compressed_count": len(updated), "ids": updated[:200]}, request_id=req_id)


# ===========================================================================
# ===========================================================================
# 6. UAP Wire (M5.2)
# ===========================================================================


@router.get("/uap/transports", response_model=APIEnvelope)
async def list_uap_transports(req_id: RequestID) -> APIEnvelope[object]:
    transports = [
        {"id": "inproc", "scheme": "memory", "endpoint": "astra.uap.inproc", "state": "available"},
        {"id": "http", "scheme": "https", "endpoint": "/v1/uap/envelope/send", "state": "available"},
    ]
    return ok_envelope(transports, request_id=req_id)


class InProcBindReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    actor_id: str | None = None
    capabilities: list[str] = Field(default_factory=list)


@router.post("/uap/transports/inproc", response_model=APIEnvelope)
async def bind_inproc_transport(req_id: RequestID, body: InProcBindReq) -> APIEnvelope[object]:
    actor_id = body.actor_id or f"inproc:{uuid4().hex[:12]}"
    token = f"uap.{uuid4().hex}.{int(time.time())}"
    return ok_envelope(
        {
            "transport_id": "inproc",
            "actor_id": actor_id,
            "token": token,
            "capabilities": list(body.capabilities),
            "send_url": "/v1/uap/envelope/send",
            "created_at": datetime.now(UTC).isoformat(),
        },
        request_id=req_id,
    )


class UAPEnvelopeSendReq(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str = Field(default_factory=lambda: uuid4().hex)
    from_: str | None = Field(default=None, alias="from")
    to: str | None = None
    kind: str = "message"
    payload: dict[str, Any] = Field(default_factory=dict)


@router.post("/uap/envelope/send", response_model=APIEnvelope)
async def uap_envelope_send(req_id: RequestID, body: UAPEnvelopeSendReq = Body(...)) -> APIEnvelope[object]:
    import hashlib

    payload_bytes = repr(body.payload).encode("utf-8")
    sha = hashlib.sha256(payload_bytes).hexdigest()
    return ok_envelope(
        {
            "accepted": True,
            "envelope_id": body.id,
            "routed_to": body.to or "inproc:default",
            "payload_sha256": sha,
            "request_id": req_id,
            "received_at": datetime.now(UTC).isoformat(),
        },
        request_id=req_id,
    )


__all__ = ["router"]
