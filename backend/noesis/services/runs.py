"""Background run manager: goal → plan → execute, with a live event stream.

``POST /v1/runs`` and conversation messages start runs here; the HTTP request
returns immediately with a ``run_id`` and the UI follows progress over
Server-Sent Events (``GET /v1/runs/{id}/events``).

Concurrency is bounded (``max_concurrent``, default 1) because the default
backend is a single local model on one GPU — on a laptop or a Jetson,
running two generations at once only makes both slower.

Run records live in memory (bounded); the durable audit trail is the
``task_executions`` table and the conversation's messages, both written by
:class:`AgentSvc` as each step finishes.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from noesis.kernel.kernel import set_acting
from noesis.logging import get_logger
from noesis.services.orchestration import Orchestration, RunScope
from noesis.types import ConversationStatus, Message, MessageRole, PageParams

if TYPE_CHECKING:
    import builtins
    from collections.abc import AsyncGenerator

    from noesis.core.ports import ConversationRepositoryPort, MessageRepositoryPort
    from noesis.services.kernel_services import AgentSvc, PlannerSvc

log = get_logger(__name__)

TERMINAL = {"succeeded", "needs_review", "failed", "cancelled"}


@dataclass(slots=True)
class RunRecord:
    run_id: UUID
    goal: str
    conversation_id: UUID | None = None
    user_id: str | None = None
    # How the caller authenticated: "session" or "api_key:<prefix>" (for the audit log).
    actor: str = "session"
    # Earlier turns supplied by an API client that keeps its own history
    # (the OpenAI-compatible endpoint); conversations use their stored messages.
    context: str | None = None
    status: str = "queued"  # queued | planning | running | succeeded | needs_review | failed | cancelled
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    events: list[dict[str, Any]] = field(default_factory=list)
    plan: dict[str, Any] | None = None
    outcome: dict[str, Any] | None = None
    error: str | None = None
    steps_total: int = 0
    steps_done: int = 0
    current_step: str | None = None
    task: asyncio.Task[None] | None = field(default=None, repr=False)
    _listeners: list[asyncio.Queue[dict[str, Any] | None]] = field(default_factory=list, repr=False)

    def summary(self) -> dict[str, Any]:
        outcome = self.outcome or {}
        return {
            "run_id": str(self.run_id),
            "goal": self.goal,
            "conversation_id": str(self.conversation_id) if self.conversation_id else None,
            "user_id": self.user_id,
            "status": self.status,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "steps_total": self.steps_total,
            "steps_done": self.steps_done,
            "current_step": self.current_step,
            "error": self.error,
            "tokens_in": outcome.get("tokens_in", 0),
            "tokens_out": outcome.get("tokens_out", 0),
            "duration_ms": outcome.get("duration_ms"),
            "decision": (outcome.get("verdict") or {}).get("decision"),
        }

    def detail(self) -> dict[str, Any]:
        data = self.summary()
        data["plan"] = self.plan
        data["outcome"] = self.outcome
        data["events"] = self.events[-200:]
        return data


class RunManager:
    """Owns background run tasks, their records and their event streams."""

    MAX_RECORDS = 200
    MAX_EVENTS = 500

    def __init__(
        self,
        *,
        planner: PlannerSvc,
        agents: AgentSvc,
        conversation_repo: ConversationRepositoryPort | None = None,
        message_repo: MessageRepositoryPort | None = None,
        max_concurrent: int = 1,
        run_timeout_s: float = 1800.0,
    ) -> None:
        self._planner = planner
        self._agents = agents
        self._conv_repo = conversation_repo
        self._msg_repo = message_repo
        self._sem = asyncio.Semaphore(max(1, max_concurrent))
        self._timeout_s = run_timeout_s
        self._records: OrderedDict[UUID, RunRecord] = OrderedDict()

    # -- queries -----------------------------------------------------------

    @property
    def llm_enabled(self) -> bool:
        return self._agents.llm_enabled

    def get(self, run_id: UUID) -> RunRecord | None:
        return self._records.get(run_id)

    def list(self, *, limit: int = 50, user_id: str | None = None, conversation_id: UUID | None = None) -> builtins.list[RunRecord]:
        rows = [
            r
            for r in reversed(self._records.values())
            if (user_id is None or r.user_id == user_id) and (conversation_id is None or r.conversation_id == conversation_id)
        ]
        return rows[:limit]

    def active(self) -> builtins.list[RunRecord]:
        return [r for r in self._records.values() if r.status not in TERMINAL]

    # -- lifecycle ---------------------------------------------------------

    async def start(
        self,
        goal: str,
        *,
        conversation_id: UUID | None = None,
        user_id: str | None = None,
        seed: int | None = None,
        context: str | None = None,
        actor: str = "session",
    ) -> RunRecord:
        record = RunRecord(run_id=uuid4(), goal=goal, conversation_id=conversation_id, user_id=user_id, context=context, actor=actor)
        self._records[record.run_id] = record
        while len(self._records) > self.MAX_RECORDS:
            oldest_id, oldest = next(iter(self._records.items()))
            if oldest.status not in TERMINAL:
                break
            self._records.pop(oldest_id)
        await self._publish(record, {"type": "queued", "run_id": str(record.run_id), "goal": goal})
        record.task = asyncio.create_task(self._run(record, seed), name=f"noesis-run-{record.run_id.hex[:8]}")
        return record

    async def cancel(self, run_id: UUID) -> bool:
        record = self._records.get(run_id)
        if record is None or record.status in TERMINAL or record.task is None:
            return False
        record.task.cancel()
        return True

    async def wait(self, run_id: UUID, timeout_s: float | None = None) -> RunRecord | None:
        record = self._records.get(run_id)
        if record is None or record.task is None:
            return record
        with contextlib.suppress(asyncio.CancelledError, TimeoutError):
            await asyncio.wait_for(asyncio.shield(record.task), timeout=timeout_s)
        return record

    async def shutdown(self) -> None:
        tasks = [r.task for r in self._records.values() if r.task is not None and not r.task.done()]
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(t, timeout=2)

    # -- event stream ------------------------------------------------------

    async def subscribe(self, run_id: UUID) -> AsyncGenerator[dict[str, Any], None]:
        """Replay past events, then stream live ones until the run ends."""
        record = self._records.get(run_id)
        if record is None:
            return
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        backlog = list(record.events)
        record._listeners.append(queue)
        try:
            for ev in backlog:
                yield ev
            if record.status in TERMINAL:
                return
            while True:
                live = await queue.get()
                if live is None:
                    return
                yield live
        finally:
            with contextlib.suppress(ValueError):
                record._listeners.remove(queue)

    async def _publish(self, record: RunRecord, event: dict[str, Any]) -> None:
        event = {**event, "ts": datetime.now(UTC).isoformat()}
        record.events.append(event)
        if len(record.events) > self.MAX_EVENTS:
            del record.events[: len(record.events) - self.MAX_EVENTS]
        record.updated_at = datetime.now(UTC)
        etype = event.get("type")
        if etype == "run_started":
            record.status = "running"
            record.plan = event.get("plan")
            record.steps_total = len((record.plan or {}).get("steps") or [])
        elif etype == "step_started":
            record.current_step = f"{event.get('agent_type')}: {event.get('description')}"
        elif etype == "step_finished":
            record.steps_done += 1
            record.current_step = None
        elif etype == "agent_started" and (event.get("stage") or {}).get("kind") == "stage":
            stage = event["stage"]
            record.current_step = f"{stage.get('agent')}: {stage.get('title')}"
        elif etype == "agent_finished" and (event.get("stage") or {}).get("kind") == "stage":
            record.current_step = None
        for q in list(record._listeners):
            q.put_nowait(event)

    def _close_listeners(self, record: RunRecord) -> None:
        for q in list(record._listeners):
            q.put_nowait(None)

    # -- the run itself ----------------------------------------------------

    async def _conversation_context(self, conversation_id: UUID | None) -> str | None:
        if conversation_id is None or self._msg_repo is None:
            return None
        try:
            page = await self._msg_repo.list_for_conversation(conversation_id, PageParams(cursor="", limit=40))
        except Exception:
            return None
        turns = [m for m in page.items if m.role in {MessageRole.USER.value, MessageRole.ASSISTANT.value}][-7:-1]
        if not turns:
            return None
        return "\n".join(f"{m.role}: {(m.content or '')[:600]}" for m in turns)

    async def _set_conversation_status(self, conversation_id: UUID | None, status: ConversationStatus, preview: str | None = None) -> None:
        if conversation_id is None or self._conv_repo is None:
            return
        try:
            conv = await self._conv_repo.get(conversation_id)
            if conv is None:
                return
            conv.metadata["status"] = status.value
            if preview:
                conv.metadata["preview"] = preview[:160]
            conv.updated_at = datetime.now(UTC)
            await self._conv_repo.update(conv)
        except Exception as exc:
            log.warning("runs.conversation_update_failed", error=str(exc)[:200])

    async def _run(self, record: RunRecord, seed: int | None) -> None:
        async def sink(event: dict[str, Any]) -> None:
            await self._publish(record, event)

        set_acting(user_id=record.user_id, actor=record.actor)
        try:
            async with self._sem:
                record.status = "planning"
                await self._publish(record, {"type": "planning", "run_id": str(record.run_id)})
                await self._set_conversation_status(record.conversation_id, ConversationStatus.ACTIVE)
                orch = Orchestration(record.run_id, sink)
                who: RunScope = {"run_id": record.run_id, "conversation_id": record.conversation_id, "user_id": record.user_id}
                context = await self._conversation_context(record.conversation_id) or record.context
                # Memory and RAG agents gather context for the planner.
                for gathered in (
                    await self._agents.recall_memories(orch, record.goal, **who),
                    await self._agents.ground_in_documents(orch, record.goal, **who),
                ):
                    if gathered:
                        context = f"{context}\n\n{gathered}" if context else gathered
                stage = await orch.begin("planner", "plan", "Break the goal into steps")
                try:
                    report = await self._planner.plan_async(record.goal, seed=seed, conversation_id=record.conversation_id, context=context)
                except BaseException:
                    await orch.end(stage, "failed", "Planning did not finish.")
                    raise
                route = " → ".join(st.assigned_agent.value for st in sorted(report.plan.steps, key=lambda st: st.index))
                await orch.end(stage, "done", f"{len(report.plan.steps)} step(s): {route}.")
                outcome = await asyncio.wait_for(
                    self._agents.execute(
                        report.plan,
                        conversation_id=record.conversation_id,
                        user_id=record.user_id,
                        run_id=record.run_id,
                        on_event=sink,
                        orchestration=orch,
                    ),
                    timeout=self._timeout_s,
                )
            record.outcome = outcome.to_dict()
            record.status = outcome.status
            conv_status = ConversationStatus.FAILED if outcome.status == "failed" else ConversationStatus.COMPLETED
            await self._set_conversation_status(record.conversation_id, conv_status, outcome.final_answer)
        except asyncio.CancelledError:
            record.status = "cancelled"
            record.error = "cancelled"
            await self._publish(record, {"type": "run_cancelled", "run_id": str(record.run_id)})
            await self._set_conversation_status(record.conversation_id, ConversationStatus.PAUSED)
        except Exception as exc:
            record.status = "failed"
            record.error = f"{type(exc).__name__}: {exc}"[:1000]
            log.warning("runs.failed", run_id=str(record.run_id), error=record.error)
            await self._publish(record, {"type": "run_failed", "run_id": str(record.run_id), "error": record.error})
            await self._set_conversation_status(record.conversation_id, ConversationStatus.FAILED)
            if record.conversation_id is not None and self._msg_repo is not None:
                with contextlib.suppress(Exception):
                    await self._msg_repo.create(
                        Message(
                            conversation_id=record.conversation_id,
                            role=MessageRole.ASSISTANT.value,
                            content=f"The run failed: {record.error}",
                            tool_calls=[],
                        )
                    )
        finally:
            record.updated_at = datetime.now(UTC)
            await self._publish(record, {"type": "status", "run_id": str(record.run_id), "status": record.status})
            self._close_listeners(record)


__all__ = ["TERMINAL", "RunManager", "RunRecord"]
