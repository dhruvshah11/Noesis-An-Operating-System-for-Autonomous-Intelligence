"""Personal API keys: long-lived credentials for scripts, SDKs and tools.

A key looks like ``nsk_`` followed by 43 URL-safe characters (256 random
bits).  The secret is shown once, at creation; the database keeps only its
SHA-256, which is enough because the secret is random and long (unlike a
password, it cannot be guessed, so a slow hash adds nothing).

A key acts as its owner on every resource route.  Keys cannot create or revoke
keys: that needs a signed-in session, so a leaked key cannot mint replacements.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from noesis.database.models import ApiKey as ORMApiKey
from noesis.database.sql import session_scope

if TYPE_CHECKING:
    from uuid import UUID

KEY_PREFIX = "nsk_"
MAX_KEYS_PER_USER = 20
_TOUCH_INTERVAL = timedelta(minutes=1)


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
    }


class ApiKeyLimitReached(Exception):
    pass


async def create_key(user_id: UUID, name: str) -> tuple[dict[str, Any], str]:
    """Create a key; returns its public record and the secret (shown once)."""
    secret = KEY_PREFIX + secrets.token_urlsafe(32)
    async with session_scope() as s:
        active = (await s.execute(select(ORMApiKey.id).where(ORMApiKey.user_id == user_id, ORMApiKey.revoked_at.is_(None)))).all()
        if len(active) >= MAX_KEYS_PER_USER:
            raise ApiKeyLimitReached
        row = ORMApiKey(user_id=user_id, name=name.strip()[:100] or "API key", prefix=secret[:12], key_hash=_hash(secret))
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


async def revoke_key(user_id: UUID, key_id: UUID) -> bool:
    async with session_scope() as s:
        row = await s.get(ORMApiKey, key_id)
        if row is None or row.user_id != user_id or row.revoked_at is not None:
            return False
        row.revoked_at = datetime.now(UTC)
        return True


async def authenticate(secret: str) -> UUID | None:
    """Return the owner of a valid key (and note that it was used), else None."""
    if not looks_like_api_key(secret) or len(secret) > 200:
        return None
    now = datetime.now(UTC)
    async with session_scope() as s:
        row = (await s.execute(select(ORMApiKey).where(ORMApiKey.key_hash == _hash(secret)))).scalar_one_or_none()
        if row is None or row.revoked_at is not None:
            return None
        last = row.last_used_at
        if last is not None and last.tzinfo is None:
            last = last.replace(tzinfo=UTC)
        if last is None or now - last > _TOUCH_INTERVAL:
            row.last_used_at = now
        return row.user_id


__all__ = ["KEY_PREFIX", "MAX_KEYS_PER_USER", "ApiKeyLimitReached", "authenticate", "create_key", "list_keys", "looks_like_api_key", "revoke_key"]
