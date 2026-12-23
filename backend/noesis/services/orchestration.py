"""The record of which agent did what in a run, in order.

A run is carried out by twelve kinds of agent.  Each piece of work one of
them does is a *stage*: it has an agent, a phase of the run, a title, and,
once finished, a status and a one-line summary of what actually happened.
Stages are announced as ``agent_started`` / ``agent_finished`` events while
the run is live (the dashboard draws them) and kept on the outcome so a
finished run can be shown the same way.
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, TypedDict
from uuid import UUID  # noqa: TC003 - needed at runtime by the TypedDict below

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    EventSink = Callable[[dict[str, Any]], Awaitable[None]]


class RunScope(TypedDict):
    """Whose run this is; passed to every stage."""

    run_id: UUID
    conversation_id: UUID | None
    user_id: str | None


# The phases of a run, in order.
PHASES = ("context", "plan", "work", "review", "close")
# Every agent type that takes part in a run.
ROSTER = ("orchestrator", "memory", "rag", "planner", "research", "coding", "tool", "reflection", "judge", "critic", "executor", "supervisor")


@dataclass(slots=True)
class Stage:
    id: str
    agent: str
    phase: str
    title: str
    kind: str = "stage"  # "stage" (orchestration work) or "step" (a step of the plan)
    status: str = "running"  # running | done | skipped | failed
    summary: str = ""
    duration_ms: float = 0.0
    step_id: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    _started: float = field(default_factory=time.perf_counter, repr=False)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("_started", None)
        d["duration_ms"] = round(self.duration_ms, 2)
        return d


class Orchestration:
    """Collects the stages of one run and announces them to listeners."""

    def __init__(self, run_id: UUID, sink: EventSink | None = None, *, prior: list[dict[str, Any]] | None = None) -> None:
        self.run_id = run_id
        self._sink = sink
        self.stages: list[Stage] = []
        # Stages that finished before a restart (a resumed run continues the same record).
        known = {"id", "agent", "phase", "title", "kind", "status", "summary", "duration_ms", "step_id", "detail"}
        for item in prior or []:
            if item.get("status") in {"done", "skipped", "failed"}:
                self.stages.append(Stage(**{k: v for k, v in item.items() if k in known}))

    async def _emit(self, kind: str, stage: Stage) -> None:
        if self._sink is None:
            return
        try:
            await self._sink({"type": kind, "run_id": str(self.run_id), "stage": stage.to_dict()})
        except Exception:  # a broken listener must never break a run
            return

    async def begin(self, agent: str, phase: str, title: str, *, kind: str = "stage", step_id: str | None = None) -> Stage:
        stage = Stage(id=f"s{len(self.stages) + 1}", agent=agent, phase=phase, title=title, kind=kind, step_id=step_id)
        self.stages.append(stage)
        await self._emit("agent_started", stage)
        return stage

    async def end(self, stage: Stage, status: str, summary: str, detail: dict[str, Any] | None = None) -> None:
        stage.status = status
        stage.summary = " ".join(summary.split())[:400]
        stage.duration_ms = (time.perf_counter() - stage._started) * 1000.0
        if detail:
            stage.detail = detail
        await self._emit("agent_finished", stage)

    def agents_used(self) -> list[str]:
        """Agent types that did something in this run, in roster order."""
        seen = {s.agent for s in self.stages if s.status != "skipped"}
        return [a for a in ROSTER if a in seen]

    def to_list(self) -> list[dict[str, Any]]:
        return [s.to_dict() for s in self.stages]


__all__ = ["PHASES", "ROSTER", "Orchestration", "RunScope", "Stage"]
