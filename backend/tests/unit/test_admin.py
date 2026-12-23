"""Administration: accounts and database backup (admin session only)."""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit

PASSWORD = "Correct-Horse-42!"


@pytest.fixture
def auth_headers(test_client: TestClient) -> dict[str, str]:
    """The first account (an admin), which the shared client is signed in as."""
    return {"Authorization": str(test_client.headers["Authorization"])}


def _login(client: TestClient, email: str, password: str = PASSWORD) -> Any:
    from noesis.api.routes import v1_m3

    v1_m3._SHARED_RATE_LIMITER.reset()
    return client.post("/v1/auth/login", json={"email": email, "password": password}, headers={"Authorization": ""})


def _bearer(client: TestClient, email: str, password: str = PASSWORD) -> dict[str, str]:
    return {"Authorization": f"Bearer {_login(client, email, password).json()['access_token']}"}


def _create(client: TestClient, admin: dict[str, str], email: str, **extra: Any) -> Any:
    return client.post("/v1/admin/users", headers=admin, json={"email": email, "password": PASSWORD, **extra})


def test_an_admin_creates_an_account_when_registration_is_closed(test_client: TestClient, auth_headers: dict[str, str]) -> None:
    closed = test_client.post("/v1/auth/register", json={"email": "asha@example.com", "password": PASSWORD}, headers={"Authorization": ""})
    assert closed.status_code == 403, "registration is closed once the first account exists"

    created = _create(test_client, auth_headers, "Asha@Example.com", full_name="Asha Rao")
    assert created.status_code == 201, created.text
    user = created.json()["data"]
    assert user["email"] == "asha@example.com" and user["is_admin"] is False and user["is_active"] is True
    assert "hashed_password" not in user and "password" not in user
    assert _login(test_client, "asha@example.com").status_code == 200

    listing = test_client.get("/v1/admin/users", headers=auth_headers).json()
    assert [u["email"] for u in listing["data"]][-1] == "asha@example.com" and len(listing["data"]) == 2
    assert listing["meta"]["you"] == listing["data"][0]["id"]
    assert _create(test_client, auth_headers, "asha@example.com").status_code == 409
    weak = test_client.post("/v1/admin/users", headers=auth_headers, json={"email": "b@example.com", "password": "aaaaaaaaaaaa"})
    assert weak.status_code == 422 and "weak password" in weak.json()["error"]

    events = test_client.get("/v1/audit", headers=auth_headers, params={"kind": "user.created"}).json()["data"]
    assert [(e["target"], e["detail"]) for e in events] == [("asha@example.com", "role: user")]


def test_only_an_admin_session_may_manage_accounts(test_client: TestClient, auth_headers: dict[str, str]) -> None:
    _create(test_client, auth_headers, "asha@example.com")
    member = _bearer(test_client, "asha@example.com")
    for method, path in (("get", "/v1/admin/users"), ("get", "/v1/admin/backup")):
        assert getattr(test_client, method)(path, headers=member).status_code == 403
    assert _create(test_client, member, "mallory@example.com").status_code == 403
    assert test_client.get("/v1/admin/users", headers={"Authorization": ""}).status_code == 401

    # an admin's own API key, even with full access, cannot do it either
    key = test_client.post("/v1/auth/api-keys", headers=auth_headers, json={"name": "ci"}).json()["data"]["key"]
    refused = test_client.get("/v1/admin/users", headers={"Authorization": f"Bearer {key}"})
    assert refused.status_code == 403 and "an API key cannot" in refused.json()["error"]


def test_disabling_an_account_locks_out_its_sessions_and_keys(test_client: TestClient, auth_headers: dict[str, str]) -> None:
    user_id = _create(test_client, auth_headers, "asha@example.com").json()["data"]["id"]
    session = _bearer(test_client, "asha@example.com")
    key = test_client.post("/v1/auth/api-keys", headers=session, json={"name": "laptop"}).json()["data"]["key"]
    with_key = {"Authorization": f"Bearer {key}"}
    assert test_client.get("/v1/conversations", headers=session).status_code == 200
    assert test_client.get("/v1/conversations", headers=with_key).status_code == 200

    disabled = test_client.patch(f"/v1/admin/users/{user_id}", headers=auth_headers, json={"is_active": False})
    assert disabled.status_code == 200 and disabled.json()["meta"]["changes"] == ["disabled"]
    assert test_client.get("/v1/conversations", headers=session).status_code == 401
    assert test_client.get("/v1/conversations", headers=with_key).status_code == 401
    assert _login(test_client, "asha@example.com").status_code in {401, 403}

    test_client.patch(f"/v1/admin/users/{user_id}", headers=auth_headers, json={"is_active": True})
    assert test_client.get("/v1/conversations", headers=session).status_code == 200


def test_promote_reset_password_and_guard_against_locking_yourself_out(test_client: TestClient, auth_headers: dict[str, str]) -> None:
    user_id = _create(test_client, auth_headers, "asha@example.com").json()["data"]["id"]
    changed = test_client.patch(
        f"/v1/admin/users/{user_id}", headers=auth_headers, json={"is_admin": True, "password": "Another-Horse-77!", "full_name": "Asha R"}
    )
    assert changed.status_code == 200 and changed.json()["meta"]["changes"] == ["renamed", "made admin", "password reset"]
    assert _login(test_client, "asha@example.com").status_code == 401, "the old password no longer works"
    second_admin = _bearer(test_client, "asha@example.com", "Another-Horse-77!")
    assert test_client.get("/v1/admin/users", headers=second_admin).status_code == 200

    me = test_client.get("/v1/admin/users", headers=auth_headers).json()["meta"]["you"]
    for body in ({"is_active": False}, {"is_admin": False}):
        own = test_client.patch(f"/v1/admin/users/{me}", headers=auth_headers, json=body)
        assert own.status_code == 409 and "your own account" in own.json()["error"]
    assert test_client.patch(f"/v1/admin/users/{me}", headers=second_admin, json={"is_admin": False}).status_code == 200, "another admin can"
    assert (
        test_client.patch("/v1/admin/users/00000000-0000-0000-0000-000000000000", headers=second_admin, json={"is_active": False}).status_code == 404
    )
    weak = test_client.patch(f"/v1/admin/users/{user_id}", headers=second_admin, json={"password": "aaaaaaaaaaaa"})
    assert weak.status_code == 422


def test_backup_is_a_consistent_database_that_opens(test_client: TestClient, auth_headers: dict[str, str], tmp_path: Path) -> None:
    _create(test_client, auth_headers, "asha@example.com")
    test_client.post("/v1/conversations", headers=auth_headers, json={"title": "kept in the backup"})
    response = test_client.get("/v1/admin/backup", headers=auth_headers)
    assert response.status_code == 200, response.text
    assert response.headers["content-disposition"].startswith('attachment; filename="noesis-backup-')
    assert response.headers["cache-control"] == "no-store"
    copy = tmp_path / "restored.db"
    copy.write_bytes(response.content)
    db = sqlite3.connect(copy)
    try:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert [r[0] for r in db.execute("SELECT email FROM users ORDER BY created_at")][-1] == "asha@example.com"
        assert db.execute("SELECT title FROM conversations").fetchall() == [("kept in the backup",)]
        assert db.execute("SELECT count(*) FROM audit_log").fetchone()[0] >= 1
    finally:
        db.close()
    kinds = [e["kind"] for e in test_client.get("/v1/audit", headers=auth_headers).json()["data"]]
    assert "backup.downloaded" in kinds


def test_every_response_carries_the_security_headers(test_client: TestClient, auth_headers: dict[str, str]) -> None:
    for response in (test_client.get("/v1/health"), test_client.get("/v1/conversations", headers=auth_headers), test_client.get("/v1/nope")):
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["referrer-policy"] == "no-referrer"
    assert test_client.get("/v1/auth/status").headers["cache-control"] == "no-store"
