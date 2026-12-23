"""Kernel-mediated access for API clients, and the grounded chat built on it.

The dashboard reaches Noesis through runs.  Developer-facing entry points (the
OpenAI-compatible endpoint and the MCP server) need the same building blocks
for one request at a time: search the caller's documents, recall and store
memories, and call the model.  :class:`KernelSession` provides them as kernel
syscalls, so these entry points pass the same capability check and leave the
same trace spans as agents do.

:func:`prepare_grounded_chat` turns a chat history into one model call that is
grounded in the caller's documents and memories and cites its sources.
"""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from noesis.kernel.capabilities import Capability, CapabilityOp, PermissionDenied
from noesis.kernel.kernel import SysCall

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    from noesis.kernel.kernel import AgentHandle, Kernel

# What each API-key scope lets the per-request kernel agent do.  A scope the
# caller lacks is simply not in the agent's capability table, so the kernel
# itself refuses the syscall, whatever the route code does.
SCOPE_CAPABILITIES: dict[str, Capability] = {
    "chat": Capability(op=CapabilityOp.MODEL_INFERENCE, target="chat"),
    "documents:read": Capability(op=CapabilityOp.RAG_SEARCH, target="*"),
    "memory:read": Capability(op=CapabilityOp.MEMORY_READ, target="*"),
    "memory:write": Capability(op=CapabilityOp.MEMORY_WRITE, target="semantic"),
}
ASSISTANT_CAPS = tuple(SCOPE_CAPABILITIES.values())


def capabilities_for(scopes: frozenset[str] | None) -> list[Capability]:
    """Kernel capabilities for a caller's scopes (``None`` = a full session)."""
    if scopes is None:
        return list(ASSISTANT_CAPS)
    return [cap for scope, cap in SCOPE_CAPABILITIES.items() if scope in scopes]


MAX_PASSAGE_CHARS = 1200
MAX_HISTORY_MESSAGES = 12


class ModelUnavailable(RuntimeError):
    """No chat model is attached, or the model call failed."""


@dataclass(slots=True)
class ChatResult:
    content: str
    model: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0


class KernelSession:
    """A short-lived kernel agent acting for one authenticated API request."""

    def __init__(self, kernel: Kernel, handle: AgentHandle, capabilities: Sequence[Capability] = ASSISTANT_CAPS) -> None:
        self._kernel = kernel
        self._handle = handle
        self._ops = frozenset(cap.op for cap in capabilities)

    def can(self, op: CapabilityOp) -> bool:
        """Whether this session was granted ``op`` (the kernel enforces it either way)."""
        return op in self._ops

    @property
    def model(self) -> str:
        return self._kernel.chat_model or ""

    @property
    def has_model(self) -> bool:
        return self._kernel.has_chat_port

    async def _call(self, call: SysCall, payload: dict[str, Any]) -> dict[str, Any]:
        res = await self._kernel.syscall(self._handle, call, payload)
        if res.denied:
            raise PermissionError(res.error or "denied by the kernel")
        if not res.success:
            raise RuntimeError(res.error or f"{call.value} failed")
        return res.payload or {}

    async def search_documents(self, query: str, k: int = 5) -> list[dict[str, Any]]:
        return list((await self._call(SysCall.RAG_SEARCH, {"query": query, "k": k, "namespace": "workspace:user"})).get("hits") or [])

    async def search_memory(self, query: str, k: int = 5) -> list[dict[str, Any]]:
        """The ``k`` best memories, one per distinct text.

        Repeating a goal stores one episodic memory per run with the same
        summary; without this they would fill every slot and push out the
        facts the caller is looking for.
        """
        payload = {"query": query, "k": min(k * 4, 40), "zone": "semantic"}
        hits = list((await self._call(SysCall.MEMORY_SEARCH, payload)).get("hits") or [])
        distinct: list[dict[str, Any]] = []
        seen: set[str] = set()
        for hit in hits:
            text = " ".join(str(hit.get("summary") or hit.get("content") or "").lower().split())
            if text and text not in seen:
                seen.add(text)
                distinct.append(hit)
        return distinct[:k]

    async def store_memory(self, content: str, *, memory_type: str = "semantic", importance: float = 0.5) -> dict[str, Any]:
        payload = {"content": content, "memory_type": memory_type, "importance": importance, "zone": "semantic"}
        return dict((await self._call(SysCall.MEMORY_WRITE, payload)).get("memory") or {})

    def _chat_payload(
        self, messages: list[dict[str, str]], system_prompt: str | None, max_tokens: int | None, temperature: float | None
    ) -> dict[str, Any]:
        return {"messages": messages, "system_prompt": system_prompt, "max_tokens": max_tokens, "temperature": temperature}

    async def chat(
        self, messages: list[dict[str, str]], *, system_prompt: str | None = None, max_tokens: int | None = None, temperature: float | None = None
    ) -> ChatResult:
        if not self.has_model:
            raise ModelUnavailable("no chat model is available")
        try:
            out = await self._call(SysCall.MODEL_CHAT, self._chat_payload(messages, system_prompt, max_tokens, temperature))
        except RuntimeError as exc:
            raise ModelUnavailable(str(exc)) from exc
        usage = out.get("usage") or {}
        return ChatResult(
            content=str(out.get("content") or ""),
            model=str(out.get("model") or self.model),
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
        )

    async def chat_stream(
        self, messages: list[dict[str, str]], *, system_prompt: str | None = None, max_tokens: int | None = None, temperature: float | None = None
    ) -> AsyncIterator[str]:
        if not self.has_model:
            raise ModelUnavailable("no chat model is available")
        payload = self._chat_payload(messages, system_prompt, max_tokens, temperature)
        try:
            async for delta in self._kernel.model_chat_stream(self._handle, payload):
                yield delta
        except PermissionDenied as exc:
            raise PermissionError(str(exc)) from exc
        except Exception as exc:
            raise ModelUnavailable(f"{type(exc).__name__}: {exc}"[:300]) from exc


@asynccontextmanager
async def kernel_session(
    kernel: Kernel, *, user_id: str, kind: str = "assistant", scopes: frozenset[str] | None = None, actor: str = "session"
) -> AsyncIterator[KernelSession]:
    """Spawn a per-request kernel agent for ``user_id`` and release it afterwards.

    The agent gets only the capabilities ``scopes`` allow; ``actor`` says how
    the caller authenticated and ends up in the audit log.
    """
    capabilities = capabilities_for(scopes)
    handle = kernel.spawn_agent(agent_id=f"{kind}-{uuid4().hex[:8]}", agent_type=kind, capabilities=capabilities)
    kernel.bind_context(handle, user_id=user_id, actor=actor)
    try:
        yield KernelSession(kernel, handle, capabilities)
    finally:
        kernel.release_agent(handle)


# ---------------------------------------------------------------------------
# Grounded chat
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = (
    "You are Noesis, a helpful assistant that runs on the user's own machine. "
    "Answer the user's latest message directly and concisely.\n"
    "When numbered sources from the user's documents are provided, base your answer on them where they are relevant "
    "and cite them inline as [1], [2]. If the sources do not contain the answer, say so in one sentence and then "
    "answer from general knowledge, without citations. Never invent a citation."
)


@dataclass(slots=True)
class GroundedPrompt:
    system_prompt: str
    messages: list[dict[str, str]]
    sources: list[dict[str, Any]] = field(default_factory=list)
    memories: list[dict[str, Any]] = field(default_factory=list)


def _text_of(content: Any) -> str:
    """OpenAI message content is a string or a list of parts; keep the text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") in (None, "text"))
    return "" if content is None else str(content)


def split_history(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, str]], str]:
    """Return (client system text, user/assistant turns, latest user message)."""
    system_parts: list[str] = []
    turns: list[dict[str, str]] = []
    for m in messages:
        role = str(m.get("role") or "user")
        text = _text_of(m.get("content")).strip()
        if not text:
            continue
        if role in {"system", "developer"}:
            system_parts.append(text)
        elif role in {"user", "assistant"}:
            turns.append({"role": role, "content": text})
    query = next((t["content"] for t in reversed(turns) if t["role"] == "user"), "")
    return "\n\n".join(system_parts), turns[-MAX_HISTORY_MESSAGES:], query


async def prepare_grounded_chat(
    session: KernelSession, messages: list[dict[str, Any]], *, k_documents: int = 4, k_memories: int = 3
) -> GroundedPrompt:
    """Retrieve the caller's relevant passages and memories and build the prompt."""
    client_system, turns, query = split_history(messages)
    sources: list[dict[str, Any]] = []
    memories: list[dict[str, Any]] = []
    if query:
        # Ground the answer in what the caller may read.  Retrieval problems
        # must not block a chat: answer without grounding instead.
        if session.can(CapabilityOp.RAG_SEARCH):
            try:
                sources = await session.search_documents(query, k=k_documents)
            except (RuntimeError, PermissionError):
                sources = []
        if session.can(CapabilityOp.MEMORY_READ):
            try:
                memories = await session.search_memory(query, k=k_memories)
            except (RuntimeError, PermissionError):
                memories = []
    parts = [SYSTEM_PROMPT]
    if client_system:
        parts.append(f"Additional instructions from the application:\n{client_system}")
    if memories:
        parts.append(
            "What you remember about this user:\n" + "\n".join(f"- {str(m.get('summary') or m.get('content') or '')[:300]}" for m in memories)
        )
    if sources:
        blocks = [
            f"[{i}] {s.get('document_title') or 'Document'}\n{str(s.get('text') or '')[:MAX_PASSAGE_CHARS]}" for i, s in enumerate(sources, start=1)
        ]
        parts.append("Sources from the user's documents:\n\n" + "\n\n".join(blocks))
    return GroundedPrompt(system_prompt="\n\n".join(parts), messages=turns, sources=sources, memories=memories)


_CITATION = re.compile(r"\[(\d{1,2})\]")


def cited_sources(answer: str, sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The sources the answer actually cites, in citation order, without duplicates."""
    seen: list[int] = []
    for m in _CITATION.finditer(answer):
        n = int(m.group(1))
        if 1 <= n <= len(sources) and n not in seen:
            seen.append(n)
    return [
        {
            "index": n,
            "document_id": sources[n - 1].get("document_id"),
            "document_title": sources[n - 1].get("document_title") or "Document",
            "chunk_index": sources[n - 1].get("chunk_index"),
        }
        for n in seen
    ]


def sources_footer(cited: list[dict[str, Any]]) -> str:
    if not cited:
        return ""
    return "\n\nSources:\n" + "\n".join(f"[{c['index']}] {c['document_title']}" for c in cited)


__all__ = [
    "ASSISTANT_CAPS",
    "ChatResult",
    "GroundedPrompt",
    "KernelSession",
    "ModelUnavailable",
    "cited_sources",
    "kernel_session",
    "prepare_grounded_chat",
    "sources_footer",
    "split_history",
]
