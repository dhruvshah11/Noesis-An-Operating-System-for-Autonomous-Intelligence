"""Approval gates: listed agent actions wait for a person's decision."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

import pytest

from noesis.services.approvals import ApprovalGate, parse_rules
from tests.conftest import auth_headers
from tests.unit.test_llm_runtime import GOOD_MODULE, ScriptedChatPort, _files, _routes

if TYPE_CHECKING:
    from collections.abc import Iterator

    from fastapi.testclient import TestClient

GOAL = "Write a mathx module with an add function and tests"
DONE = {"succeeded", "needs_review", "failed", "cancelled"}


@pytest.fixture
def gated(test_settings: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """An app where writing a file needs approval, answered within two seconds."""
    from fastapi.testclient import TestClient as Client

    from noesis.api.main import create_app
    from noesis.config import get_settings
    from noesis.database import sql as _sql

    monkeypatch.setenv("APPROVAL_REQUIRED", "tool_invoke:files:write")
    monkeypatch.setenv("APPROVAL_TIMEOUT_S", "2")
    get_settings.cache_clear()
    _sql._engine = None
    _sql._session_factory = None
    with Client(create_app(), raise_server_exceptions=False) as client:
        client.headers.update(auth_headers(client, "admin@example.com"))
        client.app.state.kernel.register_chat_port(ScriptedChatPort(_routes([_files(GOOD_MODULE)])))  # type: ignore[attr-defined]
        yield client
    get_settings.cache_clear()


def _start(client: TestClient, headers: dict[str, str] | None = None) -> str:
    r = client.post("/v1/runs", json={"goal": GOAL}, headers=headers)
    assert r.status_code == 202, r.text
    return str(r.json()["data"]["run_id"])


def _pending(client: TestClient, headers: dict[str, str] | None = None, timeout_s: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        rows = client.get("/v1/approvals", headers=headers).json()["data"]
        if rows:
            return dict(rows[0])
        time.sleep(0.03)
    raise AssertionError("no approval request appeared")


def _finished(client: TestClient, run_id: str, timeout_s: float = 20.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        run = client.get(f"/v1/runs/{run_id}").json()["data"]
        if run["status"] in DONE:
            return dict(run)
        time.sleep(0.03)
    raise AssertionError("the run did not finish")


def _approve_all(client: TestClient, run_id: str) -> int:
    """Approve every request of a run until it finishes; returns how many there were."""
    count = 0
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if client.get(f"/v1/runs/{run_id}").json()["data"]["status"] in DONE:
            return count
        for row in client.get("/v1/approvals").json()["data"]:
            if client.post(f"/v1/approvals/{row['id']}", json={"approve": True}).status_code == 200:
                count += 1
        time.sleep(0.03)
    raise AssertionError("the run did not finish")


def test_rules_are_parsed_and_matched() -> None:
    gate = ApprovalGate(parse_rules("tool_invoke:files:delete, tool_invoke:web_*, memory_write"))
    assert gate.describe_rules() == ["tool_invoke:files:delete", "tool_invoke:web_*", "memory_write"]
    assert gate.needs("tool_invoke", "files", "delete") and not gate.needs("tool_invoke", "files", "write")
    assert gate.needs("tool_invoke", "web_fetch", None) and not gate.needs("tool_invoke", "test_runner", "pytest")
    assert gate.needs("memory_write", "semantic", None) and not gate.needs("memory_search", "semantic", None)
    assert not ApprovalGate(parse_rules("")).enabled and not ApprovalGate(parse_rules(" , ")).enabled


def test_a_listed_action_waits_and_runs_once_approved(gated: TestClient) -> None:
    run_id = _start(gated)
    request = _pending(gated)
    assert request["status"] == "pending" and request["run_id"] == run_id
    assert (request["agent_type"], request["syscall"], request["target"], request["operation"]) == ("coding", "tool_invoke", "files", "write")
    assert request["summary"] == "The coding agent wants to use the files tool (write)."
    assert '"path": "mathx.py"' in request["arguments"], "the approver sees what would be written where"
    listing = gated.get("/v1/approvals").json()["meta"]
    assert listing == {"enabled": True, "rules": ["tool_invoke:files:write"], "timeout_s": 2.0}
    waiting = gated.get(f"/v1/runs/{run_id}").json()["data"]
    assert waiting["status"] == "running" and waiting["current_step"].startswith("waiting for approval: The coding agent")
    assert not gated.get(f"/v1/runs/{run_id}/files").json()["data"], "nothing is written before the decision"

    assert _approve_all(gated, run_id) == 2, "one request per file"
    run = _finished(gated, run_id)
    assert run["status"] == "succeeded" and {"mathx.py", "tests/test_mathx.py"} <= set(run["outcome"]["files"])
    assert gated.get("/v1/approvals").json()["data"] == []
    history = gated.get("/v1/approvals", params={"history": "true"}).json()["data"]
    assert [h["status"] for h in history] == ["approved", "approved"] and history[0]["decided_by"] == "admin@example.com"
    kinds = [e["kind"] for e in gated.get("/v1/audit", params={"limit": 500}).json()["data"] if e["kind"].startswith("approval.")]
    assert sorted(kinds) == ["approval.approved", "approval.approved", "approval.requested", "approval.requested"]


def test_a_denied_action_does_not_happen(gated: TestClient) -> None:
    run_id = _start(gated)
    request = _pending(gated)
    denied = gated.post(f"/v1/approvals/{request['id']}", json={"approve": False})
    assert denied.status_code == 200 and denied.json()["data"]["status"] == "denied"
    assert gated.post(f"/v1/approvals/{request['id']}", json={"approve": True}).status_code == 409, "a decision is final"
    while True:  # deny the rest too
        run = gated.get(f"/v1/runs/{run_id}").json()["data"]
        if run["status"] in DONE:
            break
        for row in gated.get("/v1/approvals").json()["data"]:
            gated.post(f"/v1/approvals/{row['id']}", json={"approve": False})
        time.sleep(0.03)
    assert run["status"] != "succeeded"
    assert not [f for f in run["outcome"]["files"] if f.endswith("mathx.py")], "the denied write did not happen"
    spans = [s for s in gated.get("/v1/kernel/traces", params={"limit": 300}).json()["data"]["spans"] if s["denied"]]
    assert spans and all("a person denied tool_invoke on files" in s["error"] for s in spans)
    audit = gated.get("/v1/audit", params={"outcome": "denied", "limit": 100}).json()["data"]
    assert {"approval.denied", "syscall"} <= {e["kind"] for e in audit}


def test_no_answer_counts_as_a_denial(gated: TestClient) -> None:
    run_id = _start(gated)
    _pending(gated)
    run = _finished(gated, run_id, timeout_s=30)
    assert run["status"] != "succeeded"
    history = gated.get("/v1/approvals", params={"history": "true"}).json()["data"]
    assert history and {h["status"] for h in history} == {"expired"}
    expired = [e for e in gated.get("/v1/audit", params={"limit": 200}).json()["data"] if e["kind"] == "approval.expired"]
    assert expired and expired[0]["outcome"] == "denied" and expired[0]["detail"] == "nobody answered in time"


def test_only_the_owner_decides_and_never_an_api_key(gated: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from noesis.config import get_settings

    monkeypatch.setenv("ALLOW_REGISTRATION", "true")
    get_settings.cache_clear()
    bob = auth_headers(gated, "bob@example.com")
    carol = auth_headers(gated, "carol@example.com")
    bob_key = {"Authorization": f"Bearer {gated.post('/v1/auth/api-keys', json={'name': 'k'}, headers=bob).json()['data']['key']}"}

    run_id = _start(gated, headers=bob_key)
    request = _pending(gated, headers=bob)
    assert request["actor"].startswith("api_key:nsk_")
    assert gated.get("/v1/approvals", headers=carol).json()["data"] == []
    assert gated.post(f"/v1/approvals/{request['id']}", json={"approve": True}, headers=carol).status_code == 404
    assert gated.post(f"/v1/approvals/{request['id']}", json={"approve": True}, headers=bob_key).status_code == 403
    # the first account is no administrator: it neither sees nor decides another account's requests
    assert gated.get("/v1/approvals", params={"all": "true"}).json()["data"] == []
    assert gated.post(f"/v1/approvals/{request['id']}", json={"approve": True}).status_code == 404
    assert gated.post(f"/v1/approvals/{request['id']}", json={"approve": True}, headers=bob).status_code == 200
    gated.post(f"/v1/runs/{run_id}/cancel", headers=bob)


def test_without_rules_nothing_waits(test_client: TestClient) -> None:
    test_client.app.state.kernel.register_chat_port(ScriptedChatPort(_routes([_files(GOOD_MODULE)])))  # type: ignore[attr-defined]
    run_id = _start(test_client)
    assert _finished(test_client, run_id)["status"] == "succeeded"
    listing = test_client.get("/v1/approvals", params={"history": "true"}).json()
    assert listing["data"] == [] and listing["meta"]["enabled"] is False
