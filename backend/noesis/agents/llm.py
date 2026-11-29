"""Agent-side bridge to the language model and to kernel-gated tools.

Agents are synchronous (``dict`` state in, ``dict`` state out) and run in a
worker thread so a slow model call never blocks the API event loop.  Every
model call and every tool call made through these bridges is issued as a
kernel syscall on the *main* event loop, which means:

* the kernel checks the step's capability table before anything runs,
* each call is recorded as a span (visible at ``/v1/kernel/traces``),
* the provider's HTTP client stays bound to a single event loop.

When no model is configured (``LLM_MODE=off``, provider unreachable, unit
tests) ``ctx.llm`` is ``None`` and agents use their deterministic heuristics.
"""

from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from noesis.kernel.capabilities import CapabilityOp, PermissionDenied
from noesis.llm.parse import extract_structured_candidate
from noesis.logging import get_logger
from noesis.tools import ToolResult

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from noesis.kernel.capabilities import Capability, CapabilityToken
    from noesis.kernel.kernel import AgentHandle, Kernel
    from noesis.tools import ToolRegistry

log = get_logger(__name__)

# Upper bound on a single bridged call.  Local 7B models on a Jetson can take
# well over a minute for a long completion; anything beyond this is treated as
# a failure so a run can never hang forever.
DEFAULT_CALL_TIMEOUT_S = 600.0


class LLMUnavailable(RuntimeError):
    """Raised when a model call fails; agents catch it and fall back."""


@dataclass(slots=True)
class LLMCall:
    """One completed model call."""

    content: str
    tokens_in: int = 0
    tokens_out: int = 0
    latency_ms: float = 0.0
    model: str = ""


@dataclass(slots=True)
class UsageMeter:
    """Thread-safe running total of model usage for one agent step."""

    calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    latency_ms: float = 0.0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add(self, call: LLMCall) -> None:
        with self._lock:
            self.calls += 1
            self.tokens_in += call.tokens_in
            self.tokens_out += call.tokens_out
            self.latency_ms += call.latency_ms


class AgentLLM(Protocol):
    """What an agent needs from a language model."""

    model: str
    usage: UsageMeter

    def complete(
        self,
        prompt: str,
        *,
        system: str | None = None,
        json_mode: bool = False,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> LLMCall:
        """Return the completion or raise :class:`LLMUnavailable`."""
        ...


def _run_on_loop(loop: asyncio.AbstractEventLoop, coro: Any, timeout_s: float) -> Any:
    """Run ``coro`` on ``loop`` from a worker thread and wait for the result."""
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:  # pragma: no cover - programming error guard
        coro.close()
        raise RuntimeError("bridge called from the event loop thread; run the agent via asyncio.to_thread")
    fut = asyncio.run_coroutine_threadsafe(coro, loop)
    return fut.result(timeout=timeout_s)


class KernelLLM:
    """Model access for one agent step, issued as ``MODEL_CHAT`` syscalls."""

    def __init__(
        self,
        *,
        kernel: Kernel,
        handle: AgentHandle,
        loop: asyncio.AbstractEventLoop,
        model: str = "",
        timeout_s: float = DEFAULT_CALL_TIMEOUT_S,
    ) -> None:
        self._kernel = kernel
        self._handle = handle
        self._loop = loop
        self._timeout_s = timeout_s
        self.model = model
        self.usage = UsageMeter()

    def complete(
        self,
        prompt: str,
        *,
        system: str | None = None,
        json_mode: bool = False,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> LLMCall:
        from noesis.kernel.kernel import SysCall

        payload: dict[str, Any] = {
            "messages": [{"role": "user", "content": prompt}],
            "system_prompt": system,
            "json_mode": json_mode,
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if temperature is not None:
            payload["temperature"] = temperature
        try:
            res = _run_on_loop(self._loop, self._kernel.syscall(self._handle, SysCall.MODEL_CHAT, payload), self._timeout_s)
        except Exception as exc:  # timeout, loop closed, ...
            raise LLMUnavailable(f"{type(exc).__name__}: {exc}") from exc
        if not res.success:
            raise LLMUnavailable(res.error or "model call failed")
        body = res.payload or {}
        usage = body.get("usage") or {}
        call = LLMCall(
            content=str(body.get("content") or ""),
            tokens_in=int(usage.get("prompt_tokens") or 0),
            tokens_out=int(usage.get("completion_tokens") or 0),
            latency_ms=float(body.get("latency_ms") or res.latency_ms or 0.0),
            model=str(body.get("model") or self.model),
        )
        self.usage.add(call)
        return call


class ScriptedLLM:
    """Deterministic stand-in used by tests and offline demos.

    ``responder`` receives ``(system, prompt)`` and returns the completion
    text; it may raise :class:`LLMUnavailable` to simulate an outage.
    """

    def __init__(self, responder: Any, *, model: str = "scripted") -> None:
        self._responder = responder
        self.model = model
        self.usage = UsageMeter()
        self.prompts: list[tuple[str | None, str]] = []

    def complete(
        self,
        prompt: str,
        *,
        system: str | None = None,
        json_mode: bool = False,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> LLMCall:
        _ = (json_mode, max_tokens, temperature)
        self.prompts.append((system, prompt))
        text = self._responder(system or "", prompt)
        call = LLMCall(content=str(text), tokens_in=max(1, len(prompt) // 4), tokens_out=max(1, len(str(text)) // 4), model=self.model)
        self.usage.add(call)
        return call


class KernelToolGateway:
    """Drop-in for :class:`ToolRegistry` that routes calls through ``TOOL_INVOKE``.

    Agents keep calling ``ctx.tools.invoke(name, args, token=..., capabilities=...)``;
    the gateway forwards to the kernel so the call is capability-checked against
    the step's capability table and appears in the trace log.
    """

    def __init__(self, *, registry: ToolRegistry, kernel: Kernel, handle: AgentHandle, loop: asyncio.AbstractEventLoop) -> None:
        self._registry = registry
        self._kernel = kernel
        self._handle = handle
        self._loop = loop
        self.calls: list[dict[str, Any]] = []

    @property
    def names(self) -> list[str]:
        return self._registry.names

    def manifest(self) -> list[dict[str, Any]]:
        return self._registry.manifest()

    def get(self, name: str) -> Any:
        return self._registry.get(name)

    def invoke(
        self,
        name: str,
        args: Mapping[str, Any],
        *,
        token: CapabilityToken | None = None,
        capabilities: Iterable[Capability] | None = None,
    ) -> ToolResult:
        from noesis.kernel.kernel import SysCall

        _ = capabilities  # the kernel's capability table is authoritative
        res = _run_on_loop(
            self._loop,
            self._kernel.syscall(self._handle, SysCall.TOOL_INVOKE, {"tool": name, "args": dict(args)}),
            DEFAULT_CALL_TIMEOUT_S,
        )
        entry: dict[str, Any] = {"tool": name, "operation": args.get("operation"), "path": args.get("path"), "ms": round(res.latency_ms, 1)}
        if res.denied:
            entry.update(ok=False, denied=True)
            self.calls.append(entry)
            raise PermissionDenied(
                token_id=token.id if token is not None else self._kernel_token_id(),
                op=CapabilityOp.TOOL_INVOKE,
                target=name,
                details=res.error or "denied by kernel",
            )
        if not res.success:
            result = ToolResult(success=False, exit_code=-1, stderr=res.error or "tool call failed")
        else:
            raw = (res.payload or {}).get("result")
            result = raw if isinstance(raw, ToolResult) else ToolResult(success=True, stdout=json.dumps(raw, default=str))
        entry.update(ok=result.success, exit_code=result.exit_code)
        self.calls.append(entry)
        return result

    def _kernel_token_id(self) -> Any:
        from uuid import uuid4

        return uuid4()


class KernelSyscalls:
    """Synchronous access to knowledge/memory syscalls for one agent step."""

    def __init__(self, *, kernel: Kernel, handle: AgentHandle, loop: asyncio.AbstractEventLoop) -> None:
        self._kernel = kernel
        self._handle = handle
        self._loop = loop

    def _call(self, call: Any, payload: dict[str, Any]) -> dict[str, Any]:
        res = _run_on_loop(self._loop, self._kernel.syscall(self._handle, call, payload), DEFAULT_CALL_TIMEOUT_S)
        if res.denied:
            raise PermissionDenied(token_id=self._kernel_token(), op=CapabilityOp.ADMIN, target=str(call), details=res.error or "denied")
        if not res.success:
            raise LLMUnavailable(res.error or f"{call} failed")
        return res.payload or {}

    @staticmethod
    def _kernel_token() -> Any:
        from uuid import uuid4

        return uuid4()

    def rag_search(self, query: str, k: int = 5) -> list[dict[str, Any]]:
        from noesis.kernel.kernel import SysCall

        return list(self._call(SysCall.RAG_SEARCH, {"query": query, "k": k, "namespace": "workspace:user"}).get("hits") or [])

    def memory_search(self, query: str, k: int = 5, types: list[str] | None = None) -> list[dict[str, Any]]:
        from noesis.kernel.kernel import SysCall

        return list(self._call(SysCall.MEMORY_SEARCH, {"query": query, "k": k, "types": types, "zone": "semantic"}).get("hits") or [])

    def memory_store(self, content: str, *, memory_type: str = "semantic", importance: float = 0.5) -> dict[str, Any]:
        from noesis.kernel.kernel import SysCall

        payload = {"content": content, "memory_type": memory_type, "importance": importance, "zone": "semantic"}
        return dict(self._call(SysCall.MEMORY_WRITE, payload).get("memory") or {})


# ---------------------------------------------------------------------------
# Output parsing helpers
# ---------------------------------------------------------------------------


def parse_json(text: str) -> Any:
    """Best-effort JSON extraction from model output; ``None`` if impossible."""
    candidate = extract_structured_candidate(text or "")
    for attempt in (candidate, (text or "").strip()):
        if not attempt:
            continue
        try:
            return json.loads(attempt)
        except (ValueError, TypeError):
            continue
    # Last resort: trim to the outermost braces.
    start, end = candidate.find("{"), candidate.rfind("}")
    if 0 <= start < end:
        try:
            return json.loads(candidate[start : end + 1])
        except (ValueError, TypeError):
            return None
    return None


def complete_json(llm: AgentLLM, prompt: str, *, system: str, max_tokens: int | None = None, retries: int = 1) -> Any:
    """Ask for JSON; re-ask once with the parse failure if the output is not JSON."""
    call = llm.complete(prompt, system=system, json_mode=True, max_tokens=max_tokens)
    data = parse_json(call.content)
    attempt = 0
    while data is None and attempt < retries:
        attempt += 1
        repair = (
            f"{prompt}\n\nYour previous reply was not valid JSON:\n{call.content[:1500]}\n\n"
            "Reply again with ONLY the JSON object, no prose and no code fences."
        )
        call = llm.complete(repair, system=system, json_mode=True, max_tokens=max_tokens)
        data = parse_json(call.content)
    if data is None:
        raise LLMUnavailable("model did not return valid JSON")
    return data


def clip(text: str, limit: int) -> str:
    """Trim long context blocks so prompts stay inside small context windows."""
    text = text or ""
    return text if len(text) <= limit else text[: limit - 20] + "\n…[truncated]"


__all__ = [
    "DEFAULT_CALL_TIMEOUT_S",
    "AgentLLM",
    "KernelLLM",
    "KernelSyscalls",
    "KernelToolGateway",
    "LLMCall",
    "LLMUnavailable",
    "ScriptedLLM",
    "UsageMeter",
    "clip",
    "complete_json",
    "parse_json",
]
