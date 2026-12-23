"""Planner + agent runtime.

``PlannerSvc`` turns a goal into an :class:`ExecutionPlan`; ``AgentSvc``
executes it.  Execution contract:

* Steps run in dependency (topological) order.
* Every step is spawned in the kernel with a capability table derived from
  the agent's ``required_capabilities`` plus the step's tool hints.  Model
  calls (``MODEL_CHAT``) and tool calls (``TOOL_INVOKE``) are syscalls checked
  against that table and recorded as trace spans.
* Agent code is synchronous and runs in a worker thread; persistence and
  syscalls happen on the API event loop.
* Each run (or conversation) gets its own workspace directory; file and test
  tools are confined to it.
* After the last step the runtime synthesizes a final answer, scores it with
  the critic and asks the executor for a sign-off / replan / reject verdict.

Without a configured model (``LLM_MODE=off`` or no kernel) the same pipeline
runs with the agents' deterministic heuristics, which keeps tests and the C3
determinism manifest reproducible.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import traceback
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from noesis.agents.core import (
    Agent,
    AgentRoster,
    AgentRunContext,
    CriticAgent,
    ExecutorAgent,
    JudgeAgent,
    MemoryAgent,
    OrchestratorAgent,
    PlannerAgent,
    PlannerReport,
    RAGAgent,
    SupervisorAgent,
    ToolAgent,
)
from noesis.agents.llm import KernelLLM, KernelSyscalls, KernelToolGateway, LLMUnavailable, clip
from noesis.agents.prompts import SYNTHESIS_SYSTEM
from noesis.kernel.capabilities import (
    Capability,
    CapabilityOp,
    CapabilityToken,
)
from noesis.logging import get_logger
from noesis.services.orchestration import Orchestration, RunScope
from noesis.tools import (
    FilesTool,
    GitTool,
    PythonSandboxTool,
    ShellTool,
    TestRunnerTool,
    ToolRegistry,
    WebFetchTool,
)
from noesis.types import (
    AcceptCriterion,
    AgentType,
    ExecutionPlan,
    Message,
    MessageRole,
    PlanStep,
    TaskExecution,
    TaskStatus,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from noesis.agents.llm import AgentLLM
    from noesis.core.di import Container
    from noesis.core.ports import (
        ConversationRepositoryPort,
        IdGenPort,
        MessageRepositoryPort,
        TaskExecutionRepositoryPort,
    )
    from noesis.kernel.kernel import AgentHandle, Kernel

    EventSink = Callable[[dict[str, Any]], Awaitable[None]]

log = get_logger(__name__)


def mint_token(
    *,
    subject: str = "",
    capabilities: tuple[Capability, ...] = (),
    ttl_s: int = 300,
    owner_agent_id: str = "",
    workspace_id: str | None = None,
) -> CapabilityToken:
    """Standalone token mint for kernel-less runs (tests, direct agent invoke)."""
    _ = (capabilities, ttl_s)
    return CapabilityToken(owner_agent_id=owner_agent_id or subject, workspace_id=workspace_id)


ALL_CAPABILITIES: tuple[Capability, ...] = tuple(Capability(op=op) for op in CapabilityOp)
# How an agent's task status reads as a stage of the run.
_STAGE_STATUS = {TaskStatus.SUCCESS: "done", TaskStatus.AWAITING_INPUT: "skipped", TaskStatus.FAILED: "failed", TaskStatus.SKIPPED: "skipped"}
MODEL_CAP = Capability(CapabilityOp.MODEL_INFERENCE, "*")

# ---------------------------------------------------------------------------
# Tool registries
# ---------------------------------------------------------------------------


def _settings_workspace_root() -> Path:
    from noesis.config import get_settings

    return Path(get_settings().workspace_root)


def build_tool_registry(workspace: Path) -> ToolRegistry:
    """Tools for one workspace.  Shell stays dry-run (no allowed commands)."""
    workspace.mkdir(parents=True, exist_ok=True)
    reg = ToolRegistry()
    reg.register(ShellTool(allowed_commands=()))
    reg.register(PythonSandboxTool())
    reg.register(FilesTool(workspace, operations=("read", "write", "list", "mkdir", "delete")))
    reg.register(WebFetchTool())
    reg.register(TestRunnerTool(workspace))
    if (workspace / ".git").exists():  # the conversation works on a cloned repository
        reg.register(GitTool(workspace))
    return reg


def _default_tool_registry(workspace: Path | None = None) -> ToolRegistry:
    root = workspace if workspace is not None else _settings_workspace_root() / "_shared"
    return build_tool_registry(root)


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class StepRunResult:
    step_id: UUID
    agent_type: str
    status: TaskStatus
    duration_ms: float
    result_preview: str
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    report: dict[str, Any] | None = None
    report_type: str | None = None
    error: str | None = None
    index: int = 0
    description: str = ""
    mode: str = "heuristic"
    llm_calls: int = 0
    tool_calls: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["step_id"] = str(self.step_id)
        d["status"] = TaskStatus(self.status).name
        d["status_code"] = int(self.status)
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StepRunResult:
        """Rebuild a result saved with :meth:`to_dict` (used when a run is resumed)."""
        fields = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        fields["step_id"] = UUID(str(data["step_id"]))
        code = data.get("status_code")
        fields["status"] = TaskStatus(code) if isinstance(code, int) else TaskStatus[str(data["status"])]
        return cls(**fields)


@dataclass(slots=True)
class RunOutcome:
    run_id: UUID
    plan: ExecutionPlan
    steps: list[StepRunResult]
    final_answer: str = ""
    verdict: dict[str, Any] = field(default_factory=dict)
    critic: dict[str, Any] = field(default_factory=dict)
    status: str = "succeeded"  # succeeded | needs_review | failed
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    duration_ms: float = 0.0
    workspace: str = ""
    files: list[str] = field(default_factory=list)
    llm_model: str | None = None
    # Which agent did what, in order (see ``noesis.services.orchestration``).
    orchestration: list[dict[str, Any]] = field(default_factory=list)
    # For a run on a git repository: the patch against HEAD and its summary.
    diff: str = ""
    diff_stat: dict[str, Any] = field(default_factory=dict)
    judge: dict[str, Any] = field(default_factory=dict)
    supervisor: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": str(self.run_id),
            "status": self.status,
            "goal": self.plan.goal,
            "plan": self.plan.model_dump(mode="json"),
            "steps": [s.to_dict() for s in self.steps],
            "final_answer": self.final_answer,
            "verdict": self.verdict,
            "critic": self.critic,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "cost_usd": round(self.cost_usd, 6),
            "duration_ms": round(self.duration_ms, 2),
            "workspace": self.workspace,
            "files": self.files,
            "llm_model": self.llm_model,
            "orchestration": self.orchestration,
            "diff": self.diff,
            "diff_stat": self.diff_stat,
            "judge": self.judge,
            "supervisor": self.supervisor,
        }


# ---------------------------------------------------------------------------
# Agent registry: every rostered AgentType runs.
# ---------------------------------------------------------------------------

_AGENT_REGISTRY: dict[str, type[Agent]] = {at.value: cls for at, cls in AgentRoster.registry().items()}


def _patch_summary(registry: ToolRegistry) -> str:
    stat = dict(getattr(registry.get("git"), "last_stat", {}) or {})
    if not stat.get("files_changed"):
        return "The repository is unchanged."
    return f"{stat['files_changed']} file(s) changed, {stat.get('insertions', 0)} insertion(s), {stat.get('deletions', 0)} deletion(s)."


def _recall_summary(report: dict[str, Any]) -> str:
    count = int(report.get("items_processed") or 0)
    if not count:
        return "Nothing relevant is remembered yet."
    return f"Recalled {count} relevant {'memory' if count == 1 else 'memories'}."


def _inventory_summary(report: dict[str, Any], run_files: list[str]) -> str:
    listing = next((str(c.get("stdout") or "") for c in report.get("call_log") or [] if c.get("ok")), "")
    total = len([ln for ln in listing.splitlines() if ln.strip()])
    return f"{total} file(s) in the workspace; this run wrote {len(run_files)}."


def _agent_for(step: PlanStep) -> Agent | None:
    cls = _AGENT_REGISTRY.get(step.assigned_agent.value)
    return cls() if cls is not None else None


def _report_text(report: dict[str, Any] | None) -> str:
    if not isinstance(report, dict):
        return ""
    for key in ("final_answer", "summary", "overall"):
        val = report.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _preview(step: PlanStep, report_type: str | None, report: dict[str, Any] | None) -> str:
    if report_type == "PlannerReport" and isinstance(report, dict):
        return f"plan: {len((report.get('plan') or {}).get('steps') or [])} steps for {(report.get('plan') or {}).get('goal', '')[:120]}"
    text = _report_text(report)
    label = (report_type or step.assigned_agent.value).removesuffix("Report").removesuffix("Patch").lower()
    if text:
        return f"{label}: {clip(text.replace(chr(10), ' '), 400)}"
    return f"{step.assigned_agent.value} step #{step.index + 1} complete"


# ---------------------------------------------------------------------------
# PlannerSvc
# ---------------------------------------------------------------------------


class PlannerSvc:
    """Goal → :class:`ExecutionPlan` via :class:`PlannerAgent`.

    With a kernel that has a chat port the planner asks the model for the
    decomposition; otherwise it uses the seeded deterministic planner.
    """

    def __init__(self, *, tools: ToolRegistry | None = None, seed: int = 1337, kernel: Kernel | None = None) -> None:
        self._planner = PlannerAgent()
        self._tools = tools or _default_tool_registry()
        self._default_seed = seed
        self._kernel = kernel

    def plan(
        self,
        goal: str,
        *,
        seed: int | None = None,
        conversation_id: UUID | None = None,
        llm: AgentLLM | None = None,
        context: str | None = None,
    ) -> PlannerReport:
        token = mint_token(subject=f"planner:{conversation_id or uuid4().hex[:8]}", capabilities=self._planner.required_capabilities)
        ctx = AgentRunContext(
            token=token,
            capabilities=tuple(self._planner.required_capabilities),
            tools=self._tools,
            workspace_id=str(conversation_id) if conversation_id else None,
            llm=llm,
        )
        state: dict[str, Any] = {
            "goal": goal,
            "seed": seed if seed is not None else self._default_seed,
            "conversation_id": str(conversation_id) if conversation_id else None,
        }
        if context:
            state["context"] = context
        out = self._planner.run(state, ctx)
        report_dict: dict[str, Any] | None = out.get("report") if isinstance(out, dict) else None
        if report_dict is None or out.get("report_type") != "PlannerReport":
            raise RuntimeError(f"PlannerAgent did not produce a PlannerReport: got {out.get('report_type')!r}")
        return PlannerReport.model_validate(report_dict)

    async def plan_async(
        self,
        goal: str,
        *,
        seed: int | None = None,
        conversation_id: UUID | None = None,
        context: str | None = None,
        use_llm: bool = True,
    ) -> PlannerReport:
        kernel = self._kernel
        if not use_llm or kernel is None or not kernel.has_chat_port:
            return await asyncio.to_thread(self.plan, goal, seed=seed, conversation_id=conversation_id, context=context)
        loop = asyncio.get_running_loop()
        caps = [*self._planner.required_capabilities, MODEL_CAP]
        handle = kernel.spawn_agent(agent_id=f"planner-{uuid4().hex[:8]}", agent_type=AgentType.PLANNER.value, capabilities=caps)
        try:
            llm = KernelLLM(kernel=kernel, handle=handle, loop=loop, model=kernel.chat_model or "")
            return await asyncio.to_thread(self.plan, goal, seed=seed, conversation_id=conversation_id, llm=llm, context=context)
        finally:
            kernel.release_agent(handle)


# ---------------------------------------------------------------------------
# AgentSvc — the agent runtime
# ---------------------------------------------------------------------------


class AgentSvc:
    """Execute an :class:`ExecutionPlan`; persist audit rows; produce a verdict."""

    def __init__(
        self,
        *,
        tools: ToolRegistry | None = None,
        task_exec_repo: TaskExecutionRepositoryPort,
        conversation_repo: ConversationRepositoryPort | None = None,
        message_repo: MessageRepositoryPort | None = None,
        id_gen: IdGenPort | None = None,
        kernel: Kernel | None = None,
        workspace_root: Path | str | None = None,
        llm_factory: Callable[[AgentType], AgentLLM | None] | None = None,
    ) -> None:
        self._tools = tools
        self._te_repo = task_exec_repo
        self._conv_repo = conversation_repo
        self._msg_repo = message_repo
        self._id_gen = id_gen
        self._kernel = kernel
        self._workspace_root = Path(workspace_root) if workspace_root is not None else None
        self._llm_factory = llm_factory

    # -- helpers -----------------------------------------------------------

    def _new_id(self) -> UUID:
        return self._id_gen.new() if self._id_gen is not None else uuid4()

    def workspace_for(self, key: str) -> Path:
        root = self._workspace_root or _settings_workspace_root()
        safe = "".join(ch for ch in key if ch.isalnum() or ch in "-_") or "default"
        return (root / safe).resolve()

    @property
    def llm_enabled(self) -> bool:
        if self._llm_factory is not None:
            return True
        return bool(self._kernel is not None and self._kernel.has_chat_port)

    @staticmethod
    def _topological_order(plan: ExecutionPlan) -> list[PlanStep]:
        """Kahn's algorithm — preserves step.index as tie-breaker."""
        indeg: dict[UUID, int] = {s.id: 0 for s in plan.steps}
        for s in plan.steps:
            for dep in s.dependencies:
                if dep in indeg:  # ignore stale deps
                    indeg[s.id] += 1
        ready: list[PlanStep] = sorted((s for s in plan.steps if indeg[s.id] == 0), key=lambda x: x.index)
        order: list[PlanStep] = []
        while ready:
            step = ready.pop(0)
            order.append(step)
            for other in sorted(plan.steps, key=lambda x: x.index):
                if step.id in other.dependencies:
                    indeg[other.id] -= 1
                    if indeg[other.id] == 0:
                        ready.append(other)
                        ready.sort(key=lambda x: x.index)
        if len(order) != len(plan.steps):
            raise ValueError(f"Plan has circular dependencies: ordered {len(order)}/{len(plan.steps)} steps")
        return order

    @staticmethod
    def _required_caps(step: PlanStep) -> tuple[Capability, ...]:
        required: list[Capability] = []
        agent = _agent_for(step)
        if agent is not None:
            required.extend(agent.required_capabilities)
        hints = list(step.tool_hints or [])
        if step.assigned_agent == AgentType.CODING:
            hints += ["files", "test_runner"]
        for tool in dict.fromkeys(hints):
            required.append(Capability(CapabilityOp.TOOL_INVOKE, tool))
        if not required:
            required.append(Capability(CapabilityOp.TOOL_INVOKE, "__noop__"))
        return tuple(required)

    def _cost(self, tokens_in: int, tokens_out: int, model: str | None) -> float:
        if not model or self._kernel is None:
            return 0.0
        for profile in self._kernel._router._profiles:
            if profile.model_id == model:
                return tokens_in / 1000 * profile.input_cost_per_1k + tokens_out / 1000 * profile.output_cost_per_1k
        return 0.0

    def _state_for(
        self, plan: ExecutionPlan, step: PlanStep, run_id: UUID, conversation_id: UUID | None, prior: dict[UUID, StepRunResult], *, has_llm: bool
    ) -> dict[str, Any]:
        prior_reports = [
            {
                "step_id": str(r.step_id),
                "agent_type": r.agent_type,
                "status": r.status.value,
                "status_name": TaskStatus(r.status).name,
                "report": r.report,
                "preview": r.result_preview,
            }
            for r in prior.values()
        ]
        state: dict[str, Any] = {
            "goal": plan.goal,
            "plan_id": str(plan.id),
            "run_id": str(run_id),
            "step_id": str(step.id),
            "step_description": step.description,
            "step_index": step.index,
            "conversation_id": str(conversation_id) if conversation_id else None,
            "seed": int.from_bytes(step.id.bytes[:4], "big"),
            "rag_query": step.rag_query,
            "tool_hints": list(step.tool_hints or []),
            "prior_steps": prior_reports,
        }
        combined = "\n\n".join(f"[{r.agent_type}] {_report_text(r.report) or r.result_preview}" for r in prior.values() if r.result_preview)
        at = step.assigned_agent
        if at == AgentType.RESEARCH:
            state["query"] = step.description if has_llm else (step.rag_query or plan.goal)
            state.setdefault("seed_urls", [])
        elif at in (AgentType.RAG, AgentType.MEMORY):
            state["query"] = step.rag_query or step.description
        elif at == AgentType.REFLECTION:
            state["answer"] = combined
            state["citations"] = any(r.report_type == "ResearchReport" and (r.report or {}).get("sources") for r in prior.values())
            state["tool_calls"] = [
                {"result": {"exit_code": c.get("exit_code", 0 if c.get("ok") else 1)}}
                for r in prior.values()
                for c in r.tool_calls
                if c.get("tool") != "test_runner"
            ]
            state["tokens_prompt"] = sum(r.tokens_in for r in prior.values())
            state["tokens_completion"] = sum(r.tokens_out for r in prior.values())
            state["cost_usd"] = sum(r.cost_usd for r in prior.values())
        elif at == AgentType.JUDGE:
            state["prompt"] = plan.goal
            state["candidates"] = [
                {"id": str(r.step_id)[:8], "text": _report_text(r.report) or r.result_preview} for r in prior.values() if r.result_preview
            ]
        elif at == AgentType.CRITIC:
            state["draft"] = combined
        elif at == AgentType.PLANNER:
            state["goal"] = step.description if len(step.description) >= 5 else plan.goal
        return state

    # -- execution primitives (sync, run in a worker thread) --------------

    def run_step(
        self,
        plan: ExecutionPlan,
        step: PlanStep,
        *,
        run_id: UUID,
        conversation_id: UUID | None,
        prior_results: dict[UUID, StepRunResult],
        llm: AgentLLM | None = None,
        tools: Any = None,
        token: CapabilityToken | None = None,
        syscalls: KernelSyscalls | None = None,
        changes: str | None = None,
    ) -> StepRunResult:
        started = time.perf_counter()
        agent = _agent_for(step)
        caps = self._required_caps(step)
        tool_access = tools if tools is not None else (self._tools or _default_tool_registry())
        ctx = AgentRunContext(
            token=token or mint_token(subject=f"step:{step.id.hex[:8]}", capabilities=caps),
            capabilities=caps,
            tools=tool_access,
            request_id=run_id.hex,
            workspace_id=str(conversation_id) if conversation_id else None,
            llm=llm,
            syscalls=syscalls,
        )
        state = self._state_for(plan, step, run_id, conversation_id, prior_results, has_llm=llm is not None)
        if changes:
            state["changes"] = changes
        status = TaskStatus.RUNNING
        report: dict[str, Any] | None = None
        report_type: str | None = None
        error: str | None = None
        try:
            if agent is None:
                status = TaskStatus.AWAITING_INPUT
                preview = f"AgentType.{step.assigned_agent.value.upper()} has no implementation; step '{step.description}' skipped."
            elif step.assigned_agent == AgentType.CODING and llm is None:
                status = TaskStatus.AWAITING_INPUT
                preview = "coding: code generation needs a language model (set LLM_MODE and run Ollama or configure a provider)."
            else:
                out = agent.run(state, ctx)
                status_value = out.get("status") if isinstance(out, dict) else None
                status = TaskStatus(status_value) if isinstance(status_value, int) else TaskStatus.SUCCESS
                report = out.get("report") if isinstance(out, dict) else None
                report_type = out.get("report_type") if isinstance(out, dict) else None
                preview = _preview(step, report_type, report)
                if isinstance(out, dict) and out.get("llm_fallback_reason"):
                    error = f"model fallback: {out['llm_fallback_reason']}"
        except Exception as exc:
            status = TaskStatus.FAILED
            error = f"{type(exc).__name__}: {exc}\n{traceback.format_exc(limit=2)}"
            preview = error[:300]
        usage = getattr(llm, "usage", None)
        tokens_in = int(getattr(usage, "tokens_in", 0) or 0)
        tokens_out = int(getattr(usage, "tokens_out", 0) or 0)
        return StepRunResult(
            step_id=step.id,
            agent_type=step.assigned_agent.value,
            status=status,
            duration_ms=(time.perf_counter() - started) * 1000.0,
            result_preview=preview,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=self._cost(tokens_in, tokens_out, getattr(llm, "model", None)),
            report=report,
            report_type=report_type,
            error=error,
            index=step.index,
            description=step.description,
            mode=str((report or {}).get("mode") or ("llm" if usage is not None and usage.calls else "heuristic")),
            llm_calls=int(getattr(usage, "calls", 0) or 0),
            tool_calls=list(getattr(tool_access, "calls", []) or []),
        )

    # -- async orchestration ----------------------------------------------

    def _spawn(self, agent_type: str, label: str, run_id: UUID, caps: tuple[Capability, ...], conversation_id: UUID | None) -> AgentHandle | None:
        if self._kernel is None:
            return None
        return self._kernel.spawn_agent(
            agent_id=f"{agent_type}-{label}",
            agent_type=agent_type,
            run_id=run_id,
            capabilities=[*caps, MODEL_CAP],
            workspace_id=str(conversation_id) if conversation_id else None,
        )

    def _llm_for(self, agent_type: AgentType, handle: AgentHandle | None, loop: asyncio.AbstractEventLoop) -> AgentLLM | None:
        if self._llm_factory is not None:
            return self._llm_factory(agent_type)
        if self._kernel is not None and handle is not None and self._kernel.has_chat_port:
            return KernelLLM(kernel=self._kernel, handle=handle, loop=loop, model=self._kernel.chat_model or "")
        return None

    async def _emit(self, sink: EventSink | None, event: dict[str, Any]) -> None:
        if sink is None:
            return
        try:
            await sink(event)
        except Exception as exc:  # a broken listener must never break a run
            log.warning("runtime.event_sink_failed", error=str(exc)[:200])

    async def _persist_step(
        self, plan: ExecutionPlan, step: PlanStep, result: StepRunResult, run_id: UUID, conversation_id: UUID | None, user_id: str | None
    ) -> None:
        te = TaskExecution(
            id=self._new_id(),
            conversation_id=str(conversation_id) if conversation_id else None,
            run_id=str(run_id),
            plan_step_id=str(step.id),
            agent_type=step.assigned_agent.value,
            description=step.description,
            status=result.status.value,
            input_tokens=result.tokens_in,
            output_tokens=result.tokens_out,
            cost_usd=result.cost_usd,
            duration_ms=result.duration_ms,
            error=result.error,
            result_preview=result.result_preview,
            metadata={
                "step_index": step.index,
                "dependencies": [str(d) for d in step.dependencies],
                "report_type": result.report_type,
                "report": result.report,
                "mode": result.mode,
                "llm_calls": result.llm_calls,
                "tool_calls": result.tool_calls[:50],
                "user_id": user_id,
                "goal": plan.goal,
            },
        )
        try:
            await self._te_repo.create(te)
        except Exception as exc:
            log.warning("runtime.persist_step_failed", run_id=str(run_id), error=str(exc)[:200])
        try:
            from noesis.api.routes.v1_m3 import record_request, record_tool_trace

            record_request(
                duration_ms=int(result.duration_ms),
                tokens_prompt=result.tokens_in,
                tokens_completion=result.tokens_out,
                cost_usd=result.cost_usd,
                error=result.status == TaskStatus.FAILED,
            )
            for call in result.tool_calls:
                record_tool_trace(tool_name=str(call.get("tool")), duration_ms=int(call.get("ms") or 0), error=not call.get("ok", False))
        except Exception:  # metrics must never break a run
            pass
        if conversation_id is not None and self._msg_repo is not None and result.report_type:
            msg = Message(
                id=self._new_id(),
                conversation_id=conversation_id,
                role=MessageRole.TOOL.value,
                name=step.assigned_agent.value,
                content=f"[{result.report_type}] {result.result_preview}",
                tool_calls=[],
                prompt_tokens=result.tokens_in,
                completion_tokens=result.tokens_out,
                latency_ms=round(result.duration_ms, 2),
            )
            with contextlib.suppress(Exception):
                await self._msg_repo.create(msg)

    def _synthesize_heuristic(self, plan: ExecutionPlan, results: list[StepRunResult], files: list[str]) -> str:
        lines = [f"## Result: {plan.goal}", ""]
        for r in results:
            mark = {TaskStatus.SUCCESS: "done", TaskStatus.FAILED: "failed", TaskStatus.AWAITING_INPUT: "needs input"}.get(
                r.status, r.status.name.lower()
            )
            lines.append(f"- **{r.agent_type}** ({mark}): {r.result_preview}")
        if files:
            lines += ["", "Files written: " + ", ".join(files)]
        return "\n".join(lines)

    def _synthesize_llm(self, plan: ExecutionPlan, results: list[StepRunResult], files: list[str], llm: AgentLLM) -> str:
        blocks = []
        for r in results:
            text = _report_text(r.report) or r.result_preview
            blocks.append(f"### {r.agent_type} — {TaskStatus(r.status).name}\n{clip(text, 2500)}")
        prompt = f"Goal: {plan.goal}\n\nStep results:\n" + "\n\n".join(blocks)
        if files:
            prompt += "\n\nFiles written in this run: " + ", ".join(files)
        call = llm.complete(clip(prompt, 12000), system=SYNTHESIS_SYSTEM, max_tokens=1500)
        if not call.content.strip():
            raise LLMUnavailable("empty synthesis")
        return call.content.strip()

    @staticmethod
    def _acceptance(answer: str, results: list[StepRunResult], critic: dict[str, Any]) -> list[AcceptCriterion]:
        """Run-level acceptance criteria the executor signs off against."""
        failed = [r for r in results if r.status == TaskStatus.FAILED]
        waiting = [r for r in results if r.status == TaskStatus.AWAITING_INPUT]
        quality = float(critic.get("overall_quality") or 0.0)
        criteria = [
            AcceptCriterion(id="no_failed_steps", description=f"{len(failed)} step(s) failed", severity="high", met=not failed),
            AcceptCriterion(
                id="no_steps_awaiting_input",
                description=f"{len(waiting)} step(s) could not run and need input",
                severity="high",
                met=not waiting,
            ),
            AcceptCriterion(id="critic_quality", description=f"critic overall_quality={quality:.2f} >= 0.5", severity="high", met=quality >= 0.5),
            AcceptCriterion(
                id="answer_present", description="final answer is non-trivial (>= 40 chars)", severity="medium", met=len(answer.strip()) >= 40
            ),
        ]
        reflections = [r.report for r in results if r.report_type == "ReflectionReport" and isinstance(r.report, dict)]
        if reflections:
            conf = float(reflections[-1].get("confidence") or 0.0)
            criteria.append(
                AcceptCriterion(
                    id="reflection_confidence", description=f"reflection confidence={conf:.2f} >= 0.6", severity="medium", met=conf >= 0.6
                )
            )
        return criteria

    def _write_candidates(self, plan: ExecutionPlan, results: list[StepRunResult], files: list[str], llm: AgentLLM | None) -> list[dict[str, str]]:
        """Candidate final answers: the model's (when there is a model) and a digest of the step results."""
        candidates: list[dict[str, str]] = []
        if llm is not None:
            try:
                written = self._synthesize_llm(plan, results, files, llm)
                if written.strip():
                    candidates.append({"id": "model", "text": written})
            except LLMUnavailable as exc:
                log.warning("runtime.synthesis_fallback", error=str(exc)[:200])
        candidates.append({"id": "digest", "text": self._synthesize_heuristic(plan, results, files)})
        return candidates

    def _review_ctx(self, llm: AgentLLM | None) -> AgentRunContext:
        return AgentRunContext(token=mint_token(subject="finisher"), capabilities=ALL_CAPABILITIES, tools=self._tools or ToolRegistry(), llm=llm)

    def _criticize(self, answer: str, plan: ExecutionPlan, llm: AgentLLM | None) -> dict[str, Any]:
        out = CriticAgent().run({"draft": answer, "goal": plan.goal}, self._review_ctx(llm))
        return dict(out.get("report") or {})

    def _sign_off(
        self, answer: str, plan: ExecutionPlan, results: list[StepRunResult], critic: dict[str, Any], llm: AgentLLM | None
    ) -> dict[str, Any]:
        status_by_id = {r.step_id: r.status for r in results}
        judged = plan.model_copy(deep=True)
        for st in judged.steps:
            st.status = status_by_id.get(st.id, TaskStatus.SKIPPED)
        state = {"final_answer": answer, "plan": judged, "accept_criteria": self._acceptance(answer, results, critic)}
        return dict(ExecutorAgent().run(state, self._review_ctx(llm)).get("report") or {})

    def _finish(
        self, plan: ExecutionPlan, results: list[StepRunResult], files: list[str], llm: AgentLLM | None
    ) -> tuple[str, dict[str, Any], dict[str, Any]]:
        """Synthesis → critic → executor verdict in one go (kept for direct callers)."""
        answer = self._write_candidates(plan, results, files, llm)[0]["text"]
        critic = self._criticize(answer, plan, llm)
        return answer, critic, self._sign_off(answer, plan, results, critic, llm)

    # -- orchestration stages ----------------------------------------------

    async def _support(
        self,
        orch: Orchestration,
        agent: Agent,
        phase: str,
        title: str,
        state: dict[str, Any],
        *,
        run_id: UUID,
        conversation_id: UUID | None,
        user_id: str | None,
        registry: ToolRegistry | None = None,
        summarize: Callable[[dict[str, Any]], str] | None = None,
    ) -> dict[str, Any]:
        """Run one supporting agent as its own kernel agent and record what it did.

        Returns the agent's report (empty when it failed).  These agents work
        without the model: retrieval, bookkeeping and rule-based checks.
        """
        stage = await orch.begin(agent.agent_type.value, phase, title)
        loop = asyncio.get_running_loop()
        caps = tuple(agent.required_capabilities)
        handle = self._spawn(agent.agent_type.value, f"{stage.id}-{run_id.hex[:8]}", run_id, caps, conversation_id)
        tools: Any = registry or self._tools or ToolRegistry()
        syscalls: KernelSyscalls | None = None
        if handle is not None and self._kernel is not None:
            self._kernel.bind_context(handle, tools=registry, user_id=user_id)
            syscalls = KernelSyscalls(kernel=self._kernel, handle=handle, loop=loop)
            if registry is not None:
                tools = KernelToolGateway(registry=registry, kernel=self._kernel, handle=handle, loop=loop)
        ctx = AgentRunContext(
            token=mint_token(subject=f"{agent.name}:{run_id.hex[:8]}", capabilities=caps),
            capabilities=caps,
            tools=tools,
            request_id=run_id.hex,
            workspace_id=str(conversation_id) if conversation_id else None,
            syscalls=syscalls,
        )
        try:
            out = await asyncio.to_thread(agent.run, state, ctx)
        except Exception as exc:
            await orch.end(stage, "failed", f"{type(exc).__name__}: {exc}")
            return {}
        finally:
            if handle is not None and self._kernel is not None:
                self._kernel.release_agent(handle)
        report = dict(out.get("report") or {}) if isinstance(out, dict) else {}
        code = out.get("status") if isinstance(out, dict) else None
        status = _STAGE_STATUS.get(TaskStatus(code) if isinstance(code, int) else TaskStatus.SUCCESS, "done")
        await orch.end(stage, status, summarize(report) if summarize else str(report.get("summary") or ""))
        return report

    async def recall_memories(self, orch: Orchestration, goal: str, *, run_id: UUID, conversation_id: UUID | None, user_id: str | None) -> str | None:
        """Memory agent: what Noesis already knows that bears on this goal (context for the planner)."""
        if self._kernel is None or not user_id:
            return None
        report = await self._support(
            orch,
            MemoryAgent(),
            "context",
            "Recall what is already known",
            {"goal": goal, "query": goal, "operation": "recall"},
            run_id=run_id,
            conversation_id=conversation_id,
            user_id=user_id,
            summarize=_recall_summary,
        )
        return f"Relevant memories:\n{report['summary']}" if report.get("items_processed") else None

    async def ground_in_documents(
        self, orch: Orchestration, goal: str, *, run_id: UUID, conversation_id: UUID | None, user_id: str | None
    ) -> str | None:
        """RAG agent: which of the user's documents bear on this goal (a hint for the planner, not the passages)."""
        if self._kernel is None or not user_id:
            return None

        def summarize(report: dict[str, Any]) -> str:
            sources = report.get("cited_sources") or []
            if not report.get("chunks"):
                return "No uploaded document matches this goal."
            return f"{len(report['chunks'])} passage(s) look relevant, from: {', '.join(str(x) for x in sources[:4])}."

        report = await self._support(
            orch,
            RAGAgent(),
            "context",
            "Check the user's documents",
            {"goal": goal, "query": goal, "k": 3},
            run_id=run_id,
            conversation_id=conversation_id,
            user_id=user_id,
            summarize=summarize,
        )
        sources = [str(x) for x in report.get("cited_sources") or []]
        if not sources:
            return None
        return f"The user's uploaded documents that may be relevant: {', '.join(sources[:4])}. Use the RAG agent for questions about them."

    async def _stage_with_model(
        self,
        orch: Orchestration,
        agent_type: AgentType,
        phase: str,
        title: str,
        work: Callable[[AgentLLM | None], Any],
        *,
        run_id: UUID,
        conversation_id: UUID | None,
        user_id: str | None,
        caps: tuple[Capability, ...],
        llms: list[AgentLLM],
    ) -> tuple[Any, Any]:
        """Run ``work`` as a kernel agent of ``agent_type`` with model access; returns (stage, result)."""
        stage = await orch.begin(agent_type.value, phase, title)
        handle = self._spawn(agent_type.value, f"{stage.id}-{run_id.hex[:8]}", run_id, caps, conversation_id)
        if handle is not None and self._kernel is not None:
            self._kernel.bind_context(handle, user_id=user_id)
        llm = self._llm_for(agent_type, handle, asyncio.get_running_loop())
        if llm is not None and all(llm is not seen for seen in llms):
            llms.append(llm)
        try:
            return stage, await asyncio.to_thread(work, llm)
        except Exception as exc:
            await orch.end(stage, "failed", f"{type(exc).__name__}: {exc}")
            raise
        finally:
            if handle is not None and self._kernel is not None:
                self._kernel.release_agent(handle)

    async def execute(
        self,
        plan: ExecutionPlan,
        *,
        conversation_id: UUID | None = None,
        user_id: str | None = None,
        run_id: UUID | None = None,
        on_event: EventSink | None = None,
        orchestration: Orchestration | None = None,
        completed: list[StepRunResult] | None = None,
    ) -> RunOutcome:
        """Dispatch the plan, run every step, then write, judge, critique and sign off the answer.

        Every part is done by one of the twelve agent types and recorded as a
        stage of ``orchestration`` (created here when the caller has none).
        ``completed`` holds the results of steps that finished before a
        restart: those steps are not run again.
        """
        loop = asyncio.get_running_loop()
        started = time.perf_counter()
        run_id = run_id or self._new_id()
        workspace = self.workspace_for(str(conversation_id) if conversation_id else run_id.hex)
        registry = self._tools or build_tool_registry(workspace)
        orch = orchestration or Orchestration(run_id, on_event)
        who: RunScope = {"run_id": run_id, "conversation_id": conversation_id, "user_id": user_id}
        by_id = {str(st.id): st for st in plan.steps}
        already = {r.step_id: r for r in completed or [] if str(r.step_id) in by_id}
        if completed is None:
            await self._emit(on_event, {"type": "run_started", "run_id": str(run_id), "plan": plan.model_dump(mode="json"), "llm": self.llm_enabled})
            # Orchestrator: turn the plan's dependencies into the order the steps run in.
            dispatch = await self._support(orch, OrchestratorAgent(), "plan", "Dispatch the plan to the specialists", {"plan": plan}, **who)
        else:
            # Resuming: the plan was dispatched before the restart; work out the same order again.
            dispatch = dict(OrchestratorAgent._dispatch_plan({}, plan).get("report") or {})
            left = len(plan.steps) - len(already)
            note = await orch.begin(AgentType.SUPERVISOR.value, "work", "Pick the run up after a restart")
            await orch.end(note, "done", f"{len(already)} of {len(plan.steps)} step(s) were already finished; continuing with the remaining {left}.")
        order = [by_id[i] for i in dispatch.get("order") or [] if i in by_id]
        if len(order) != len(plan.steps):
            order = self._topological_order(plan)  # raises on circular dependencies
        results: dict[UUID, StepRunResult] = {}
        ordered: list[StepRunResult] = []
        for step in order:
            if step.id in already:  # finished before the restart
                results[step.id] = already[step.id]
                ordered.append(already[step.id])
                continue
            caps = self._required_caps(step)
            phase = "review" if step.assigned_agent == AgentType.REFLECTION else "work"
            stage = await orch.begin(step.assigned_agent.value, phase, step.description, kind="step", step_id=str(step.id))
            handle = self._spawn(step.assigned_agent.value, step.id.hex[:8], run_id, caps, conversation_id)
            tools: Any = registry
            syscalls: KernelSyscalls | None = None
            if handle is not None and self._kernel is not None:
                self._kernel.bind_context(handle, tools=registry, user_id=user_id)
                tools = KernelToolGateway(registry=registry, kernel=self._kernel, handle=handle, loop=loop)
                syscalls = KernelSyscalls(kernel=self._kernel, handle=handle, loop=loop)
            llm = self._llm_for(step.assigned_agent, handle, loop)
            await self._emit(
                on_event,
                {
                    "type": "step_started",
                    "run_id": str(run_id),
                    "step_id": str(step.id),
                    "index": step.index,
                    "agent_type": step.assigned_agent.value,
                    "description": step.description,
                },
            )
            changes: str | None = None
            if step.assigned_agent == AgentType.REFLECTION and "git" in registry.names:
                # The reviewer gets the real diff of the repository, not just the other agents' summaries.
                shown = await asyncio.to_thread(registry.invoke, "git", {"operation": "diff"})
                changes = shown.stdout if shown.success else None
            try:
                result = await asyncio.to_thread(
                    self.run_step,
                    plan,
                    step,
                    run_id=run_id,
                    conversation_id=conversation_id,
                    prior_results=results,
                    llm=llm,
                    tools=tools,
                    syscalls=syscalls,
                    changes=changes,
                )
            finally:
                if handle is not None and self._kernel is not None:
                    self._kernel.release_agent(handle)
            await self._persist_step(plan, step, result, run_id, conversation_id, user_id)
            results[step.id] = result
            ordered.append(result)
            # The stage is closed first: step_finished is a checkpoint, and what is saved there must include it.
            await orch.end(stage, _STAGE_STATUS.get(result.status, "done"), result.result_preview, {"mode": result.mode})
            await self._emit(on_event, {"type": "step_finished", "run_id": str(run_id), "step": result.to_dict()})
        # Tool agent: take stock of the workspace through the files tool.
        run_files = sorted({f for r in ordered for f in ((r.report or {}).get("files_written") or [])})
        files: list[str] = []
        if "files" in registry.names:
            inventory = await self._support(
                orch,
                ToolAgent(),
                "review",
                "Take stock of the workspace",
                {"calls": [{"name": "files", "args": {"operation": "tree", "path": "."}}], "capture_output": True},
                registry=registry,
                summarize=lambda r: _inventory_summary(r, run_files),
                **who,
            )
            listing = next((str(c.get("stdout") or "") for c in inventory.get("call_log") or [] if c.get("ok")), "")
            files = [ln for ln in listing.splitlines() if ln.strip()]
        diff, diff_stat = "", {}
        if "git" in registry.names:
            # Tool agent again: what this run changed in the repository, as a patch.
            patch = await self._support(
                orch,
                ToolAgent(),
                "review",
                "Collect the changes as a patch",
                {"calls": [{"name": "git", "args": {"operation": "diff"}}], "capture_output": True},
                registry=registry,
                summarize=lambda r: _patch_summary(registry),
                **who,
            )
            diff = next((str(c.get("stdout") or "") for c in patch.get("call_log") or [] if c.get("ok")), "")
            diff_stat = dict(getattr(registry.get("git"), "last_stat", {}) or {})
        # Only files this run wrote go into the answer; the workspace may hold
        # files from earlier turns of the same conversation.
        llms: list[AgentLLM] = []
        final_cap = (Capability(CapabilityOp.SEND_MESSAGE, "final_answer"),)
        stage, candidates = await self._stage_with_model(
            orch,
            AgentType.EXECUTOR,
            "review",
            "Write the final answer",
            lambda llm: self._write_candidates(plan, ordered, run_files, llm),
            caps=final_cap,
            llms=llms,
            **who,
        )
        written_by_model = candidates[0]["id"] == "model"
        await orch.end(
            stage, "done", "Wrote the answer with the model." if written_by_model else "No model answer; assembled the answer from the step results."
        )
        # Judge: keep the answer that agrees with what the run actually did.
        failed_steps = [r.description for r in ordered if r.status == TaskStatus.FAILED]
        judge = await self._support(
            orch,
            JudgeAgent(),
            "review",
            "Check the answer against what was done",
            {
                "prompt": plan.goal,
                "candidates": candidates,
                "evidence": {"files_written": run_files, "failed_steps": failed_steps, "preferred": "model"},
            },
            **who,
        )
        answer = next((c["text"] for c in candidates if c["id"] == judge.get("winner_id")), candidates[0]["text"])
        stage, critic = await self._stage_with_model(
            orch,
            AgentType.CRITIC,
            "review",
            "Score the answer",
            lambda llm: self._criticize(answer, plan, llm),
            caps=tuple(CriticAgent.required_capabilities),
            llms=llms,
            **who,
        )
        await orch.end(stage, "done", f"Overall quality {float(critic.get('overall_quality') or 0.0):.2f}.")
        stage, verdict = await self._stage_with_model(
            orch,
            AgentType.EXECUTOR,
            "close",
            "Decide whether to sign off",
            lambda llm: self._sign_off(answer, plan, ordered, critic, llm),
            caps=final_cap,
            llms=llms,
            **who,
        )
        await orch.end(stage, "done", f"Verdict: {verdict.get('decision') or 'none'}.")
        fin_llm = llms[0] if llms else None
        decision = str(verdict.get("decision") or "")
        status = {"signoff": "succeeded", "replan": "needs_review"}.get(decision, "failed")
        usages = [getattr(llm, "usage", None) for llm in llms]
        tokens_in = sum(r.tokens_in for r in ordered) + sum(int(getattr(u, "tokens_in", 0) or 0) for u in usages)
        tokens_out = sum(r.tokens_out for r in ordered) + sum(int(getattr(u, "tokens_out", 0) or 0) for u in usages)
        outcome = RunOutcome(
            run_id=run_id,
            plan=plan,
            steps=ordered,
            final_answer=answer,
            verdict=verdict,
            critic=critic,
            status=status,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=self._cost(tokens_in, tokens_out, getattr(fin_llm, "model", None)),
            duration_ms=(time.perf_counter() - started) * 1000.0,
            workspace=str(workspace) if self._tools is None else "",
            files=files,
            llm_model=getattr(fin_llm, "model", None) or None,
            diff=diff,
            diff_stat=diff_stat,
        )
        if conversation_id is not None and self._msg_repo is not None:
            msg = Message(
                id=self._new_id(),
                conversation_id=conversation_id,
                role=MessageRole.ASSISTANT.value,
                content=answer,
                tool_calls=[],
                prompt_tokens=tokens_in,
                completion_tokens=tokens_out,
                latency_ms=round(outcome.duration_ms, 2),
            )
            with contextlib.suppress(Exception):
                await self._msg_repo.create(msg)
        await self._remember(orch, outcome, **who)
        # Supervisor: an account of the whole run.
        outcome.supervisor = await self._support(
            orch,
            SupervisorAgent(),
            "close",
            "Report on the run",
            {"goal": plan.goal, "step_results": [r.to_dict() for r in ordered], "agents_spawned": len(orch.stages) + 1},
            **who,
        )
        outcome.judge = judge
        outcome.orchestration = orch.to_list()
        await self._emit(on_event, {"type": "run_finished", "run_id": str(run_id), "outcome": outcome.to_dict()})
        return outcome

    async def _remember(self, orch: Orchestration, outcome: RunOutcome, *, run_id: UUID, conversation_id: UUID | None, user_id: str | None) -> None:
        """Memory agent: keep an episodic memory of the finished run for later recall."""
        if self._kernel is None or not user_id or self._kernel._services.get("knowledge") is None:
            return
        from noesis.kernel.kernel import SysCall

        stage = await orch.begin(AgentType.MEMORY.value, "close", "Remember this run")
        content = f"Goal: {outcome.plan.goal}\nOutcome ({outcome.status}): {clip(outcome.final_answer, 1200)}"
        if outcome.files:
            content += f"\nFiles: {', '.join(outcome.files[:20])}"
        payload = {
            "content": content,
            "memory_type": "episodic",
            "importance": 0.7 if outcome.status == "succeeded" else 0.4,
            "summary": f"{outcome.status}: {outcome.plan.goal[:180]}",
            "metadata": {"source": "run"},
            "zone": "episodic",
        }
        handle = self._spawn(
            AgentType.MEMORY.value, f"{stage.id}-{run_id.hex[:8]}", run_id, tuple(MemoryAgent.required_capabilities), conversation_id
        )
        try:
            if handle is None:
                raise RuntimeError("no kernel agent")
            self._kernel.bind_context(handle, user_id=user_id)
            res = await self._kernel.syscall(handle, SysCall.MEMORY_WRITE, payload)
            if not res.success:
                raise RuntimeError(res.error or "memory write refused")
            await orch.end(stage, "done", "Stored an episodic memory of this run.")
        except Exception as exc:
            log.warning("runtime.remember_failed", error=str(exc)[:200])
            await orch.end(stage, "failed", f"Could not store the memory: {exc}")
        finally:
            if handle is not None:
                self._kernel.release_agent(handle)

    async def run_plan_async(
        self,
        plan: ExecutionPlan,
        *,
        conversation_id: UUID | None = None,
        user_id: str | None = None,
    ) -> tuple[UUID, list[StepRunResult]]:
        outcome = await self.execute(plan, conversation_id=conversation_id, user_id=user_id)
        return outcome.run_id, outcome.steps

    def run_plan(
        self,
        plan: ExecutionPlan,
        *,
        conversation_id: UUID | None = None,
        user_id: str | None = None,
    ) -> tuple[UUID, list[StepRunResult]]:
        """Synchronous entry point (scripts, tests). Not for use inside an event loop."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            outcome = asyncio.run(self.execute(plan, conversation_id=conversation_id, user_id=user_id))
            return outcome.run_id, outcome.steps
        raise RuntimeError("AgentSvc.run_plan() called inside an event loop; await run_plan_async() instead")


# ---------------------------------------------------------------------------
# Helper: build default service pair with tools + repos from DI Container
# ---------------------------------------------------------------------------


async def build_services_from_container(container: Container) -> tuple[PlannerSvc, AgentSvc]:
    """Construct PlannerSvc + AgentSvc from a DI Container."""
    from noesis.core import ports
    from noesis.kernel import Kernel

    te_repo = await container.get(ports.TaskExecutionRepositoryPort)
    conv_repo = await container.get(ports.ConversationRepositoryPort)
    msg_repo = await container.get(ports.MessageRepositoryPort)
    try:
        id_gen = await container.get(ports.IdGenPort)
    except Exception:
        id_gen = None
    try:
        kernel = await container.get(Kernel)
    except Exception:
        kernel = None
    return PlannerSvc(kernel=kernel), AgentSvc(
        task_exec_repo=te_repo,
        conversation_repo=conv_repo,
        message_repo=msg_repo,
        id_gen=id_gen,
        kernel=kernel,
    )


__all__ = [
    "ALL_CAPABILITIES",
    "AgentSvc",
    "PlannerSvc",
    "RunOutcome",
    "StepRunResult",
    "_default_tool_registry",
    "build_services_from_container",
    "build_tool_registry",
    "mint_token",
]
