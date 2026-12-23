"""Personal API keys: long-lived credentials for scripts, SDKs and tools.

A key looks like ``nsk_`` followed by 43 URL-safe characters (256 random
bits).  The secret is shown once, at creation; the database keeps only its
SHA-256, which is enough because the secret is random and long (unlike a
password, it cannot be guessed, so a slow hash adds nothing).

A key acts as its owner, limited to the scopes it was created with (see
``SCOPES``).  Keys cannot create or revoke keys: that needs a signed-in
session, so a leaked key cannot mint replacements.  A key may also carry an
expiry date after which it stops working.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from noesis.database.models import ApiKey as ORMApiKey
from noesis.database.sql import session_scope

if TYPE_CHECKING:
    from uuid import UUID

KEY_PREFIX = "nsk_"
MAX_KEYS_PER_USER = 20
MAX_EXPIRY_DAYS = 3650
_TOUCH_INTERVAL = timedelta(minutes=1)

# What a key may do.  The first five are enforced twice: at the route, and by
# the kernel, because the per-request agent that serves the key is spawned
# with only the capabilities its scopes map to (``assistant.capabilities_for``).
SCOPES: dict[str, str] = {
    "documents:read": "Search and list your documents",
    "memory:read": "Recall your long-term memories",
    "memory:write": "Store new long-term memories",
    "chat": "Ask the model (the noesis-chat model and the ask tool)",
    "runs": "Start agent runs and read their results; the agents work with your full data",
    "api": "Full access to the REST API as you, including everything above",
}
FULL_ACCESS = "api"
ALL_SCOPES: frozenset[str] = frozenset(SCOPES)


def normalize_scopes(scopes: list[str] | None) -> frozenset[str]:
    """Validate requested scopes; ``None`` or an empty list means full access."""
    if not scopes:
        return frozenset({FULL_ACCESS})
    wanted = {s.strip() for s in scopes if s.strip()}
    unknown = sorted(wanted - ALL_SCOPES)
    if unknown:
        raise ValueError(f"unknown scope(s): {', '.join(unknown)}; valid scopes: {', '.join(SCOPES)}")
    return frozenset({FULL_ACCESS}) if FULL_ACCESS in wanted else frozenset(wanted)


def effective_scopes(stored: str | None) -> frozenset[str]:
    """Scopes a stored key grants; full access implies every scope."""
    granted = frozenset((stored or FULL_ACCESS).split()) & ALL_SCOPES
    return ALL_SCOPES if FULL_ACCESS in granted else granted


def _aware(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=UTC) if value is not None and value.tzinfo is None else value


@dataclass(frozen=True, slots=True)
class KeyIdentity:
    """Who a valid key acts as and what it may do."""

    user_id: UUID
    key_id: UUID
    prefix: str
    scopes: frozenset[str]


def looks_like_api_key(token: str) -> bool:
    return token.startswith(KEY_PREFIX)


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _public(row: ORMApiKey) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "name": row.name,
        "prefix": row.prefix,
        "created_at": row.created_at.isoformat(),
        "last_used_at": row.last_used_at.isoformat() if row.last_used_at else None,
        "scopes": sorted(frozenset((row.scopes or FULL_ACCESS).split()) & ALL_SCOPES, key=list(SCOPES).index),
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
    }


class ApiKeyLimitReached(Exception):
    pass


async def create_key(user_id: UUID, name: str, *, scopes: list[str] | None = None, expires_in_days: int | None = None) -> tuple[dict[str, Any], str]:
    """Create a key; returns its public record and the secret (shown once).

    Raises ``ValueError`` for an unknown scope.
    """
    granted = normalize_scopes(scopes)
    secret = KEY_PREFIX + secrets.token_urlsafe(32)
    expires_at = datetime.now(UTC) + timedelta(days=min(expires_in_days, MAX_EXPIRY_DAYS)) if expires_in_days else None
    async with session_scope() as s:
        active = (await s.execute(select(ORMApiKey.id).where(ORMApiKey.user_id == user_id, ORMApiKey.revoked_at.is_(None)))).all()
        if len(active) >= MAX_KEYS_PER_USER:
            raise ApiKeyLimitReached
        row = ORMApiKey(
            user_id=user_id,
            name=name.strip()[:100] or "API key",
            prefix=secret[:12],
            key_hash=_hash(secret),
            scopes=" ".join(sorted(granted)),
            expires_at=expires_at,
        )
        s.add(row)
        await s.flush()
        return _public(row), secret


async def list_keys(user_id: UUID) -> list[dict[str, Any]]:
    async with session_scope() as s:
        rows = (
            (await s.execute(select(ORMApiKey).where(ORMApiKey.user_id == user_id, ORMApiKey.revoked_at.is_(None)).order_by(ORMApiKey.created_at)))
            .scalars()
            .all()
        )
        return [_public(r) for r in rows]


async def revoke_key(user_id: UUID, key_id: UUID) -> dict[str, Any] | None:
    """Revoke a key; returns its public record, or ``None`` when there is no such active key."""
    async with session_scope() as s:
        row = await s.get(ORMApiKey, key_id)
        if row is None or row.user_id != user_id or row.revoked_at is not None:
            return None
        row.revoked_at = datetime.now(UTC)
        return _public(row)


async def authenticate(secret: str) -> KeyIdentity | None:
    """Return who a valid key acts as (and note that it was used), else None."""
    if not looks_like_api_key(secret) or len(secret) > 200:
        return None
    now = datetime.now(UTC)
    async with session_scope() as s:
        row = (await s.execute(select(ORMApiKey).where(ORMApiKey.key_hash == _hash(secret)))).scalar_one_or_none()
        if row is None or row.revoked_at is not None:
            return None
        expires = _aware(row.expires_at)
        if expires is not None and expires <= now:
            return None
        last = _aware(row.last_used_at)
        if last is None or now - last > _TOUCH_INTERVAL:
            row.last_used_at = now
        return KeyIdentity(user_id=row.user_id, key_id=row.id, prefix=row.prefix, scopes=effective_scopes(row.scopes))


__all__ = [
    "ALL_SCOPES",
    "FULL_ACCESS",
    "KEY_PREFIX",
    "MAX_EXPIRY_DAYS",
    "MAX_KEYS_PER_USER",
    "SCOPES",
    "ApiKeyLimitReached",
    "KeyIdentity",
    "authenticate",
    "create_key",
    "effective_scopes",
    "list_keys",
    "looks_like_api_key",
    "normalize_scopes",
    "revoke_key",
]
