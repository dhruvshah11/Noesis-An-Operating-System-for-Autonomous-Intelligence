"""Saving and loading run state (the ``runs`` table).

The run manager keeps runs in memory while the API is up.  This module writes
each run to the database at its checkpoints and reads the recent ones back at
startup, so a finished run still shows its verdict after a restart and a run
that was in flight can be picked up again.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from noesis.database.models import RunRow
from noesis.database.sql import session_scope
from noesis.logging import get_logger

log = get_logger(__name__)

# The run_finished event repeats the whole outcome, which is stored separately.
_STRIPPED = {"run_finished": ("outcome",)}


def _slim(event: dict[str, Any]) -> dict[str, Any]:
    drop = _STRIPPED.get(str(event.get("type")))
    return {k: v for k, v in event.items() if k not in drop} if drop else event


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


async def save(fields: dict[str, Any], events: list[dict[str, Any]], outcome: dict[str, Any] | None) -> bool:
    """Insert or update one run.  Never raises: a run must not fail because it could not be saved."""
    try:
        async with session_scope() as s:
            row = await s.get(RunRow, fields["run_id"])
            if row is None:
                row = RunRow(
                    run_id=fields["run_id"],
                    created_at=fields["created_at"],
                    goal=fields["goal"],
                    status=fields["status"],
                    updated_at=fields["updated_at"],
                )
                s.add(row)
            for key in ("user_id", "conversation_id", "goal", "actor", "status", "context", "seed", "error", "resumes", "updated_at"):
                setattr(row, key, fields.get(key))
            row.events_json = json.dumps([_slim(e) for e in events], default=str)
            row.outcome_json = json.dumps(outcome, default=str) if outcome is not None else None
        return True
    except Exception as exc:
        log.warning("runs.save_failed", run_id=str(fields.get("run_id")), error=f"{type(exc).__name__}: {exc}"[:300])
        return False


async def load_recent(limit: int) -> list[dict[str, Any]]:
    """The most recent runs, oldest first, as plain dicts."""
    try:
        async with session_scope() as s:
            rows = list((await s.execute(select(RunRow).order_by(RunRow.created_at.desc()).limit(limit))).scalars())
    except Exception as exc:
        log.warning("runs.load_failed", error=f"{type(exc).__name__}: {exc}"[:300])
        return []
    out: list[dict[str, Any]] = []
    for row in reversed(rows):
        try:
            events = json.loads(row.events_json or "[]")
            outcome = json.loads(row.outcome_json) if row.outcome_json else None
        except ValueError:
            events, outcome = [], None
        out.append(
            {
                "run_id": row.run_id,
                "user_id": row.user_id,
                "conversation_id": row.conversation_id,
                "goal": row.goal,
                "actor": row.actor,
                "status": row.status,
                "context": row.context,
                "seed": row.seed,
                "error": row.error,
                "resumes": int(row.resumes or 0),
                "created_at": _aware(row.created_at),
                "updated_at": _aware(row.updated_at),
                "events": events if isinstance(events, list) else [],
                "outcome": outcome if isinstance(outcome, dict) else None,
            }
        )
    return out


__all__ = ["load_recent", "save"]
