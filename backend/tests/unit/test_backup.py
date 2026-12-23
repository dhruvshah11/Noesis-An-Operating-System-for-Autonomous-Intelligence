"""Database backup, security headers, and the single kind of account."""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING

import pytest

from tests.conftest import auth_headers

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit


def test_backup_is_a_consistent_database_that_opens(test_client: TestClient, tmp_path: Path) -> None:
    test_client.post("/v1/conversations", json={"title": "kept in the backup"})
    response = test_client.get("/v1/backup")
    assert response.status_code == 200, response.text
    assert response.headers["content-disposition"].startswith('attachment; filename="noesis-backup-')
    assert response.headers["cache-control"] == "no-store"
    copy = tmp_path / "restored.db"
    copy.write_bytes(response.content)
    db = sqlite3.connect(copy)
    try:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("SELECT email FROM users").fetchall() == [("admin@example.com",)]
        assert db.execute("SELECT title FROM conversations").fetchall() == [("kept in the backup",)]
    finally:
        db.close()
    kinds = [e["kind"] for e in test_client.get("/v1/audit").json()["data"]]
    assert "backup.downloaded" in kinds


def test_backup_needs_a_signed_in_session(test_client: TestClient) -> None:
    assert test_client.get("/v1/backup", headers={"Authorization": ""}).status_code == 401
    key = test_client.post("/v1/auth/api-keys", json={"name": "ci"}).json()["data"]["key"]
    refused = test_client.get("/v1/backup", headers={"Authorization": f"Bearer {key}"})
    assert refused.status_code == 403 and "an API key cannot" in refused.json()["error"]


def test_there_is_one_kind_of_account(test_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from noesis.config import get_settings

    first = test_client.get("/v1/auth/me").json()
    assert first["roles"] == ["user"] and "is_admin" not in first

    closed = test_client.post(
        "/v1/auth/register", json={"email": "asha@example.com", "password": "Str0ng!Passw0rd-xyz"}, headers={"Authorization": ""}
    )
    assert closed.status_code == 403 and "ALLOW_REGISTRATION=true" in closed.json()["error"]
    monkeypatch.setenv("ALLOW_REGISTRATION", "true")
    get_settings.cache_clear()
    second = auth_headers(test_client, "asha@example.com")

    # system-level functions are open to every signed-in account
    assert test_client.post("/v1/llm/probe", headers=second).status_code == 200
    assert test_client.get("/v1/observability/summary", headers=second).status_code == 200
    assert test_client.get("/v1/backup", headers=second).status_code == 200
    assert test_client.get("/v1/audit", headers=second, params={"all": "true"}).status_code == 200

    # each account's own data stays its own
    conv = test_client.post("/v1/conversations", json={"title": "the first account's"}).json()["data"]["id"]
    run = test_client.post("/v1/runs", json={"goal": "Summarise the benefits of unit testing"}).json()["data"]["run_id"]
    assert test_client.get(f"/v1/conversations/{conv}", headers=second).status_code == 404
    assert test_client.get(f"/v1/runs/{run}", headers=second).status_code == 404
    assert test_client.get("/v1/runs", headers=second).json()["data"] == []
    assert [r["run_id"] for r in test_client.get("/v1/runs").json()["data"]] == [run]


def test_every_response_carries_the_security_headers(test_client: TestClient) -> None:
    for response in (test_client.get("/v1/health"), test_client.get("/v1/conversations"), test_client.get("/v1/nope")):
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["referrer-policy"] == "no-referrer"
    assert test_client.get("/v1/auth/status").headers["cache-control"] == "no-store"
