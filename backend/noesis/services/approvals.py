"""Approval gates: a person decides before an agent takes a risky action.

The operator lists the actions that need approval (``APPROVAL_REQUIRED``), as
rules of the form ``syscall:target`` or ``syscall:target:operation`` with
``*`` wildcards, for example ``tool_invoke:web_fetch``, ``tool_invoke:shell``
or ``tool_invoke:files:delete``.  When an agent makes a matching kernel
syscall, the kernel pauses it here until the user the agent works for (or an
administrator) approves or denies it in the dashboard.  No answer within
``APPROVAL_TIMEOUT_S`` counts as a denial.

Requests live in memory: after a restart the interrupted step runs again and
asks again.
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from noesis.logging import get_logger
from noesis.services import audit

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    Listener = Callable[["Approval"], Awaitable[None]]

log = get_logger(__name__)
MAX_KEPT = 200


@dataclass(slots=True)
class Approval:
    id: str
    user_id: str
    actor: str
    run_id: str | None
    agent_id: str
    agent_type: str
    syscall: str
    target: str
    operation: str | None
    summary: str
    arguments: str
    status: str = "pending"  # pending | approved | denied | expired
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    decided_at: str | None = None
    decided_by: str | None = None
    expires_in_s: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_rules(raw: str | list[str] | None) -> list[tuple[str, str, str]]:
    """``"tool_invoke:files:delete, tool_invoke:shell"`` → [(syscall, target, operation), ...]."""
    items = raw.split(",") if isinstance(raw, str) else list(raw or [])
    rules: list[tuple[str, str, str]] = []
    for item in items:
        parts = [p.strip().lower() for p in str(item).split(":")]
        if not parts or not parts[0]:
            continue
        rules.append((parts[0], parts[1] if len(parts) > 1 and parts[1] else "*", parts[2] if len(parts) > 2 and parts[2] else "*"))
    return rules


def _describe(agent_type: str, syscall: str, target: str, operation: str | None) -> str:
    who = f"The {agent_type} agent"
    if syscall == "tool_invoke":
        return f"{who} wants to use the {target} tool" + (f" ({operation})" if operation else "") + "."
    if syscall == "memory_write":
        return f"{who} wants to store a long-term memory."
    return f"{who} wants to make the {syscall.replace('_', ' ')} call on {target}."


class ApprovalGate:
    """Holds the rules and the requests waiting for a decision."""

    def __init__(self, rules: list[tuple[str, str, str]], timeout_s: float = 300.0) -> None:
        self.rules = rules
        self.timeout_s = timeout_s
        self._waiting: dict[str, asyncio.Future[bool]] = {}
        self._items: dict[str, Approval] = {}
        self._listeners: list[Listener] = []

    @property
    def enabled(self) -> bool:
        return bool(self.rules)

    def describe_rules(self) -> list[str]:
        return [":".join(p for p in rule if p != "*") or rule[0] for rule in self.rules]

    def add_listener(self, listener: Listener) -> None:
        self._listeners.append(listener)

    def needs(self, syscall: str, target: str, operation: str | None) -> bool:
        op = (operation or "").lower()
        return any(
            fnmatch.fnmatchcase(syscall.lower(), s) and fnmatch.fnmatchcase(target.lower(), t) and (o == "*" or fnmatch.fnmatchcase(op, o))
            for s, t, o in self.rules
        )

    async def _notify(self, item: Approval) -> None:
        for listener in list(self._listeners):
            try:
                await listener(item)
            except Exception as exc:
                log.warning("approvals.listener_failed", error=f"{type(exc).__name__}: {exc}"[:200])

    async def check(
        self, *, state: dict[str, Any], agent_id: str, agent_type: str, run_id: str | None, syscall: str, target: str, payload: dict[str, Any]
    ) -> str | None:
        """Called by the kernel before a syscall runs.  Returns ``None`` to proceed, or why it may not."""
        raw_args = payload.get("args")
        args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
        operation = str(args.get("operation")) if args.get("operation") else None
        if not self.needs(syscall, target, operation):
            return None
        user_id = state.get("user_id")
        if not user_id:
            return f"{syscall} on {target} needs a person's approval, and this agent is not working for a signed-in user"
        item = Approval(
            id=uuid4().hex,
            user_id=str(user_id),
            actor=str(state.get("actor") or "session"),
            run_id=run_id,
            agent_id=agent_id,
            agent_type=agent_type,
            syscall=syscall,
            target=target,
            operation=operation,
            summary=_describe(agent_type, syscall, target, operation),
            arguments=json.dumps(args or {k: v for k, v in payload.items() if k != "content"}, default=str)[:600],
            expires_in_s=self.timeout_s,
        )
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._items[item.id] = item
        self._waiting[item.id] = future
        while len(self._items) > MAX_KEPT:
            oldest = next(iter(self._items))
            if self._items[oldest].status == "pending":
                break
            self._items.pop(oldest)
        await audit.record_event(
            kind="approval.requested", action=syscall, user_id=item.user_id, actor=item.actor, target=target, detail=item.summary
        )
        await self._notify(item)
        try:
            approved = await asyncio.wait_for(future, timeout=self.timeout_s)
        except TimeoutError:
            approved = False
            item.status = "expired"
            item.decided_at = datetime.now(UTC).isoformat()
            await audit.record_event(
                kind="approval.expired",
                action=syscall,
                user_id=item.user_id,
                actor=item.actor,
                target=target,
                outcome="denied",
                detail="nobody answered in time",
            )
            await self._notify(item)
        finally:
            self._waiting.pop(item.id, None)
        if approved:
            return None
        return f"{'nobody approved' if item.status == 'expired' else 'a person denied'} {syscall} on {target}"

    def get(self, approval_id: str) -> Approval | None:
        return self._items.get(approval_id)

    def listing(self, *, user_id: str | None, pending_only: bool = True) -> list[dict[str, Any]]:
        """Requests for one user (``None``: everyone's), newest first."""
        rows = [a for a in self._items.values() if (user_id is None or a.user_id == user_id) and (not pending_only or a.status == "pending")]
        return [a.to_dict() for a in reversed(rows)]

    async def decide(self, approval_id: str, *, approve: bool, decided_by: str) -> Approval | None:
        """Record a person's decision and release the waiting syscall.  ``None``: no such pending request."""
        item = self._items.get(approval_id)
        future = self._waiting.get(approval_id)
        if item is None or future is None or item.status != "pending" or future.done():
            return None
        item.status = "approved" if approve else "denied"
        item.decided_at = datetime.now(UTC).isoformat()
        item.decided_by = decided_by
        future.set_result(approve)
        await audit.record_event(
            kind=f"approval.{item.status}",
            action=item.syscall,
            user_id=item.user_id,
            actor="session",
            target=item.target,
            outcome="ok" if approve else "denied",
            detail=f"decided by {decided_by}",
        )
        await self._notify(item)
        return item


__all__ = ["Approval", "ApprovalGate", "parse_rules"]
