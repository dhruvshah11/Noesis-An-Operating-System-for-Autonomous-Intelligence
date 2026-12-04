"""HTTP tests for background runs, SSE progress, chat and model status (LLM off)."""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fastapi.testclient import TestClient

TERMINAL = {"succeeded", "needs_review", "failed", "cancelled"}


def _data(resp: Any) -> Any:
    body = resp.json()
    assert body["ok"] is True, body
    return body["data"]


def _wait(client: TestClient, run_id: str, timeout_s: float = 30.0) -> dict[str, Any]:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        run = _data(client.get(f"/v1/runs/{run_id}"))
        if run["status"] in TERMINAL:
            return run
        time.sleep(0.1)
    raise AssertionError(f"run {run_id} did not finish")


def test_llm_status_reports_off_in_tests(test_client: TestClient) -> None:
    st = _data(test_client.get("/v1/llm/status"))
    assert st["enabled"] is False
    assert st["mode"] == "off"


def test_agents_endpoint_lists_all_twelve(test_client: TestClient) -> None:
    agents = _data(test_client.get("/v1/agents"))
    assert len(agents) == 12
    assert {a["name"] for a in agents} >= {"planner", "coding", "executor", "orchestrator"}
    assert all(a["required_capabilities"] for a in agents)


def test_start_run_completes_and_persists(test_client: TestClient) -> None:
    resp = test_client.post("/v1/runs", json={"goal": "Research vector databases and reflect on tradeoffs", "seed": 3})
    assert resp.status_code == 202, resp.text
    run_id = _data(resp)["run_id"]
    run = _wait(test_client, run_id)
    assert run["status"] in {"succeeded", "needs_review", "failed"}, (run["status"], run.get("error"), [e.get("type") for e in run.get("events", [])])
    outcome = run["outcome"]
    assert outcome["final_answer"].startswith("## Result:")
    assert outcome["verdict"]["decision"] in {"signoff", "replan", "reject"}
    assert len(outcome["steps"]) == run["steps_total"] == run["steps_done"] > 0
    # Steps were persisted on the API event loop (no cross-loop drops).
    execs = _data(test_client.get(f"/v1/runs/{run_id}/executions"))
    assert len(execs) == len(outcome["steps"])
    listed = _data(test_client.get("/v1/runs"))
    assert any(r["run_id"] == run_id for r in listed)


def test_run_events_stream_replays_full_history(test_client: TestClient) -> None:
    run_id = _data(test_client.post("/v1/runs", json={"goal": "Summarise the history of the transistor"}))["run_id"]
    _wait(test_client, run_id)
    with test_client.stream("GET", f"/v1/runs/{run_id}/events") as resp:
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        text = "".join(resp.iter_text())
    events = [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ") and line != "data: {}"]
    types = [e["type"] for e in events]
    assert types[0] == "queued"
    assert "run_started" in types and "run_finished" in types
    assert types.count("step_started") == types.count("step_finished") >= 1
    assert "event: end" in text


def test_chat_appends_messages_and_runs(test_client: TestClient) -> None:
    conv = _data(test_client.post("/v1/conversations", json={"title": "chat test"}))
    resp = test_client.post(f"/v1/conversations/{conv['id']}/chat", json={"content": "Explain how TCP congestion control works"})
    assert resp.status_code == 202, resp.text
    payload = _data(resp)
    assert payload["message"]["role"] == "user"
    _wait(test_client, payload["run"]["run_id"])
    detail = _data(test_client.get(f"/v1/conversations/{conv['id']}"))
    roles = [m["role"] for m in detail["messages"]]
    assert roles[0] == "user" and "assistant" in roles
    assert detail["status"] in {"completed", "failed"}
    runs = _data(test_client.get(f"/v1/runs?conversation_id={conv['id']}"))
    assert len(runs) == 1


def test_chat_rejects_unknown_conversation(test_client: TestClient) -> None:
    resp = test_client.post("/v1/conversations/00000000-0000-0000-0000-000000000000/chat", json={"content": "hello there"})
    assert resp.status_code == 404


def test_run_files_endpoint_is_confined_to_workspace(test_client: TestClient) -> None:
    run_id = _data(test_client.post("/v1/runs", json={"goal": "Research the rust borrow checker"}))["run_id"]
    _wait(test_client, run_id)
    assert isinstance(_data(test_client.get(f"/v1/runs/{run_id}/files")), list)
    bad = test_client.get(f"/v1/runs/{run_id}/files/content", params={"path": "../../etc/passwd"})
    assert bad.status_code in {400, 404}


def test_unknown_run_is_404(test_client: TestClient) -> None:
    assert test_client.get("/v1/runs/00000000-0000-0000-0000-000000000000").status_code == 404
    assert test_client.get("/v1/runs/00000000-0000-0000-0000-000000000000/events").status_code == 404


def test_users_cannot_see_each_others_data(test_client: TestClient, monkeypatch: Any) -> None:
    from noesis.config import get_settings
    from tests.conftest import auth_headers

    monkeypatch.setenv("ALLOW_REGISTRATION", "true")
    get_settings.cache_clear()
    bob = auth_headers(test_client, "bob@example.com")

    conv = _data(test_client.post("/v1/conversations", json={"title": "alice private"}))
    run_id = _data(test_client.post("/v1/runs", json={"goal": "Research alice's private topic"}))["run_id"]
    _wait(test_client, run_id)

    assert test_client.get(f"/v1/conversations/{conv['id']}", headers=bob).status_code == 404
    assert test_client.post(f"/v1/conversations/{conv['id']}/chat", json={"content": "hijack this thread"}, headers=bob).status_code == 404
    assert test_client.delete(f"/v1/conversations/{conv['id']}", headers=bob).status_code == 404
    assert all(c["id"] != conv["id"] for c in _data(test_client.get("/v1/conversations", headers=bob)))
    assert test_client.get(f"/v1/runs/{run_id}", headers=bob).status_code == 404
    assert test_client.get(f"/v1/runs/{run_id}/events", headers=bob).status_code == 404
    assert test_client.get(f"/v1/runs/{run_id}/executions", headers=bob).status_code == 404
    assert all(r["run_id"] != run_id for r in _data(test_client.get("/v1/runs", headers=bob)))
    # The owner still sees everything.
    assert test_client.get(f"/v1/conversations/{conv['id']}").status_code == 200
    assert test_client.get(f"/v1/runs/{run_id}").status_code == 200
