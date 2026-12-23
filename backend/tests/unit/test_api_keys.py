"""Personal API keys: creation, use, revocation and their limits."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tests.conftest import auth_headers

if TYPE_CHECKING:
    import pytest
    from fastapi.testclient import TestClient


def _create(client: TestClient, name: str = "laptop", headers: dict[str, str] | None = None) -> dict:
    r = client.post("/v1/auth/api-keys", json={"name": name}, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()["data"]


def test_create_list_and_use_key(test_client: TestClient) -> None:
    created = _create(test_client)
    secret = created["key"]
    assert secret.startswith("nsk_") and len(secret) > 40
    assert created["prefix"] == secret[:12]

    listed = test_client.get("/v1/auth/api-keys").json()["data"]
    assert [k["name"] for k in listed] == ["laptop"]
    assert "key" not in listed[0], "the secret must never be listed"
    assert listed[0]["last_used_at"] is None

    as_key = {"Authorization": f"Bearer {secret}"}
    assert test_client.get("/v1/conversations", headers=as_key).status_code == 200
    me = test_client.get("/v1/auth/me", headers=as_key).json()
    assert me["email"] == "admin@example.com"
    assert test_client.get("/v1/auth/api-keys").json()["data"][0]["last_used_at"] is not None


def test_secret_is_stored_hashed(test_client: TestClient) -> None:
    import asyncio

    from sqlalchemy import select

    from noesis.database.models import ApiKey
    from noesis.database.sql import session_scope

    secret = _create(test_client)["key"]

    async def rows() -> list[ApiKey]:
        async with session_scope() as s:
            return list((await s.execute(select(ApiKey))).scalars())

    stored = asyncio.run(rows())
    assert len(stored) == 1
    assert secret not in (stored[0].key_hash, stored[0].prefix)
    assert len(stored[0].key_hash) == 64


def test_wrong_and_revoked_keys_are_rejected(test_client: TestClient) -> None:
    created = _create(test_client)
    wrong = {"Authorization": "Bearer nsk_" + "x" * 43}
    assert test_client.get("/v1/conversations", headers=wrong).status_code == 401

    assert test_client.delete(f"/v1/auth/api-keys/{created['id']}").status_code == 200
    revoked = {"Authorization": f"Bearer {created['key']}"}
    r = test_client.get("/v1/conversations", headers=revoked)
    assert r.status_code == 401 and "revoked" in r.json()["error"]
    assert test_client.get("/v1/auth/api-keys").json()["data"] == []
    assert test_client.delete(f"/v1/auth/api-keys/{created['id']}").status_code == 404


def test_a_key_cannot_manage_keys(test_client: TestClient) -> None:
    as_key = {"Authorization": f"Bearer {_create(test_client)['key']}"}
    assert test_client.post("/v1/auth/api-keys", json={"name": "second"}, headers=as_key).status_code == 403
    assert test_client.get("/v1/auth/api-keys", headers=as_key).status_code == 403


def test_keys_belong_to_their_owner(test_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from noesis.config import get_settings

    monkeypatch.setenv("ALLOW_REGISTRATION", "true")
    get_settings.cache_clear()
    bob = auth_headers(test_client, "bob@example.com")

    alice_key = _create(test_client, "alice-key")
    bob_key = _create(test_client, "bob-key", headers=bob)

    assert [k["name"] for k in test_client.get("/v1/auth/api-keys", headers=bob).json()["data"]] == ["bob-key"]
    assert test_client.delete(f"/v1/auth/api-keys/{alice_key['id']}", headers=bob).status_code == 404

    # A key sees its owner's data and nobody else's.
    created = test_client.post("/v1/conversations", json={"title": "Alice's private thread"}).json()["data"]
    as_bob_key = {"Authorization": f"Bearer {bob_key['key']}"}
    assert test_client.get(f"/v1/conversations/{created['id']}", headers=as_bob_key).status_code == 404
    as_alice_key = {"Authorization": f"Bearer {alice_key['key']}"}
    assert test_client.get(f"/v1/conversations/{created['id']}", headers=as_alice_key).status_code == 200


def test_key_limit(test_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from noesis.services import api_keys

    monkeypatch.setattr(api_keys, "MAX_KEYS_PER_USER", 2)
    _create(test_client, "one")
    _create(test_client, "two")
    assert test_client.post("/v1/auth/api-keys", json={"name": "three"}).status_code == 409
