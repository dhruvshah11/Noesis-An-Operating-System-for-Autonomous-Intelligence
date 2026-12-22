"""Permanent, tamper-evident audit log.

Every kernel syscall (model call, tool call, document search, memory access),
allowed or denied, becomes one row of ``audit_log``, together with who acted:
the user, and whether through a dashboard session or a particular API key.
API-key lifecycle events and requests refused for a missing scope are logged
too.

Rows form a hash chain.  Each row stores ``prev_hash`` (the hash of the row
before it) and ``hash``, the SHA-256 of ``prev_hash`` plus the row's own
fields, including its sequence number.  ``verify`` walks the chain and reports
the first row that was edited, removed or inserted.

What this does and does not give you: someone who edits or deletes a past row
is detected.  Someone with write access to the database who rewrites the whole
chain from some point onward, or cuts off its tail, is not, unless the head
hash was recorded somewhere else first.  ``verify`` returns the head hash and
entry count for exactly that purpose.

Writes are batched by one background task so a syscall never waits for the
database.  The chain assumes that single writer, which is how Noesis is
deployed (one API process).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from noesis.database.models import AuditEntry
from noesis.database.sql import session_scope
from noesis.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

log = get_logger(__name__)

GENESIS_HASH = "0" * 64
FLUSH_INTERVAL_S = 0.5
MAX_PENDING = 50_000
OUTCOMES = ("ok", "denied", "error")
_HASHED_FIELDS = ("seq", "ts", "user_id", "actor", "kind", "agent_id", "action", "target", "outcome", "latency_ms", "detail", "trace_id")


def _clip(value: Any, limit: int) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _ts_text(ts: datetime) -> str:
    """One canonical spelling of a timestamp, whatever the database hands back."""
    aware = ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)
    return aware.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@dataclass(slots=True)
class AuditRecord:
    """An event waiting to be written (no sequence number or hash yet)."""

    kind: str
    action: str
    outcome: str = "ok"
    user_id: str | None = None
    actor: str = "system"
    agent_id: str | None = None
    target: str | None = None
    latency_ms: float | None = None
    detail: str | None = None
    trace_id: str | None = None
    ts: datetime = field(default_factory=lambda: datetime.now(UTC))


def entry_hash(prev_hash: str, fields: dict[str, Any]) -> str:
    """Hash of one entry: the previous hash plus the entry's canonical JSON."""
    canonical = {k: fields.get(k) for k in _HASHED_FIELDS}
    if isinstance(canonical["ts"], datetime):
        canonical["ts"] = _ts_text(canonical["ts"])
    if canonical["latency_ms"] is not None:
        canonical["latency_ms"] = f"{float(canonical['latency_ms']):.3f}"
    body = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(f"{prev_hash}\n{body}".encode()).hexdigest()


def _row_fields(row: AuditEntry) -> dict[str, Any]:
    return {k: getattr(row, k) for k in _HASHED_FIELDS}


def _public(row: AuditEntry) -> dict[str, Any]:
    return {**_row_fields(row), "ts": _ts_text(row.ts), "prev_hash": row.prev_hash, "hash": row.hash}


class AuditLog:
    """Collects events and appends them to the chain in order."""

    def __init__(self) -> None:
        self._pending: list[AuditRecord] = []
        self._flush_lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self.dropped = 0

    # ------------------------------------------------------------ intake

    def submit(self, record: AuditRecord) -> None:
        """Queue an event.  Never blocks and never raises."""
        if len(self._pending) >= MAX_PENDING:  # the database has been unreachable for a long time
            self.dropped += 1
            return
        self._pending.append(record)

    def submit_span(self, span: dict[str, Any]) -> None:
        """Kernel audit sink: one syscall span."""
        outcome = "denied" if span.get("denied") else ("ok" if span.get("success") else "error")
        self.submit(
            AuditRecord(
                kind="syscall",
                action=str(span.get("syscall") or "unknown")[:64],
                outcome=outcome,
                user_id=_clip(span.get("user_id"), 64),
                actor=_clip(span.get("actor"), 64) or "session",
                agent_id=_clip(span.get("agent_id"), 128),
                target=_clip(span.get("target"), 255),
                latency_ms=float(span["latency_ms"]) if span.get("latency_ms") is not None else None,
                detail=_clip(span.get("error"), 500),
                trace_id=_clip(span.get("trace_id"), 64),
            )
        )

    # ------------------------------------------------------------ writing

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="audit-log-writer")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await self.flush()

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(FLUSH_INTERVAL_S)
            if self._pending:
                await self.flush()

    async def flush(self) -> int:
        """Write everything queued so far; returns how many entries were added."""
        async with self._flush_lock:
            batch, self._pending = self._pending, []
            if not batch:
                return 0
            try:
                async with session_scope() as s:
                    head = (await s.execute(select(AuditEntry.seq, AuditEntry.hash).order_by(AuditEntry.seq.desc()).limit(1))).first()
                    seq, prev = (int(head[0]), str(head[1])) if head else (0, GENESIS_HASH)
                    for record in batch:
                        seq += 1
                        fields = {**asdict(record), "seq": seq}
                        fields["outcome"] = record.outcome if record.outcome in OUTCOMES else "error"
                        fields["latency_ms"] = round(record.latency_ms, 3) if record.latency_ms is not None else None
                        digest = entry_hash(prev, fields)
                        s.add(AuditEntry(**fields, prev_hash=prev, hash=digest))
                        prev = digest
            except Exception as exc:
                # Keep the events and try again on the next tick.
                self._pending = batch + self._pending
                log.warning("audit.flush_failed", error=f"{type(exc).__name__}: {exc}"[:300], pending=len(self._pending))
                return 0
            return len(batch)


# ---------------------------------------------------------------------------
# Process-wide instance (one per running API)
# ---------------------------------------------------------------------------

_active: AuditLog | None = None


async def start() -> AuditLog:
    """Create and start the writer for this process (called from the app lifespan)."""
    global _active
    _active = AuditLog()
    await _active.start()
    return _active


async def stop() -> None:
    global _active
    current, _active = _active, None
    if current is not None:
        await current.stop()


def active() -> AuditLog | None:
    return _active


async def record_event(
    *,
    kind: str,
    action: str,
    user_id: str | None = None,
    actor: str = "session",
    target: str | None = None,
    outcome: str = "ok",
    detail: str | None = None,
) -> None:
    """Log something that is not a kernel syscall (key created, request refused, ...)."""
    if _active is not None:
        _active.submit(
            AuditRecord(
                kind=kind[:48],
                action=action[:64],
                outcome=outcome,
                user_id=user_id,
                actor=actor[:64],
                target=_clip(target, 255),
                detail=_clip(detail, 500),
            )
        )


async def flush() -> None:
    if _active is not None:
        await _active.flush()


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


async def list_entries(
    *,
    user_id: str | None,
    limit: int = 100,
    before_seq: int | None = None,
    outcome: str | None = None,
    kind: str | None = None,
    actor: str | None = None,
) -> list[dict[str, Any]]:
    """Newest entries first.  ``user_id=None`` means every user's entries."""
    await flush()
    stmt = select(AuditEntry).order_by(AuditEntry.seq.desc()).limit(max(1, min(limit, 1000)))
    if user_id is not None:
        stmt = stmt.where(AuditEntry.user_id == user_id)
    if before_seq is not None:
        stmt = stmt.where(AuditEntry.seq < before_seq)
    if outcome:
        stmt = stmt.where(AuditEntry.outcome == outcome)
    if kind:
        stmt = stmt.where(AuditEntry.kind == kind)
    if actor:
        stmt = stmt.where(AuditEntry.actor == actor)
    async with session_scope() as s:
        return [_public(r) for r in (await s.execute(stmt)).scalars()]


async def summary(*, user_id: str | None) -> dict[str, int]:
    """Entry counts by outcome."""
    from sqlalchemy import func

    await flush()
    stmt = select(AuditEntry.outcome, func.count()).group_by(AuditEntry.outcome)
    if user_id is not None:
        stmt = stmt.where(AuditEntry.user_id == user_id)
    async with session_scope() as s:
        counts = {str(o): int(n) for o, n in (await s.execute(stmt)).all()}
    return {"total": sum(counts.values()), **{o: counts.get(o, 0) for o in OUTCOMES}}


async def verify(*, chunk: int = 2000) -> dict[str, Any]:
    """Walk the whole chain and report whether it is intact."""
    await flush()
    checked = 0
    first_seq: int | None = None
    last_seq = 0
    prev_hash: str | None = None
    problem: dict[str, Any] | None = None
    async with session_scope() as s:
        while problem is None:
            rows = list((await s.execute(select(AuditEntry).where(AuditEntry.seq > last_seq).order_by(AuditEntry.seq).limit(chunk))).scalars())
            if not rows:
                break
            for row in rows:
                if first_seq is None:
                    first_seq = row.seq
                    if row.seq == 1 and row.prev_hash != GENESIS_HASH:
                        problem = {"seq": row.seq, "reason": "the first entry does not start the chain"}
                        break
                elif row.seq != last_seq + 1:
                    problem = {"seq": last_seq + 1, "reason": f"entries {last_seq + 1} to {row.seq - 1} are missing"}
                    break
                elif row.prev_hash != prev_hash:
                    problem = {"seq": row.seq, "reason": "this entry does not link to the one before it"}
                    break
                if entry_hash(row.prev_hash, _row_fields(row)) != row.hash:
                    problem = {"seq": row.seq, "reason": "this entry was changed after it was written"}
                    break
                prev_hash, last_seq = row.hash, row.seq
                checked += 1
    return {
        "ok": problem is None,
        "entries_checked": checked,
        "first_seq": first_seq,
        "last_seq": last_seq or None,
        "head_hash": prev_hash,
        "broken_at": problem["seq"] if problem else None,
        "reason": problem["reason"] if problem else None,
        "verified_at": _ts_text(datetime.now(UTC)),
    }


async def export_jsonl(*, user_id: str | None, chunk: int = 1000) -> AsyncIterator[str]:
    """Every entry, oldest first, one JSON object per line."""
    await flush()
    last_seq = 0
    while True:
        stmt = select(AuditEntry).where(AuditEntry.seq > last_seq).order_by(AuditEntry.seq).limit(chunk)
        if user_id is not None:
            stmt = stmt.where(AuditEntry.user_id == user_id)
        async with session_scope() as s:
            rows = [_public(r) for r in (await s.execute(stmt)).scalars()]
        if not rows:
            return
        for row in rows:
            yield json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
        last_seq = int(rows[-1]["seq"])


__all__ = [
    "GENESIS_HASH",
    "AuditLog",
    "AuditRecord",
    "active",
    "entry_hash",
    "export_jsonl",
    "flush",
    "list_entries",
    "record_event",
    "start",
    "stop",
    "summary",
    "verify",
]
