"""The permanent audit log: what is recorded, who may read it, and that tampering is detected."""

from __future__ import annotations

import asyncio
import itertools
import json
from typing import TYPE_CHECKING, Any

from tests.conftest import auth_headers
from tests.unit.test_knowledge_api import HANDBOOK, _upload

if TYPE_CHECKING:
    import pytest
    from fastapi.testclient import TestClient


def _entries(client: TestClient, headers: dict[str, str] | None = None, **params: Any) -> list[dict[str, Any]]:
    r = client.get("/v1/audit", params=params, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["data"]


def _verify(client: TestClient) -> dict[str, Any]:
    return client.get("/v1/audit/verify").json()["data"]


def _key(client: TestClient, *scopes: str) -> tuple[str, dict[str, str]]:
    created = client.post("/v1/auth/api-keys", json={"name": "audited", "scopes": list(scopes) or None}).json()["data"]
    return created["prefix"], {"Authorization": f"Bearer {created['key']}"}


def _tool(client: TestClient, headers: dict[str, str], name: str, arguments: dict[str, Any]) -> None:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    assert client.post("/mcp", headers=headers, json=body).status_code == 200


def _run_sql(statement: str) -> None:
    from sqlalchemy import text

    from noesis.database.sql import session_scope

    async def go() -> None:
        async with session_scope() as s:
            await s.execute(text(statement))

    asyncio.run(go())


def test_actions_are_attributed_to_the_key_that_made_them(test_client: TestClient) -> None:
    _upload(test_client, "handbook.md", HANDBOOK.encode())
    prefix, reader = _key(test_client, "documents:read")
    _tool(test_client, reader, "search_documents", {"query": "batteries during eclipse"})
    _tool(test_client, reader, "remember", {"content": "A reader key tried to write this."})

    entries = _entries(test_client)
    by_kind = {e["kind"]: e for e in reversed(entries)}  # newest entry of each kind wins
    me = test_client.get("/v1/auth/me").json()["sub"]

    assert by_kind["key.created"]["actor"] == "session" and prefix in by_kind["key.created"]["target"]
    assert by_kind["key.created"]["detail"] == "scopes: documents:read"

    search = next(e for e in entries if e["kind"] == "syscall" and e["action"] == "rag_search")
    assert search["actor"] == f"api_key:{prefix}" and search["user_id"] == me and search["outcome"] == "ok"
    assert search["agent_id"].startswith("mcp-") and search["latency_ms"] is not None

    refused = by_kind["scope.denied"]
    assert (refused["actor"], refused["action"], refused["target"], refused["outcome"]) == (f"api_key:{prefix}", "tools/call", "remember", "denied")
    assert refused["detail"] == "needs memory:write"

    seqs = [e["seq"] for e in entries]
    assert seqs == sorted(seqs, reverse=True) and len(set(seqs)) == len(seqs)
    summary = test_client.get("/v1/audit").json()["meta"]["summary"]
    assert summary["total"] == len(entries) and summary["denied"] == 1


def test_a_whole_run_is_recorded_with_its_actor(test_client: TestClient) -> None:
    from tests.unit.test_llm_runtime import GOOD_MODULE, ScriptedChatPort, _files, _routes

    test_client.app.state.kernel.register_chat_port(ScriptedChatPort(_routes([_files(GOOD_MODULE)])))  # type: ignore[attr-defined]
    prefix, runner = _key(test_client, "runs")
    body = {"model": "noesis-agent", "messages": [{"role": "user", "content": "Write a mathx module with an add function and tests"}]}
    done = test_client.post("/v1/chat/completions", headers=runner, json=body)
    assert done.status_code == 200 and done.json()["noesis"]["status"] == "succeeded", done.text

    syscalls = _entries(test_client, kind="syscall", actor=f"api_key:{prefix}", limit=500)
    assert {e["user_id"] for e in syscalls} == {test_client.get("/v1/auth/me").json()["sub"]}
    assert {"model_chat", "tool_invoke"} <= {e["action"] for e in syscalls}, "model calls and tool calls of the run are on record"
    agents = {e["agent_id"].rsplit("-", 1)[0] for e in syscalls}
    assert {"planner", "coding"} <= agents, agents
    # nothing the run did is left unattributed
    assert _entries(test_client, kind="syscall", actor="session") == []


def test_kernel_denials_are_recorded(test_client: TestClient) -> None:
    from noesis.services.assistant import kernel_session

    kernel = test_client.app.state.kernel  # type: ignore[attr-defined]

    async def scenario() -> None:
        async with kernel_session(
            kernel, user_id="someone", kind="probe", scopes=frozenset({"documents:read"}), actor="api_key:nsk_probe"
        ) as session:
            try:
                await session.store_memory("not allowed")
            except PermissionError:
                pass

    asyncio.run(scenario())
    denied = _entries(test_client, **{"all": "true", "outcome": "denied"})
    assert [(e["action"], e["actor"], e["user_id"]) for e in denied] == [("memory_write", "api_key:nsk_probe", "someone")]
    assert "memory_write" in denied[0]["detail"].lower()


def test_accounts_see_their_own_entries_and_may_ask_for_the_whole_log(test_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from noesis.config import get_settings

    monkeypatch.setenv("ALLOW_REGISTRATION", "true")
    get_settings.cache_clear()
    bob = auth_headers(test_client, "bob@example.com")
    test_client.post("/v1/auth/api-keys", json={"name": "alice-key"})
    test_client.post("/v1/auth/api-keys", json={"name": "bob-key"}, headers=bob)

    alice_view = [e["target"] for e in _entries(test_client, kind="key.created")]
    bob_view = [e["target"] for e in _entries(test_client, headers=bob, kind="key.created")]
    assert len(alice_view) == 1 and "alice-key" in alice_view[0]
    assert len(bob_view) == 1 and "bob-key" in bob_view[0]

    assert len(_entries(test_client, kind="key.created", **{"all": "true"})) == 2
    assert len(_entries(test_client, headers=bob, kind="key.created", **{"all": "true"})) == 2, "the log records the whole installation"
    assert test_client.get("/v1/audit/export", params={"all": "true"}, headers=bob).status_code == 200
    assert test_client.get("/v1/audit/verify", headers=bob).json()["data"]["ok"] is True


def test_paging_and_export(test_client: TestClient) -> None:
    for i in range(5):
        test_client.post("/v1/auth/api-keys", json={"name": f"key-{i}"})
    first = test_client.get("/v1/audit", params={"limit": 2}).json()
    assert len(first["data"]) == 2 and first["meta"]["next_before_seq"] == first["data"][-1]["seq"]
    second = _entries(test_client, limit=2, before_seq=first["meta"]["next_before_seq"])
    assert [e["seq"] for e in second] == [first["data"][-1]["seq"] - 1, first["data"][-1]["seq"] - 2]

    exported = test_client.get("/v1/audit/export")
    assert exported.status_code == 200 and "attachment" in exported.headers["content-disposition"]
    lines = [json.loads(line) for line in exported.text.splitlines()]
    assert [e["seq"] for e in lines] == [1, 2, 3, 4, 5]
    assert lines[0]["prev_hash"] == "0" * 64
    assert all(later["prev_hash"] == earlier["hash"] for earlier, later in itertools.pairwise(lines))


def test_exported_entries_can_be_checked_without_noesis(test_client: TestClient) -> None:
    """The hash is plain SHA-256 over documented fields, so a third party can recompute it."""
    import hashlib

    test_client.post("/v1/auth/api-keys", json={"name": "independent-check"})
    entry = json.loads(test_client.get("/v1/audit/export").text.splitlines()[0])
    fields = ("seq", "ts", "user_id", "actor", "kind", "agent_id", "action", "target", "outcome", "latency_ms", "detail", "trace_id")
    canonical = {k: entry[k] for k in fields}
    assert canonical["latency_ms"] is None
    body = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert hashlib.sha256(f"{entry['prev_hash']}\n{body}".encode()).hexdigest() == entry["hash"]


def test_an_intact_chain_verifies(test_client: TestClient) -> None:
    empty = _verify(test_client)
    assert empty["ok"] is True and empty["entries_checked"] == 0 and empty["head_hash"] is None
    for i in range(4):
        test_client.post("/v1/auth/api-keys", json={"name": f"key-{i}"})
    result = _verify(test_client)
    assert result["ok"] is True and result["entries_checked"] == 4 and (result["first_seq"], result["last_seq"]) == (1, 4)
    assert result["head_hash"] == _entries(test_client, limit=1)[0]["hash"]
    assert result["broken_at"] is None and result["reason"] is None


def test_editing_an_entry_is_detected(test_client: TestClient) -> None:
    for i in range(4):
        test_client.post("/v1/auth/api-keys", json={"name": f"key-{i}"})
    assert _verify(test_client)["ok"] is True  # also makes sure the entries are written
    _run_sql("UPDATE audit_log SET target = 'nothing to see here' WHERE seq = 2")
    result = _verify(test_client)
    assert result["ok"] is False and result["broken_at"] == 2 and "changed" in result["reason"]
    assert result["entries_checked"] == 1


def test_deleting_an_entry_is_detected(test_client: TestClient) -> None:
    for i in range(4):
        test_client.post("/v1/auth/api-keys", json={"name": f"key-{i}"})
    assert _verify(test_client)["ok"] is True  # also makes sure the entries are written
    _run_sql("DELETE FROM audit_log WHERE seq = 3")
    result = _verify(test_client)
    assert result["ok"] is False and result["broken_at"] == 3 and "missing" in result["reason"]


def test_rewriting_an_entry_with_a_fresh_hash_is_detected(test_client: TestClient) -> None:
    """Recomputing the edited row's own hash is not enough: the next row no longer links to it."""
    from noesis.services.audit import entry_hash

    for i in range(3):
        test_client.post("/v1/auth/api-keys", json={"name": f"key-{i}"})
    row = json.loads(test_client.get("/v1/audit/export").text.splitlines()[0])
    forged = entry_hash(row["prev_hash"], {**row, "target": "forged"})
    _run_sql(f"UPDATE audit_log SET target = 'forged', hash = '{forged}' WHERE seq = 1")
    result = _verify(test_client)
    assert result["ok"] is False and result["broken_at"] == 2 and "link" in result["reason"]


def test_the_log_survives_a_restart_and_the_chain_continues(test_settings: Any) -> None:
    from fastapi.testclient import TestClient

    from noesis.api.main import create_app
    from noesis.database import sql as _sql

    def boot() -> TestClient:
        _sql._engine = None
        _sql._session_factory = None
        return TestClient(create_app(), raise_server_exceptions=False)

    with boot() as first:
        first.headers.update(auth_headers(first, "admin@example.com"))
        first.post("/v1/auth/api-keys", json={"name": "before-restart"})
        head = first.get("/v1/audit/verify").json()["data"]
        assert head["entries_checked"] == 1

    with boot() as second:
        second.headers.update(auth_headers(second, "admin@example.com"))
        second.post("/v1/auth/api-keys", json={"name": "after-restart"})
        entries = second.get("/v1/audit").json()["data"]
        assert [e["target"].split("(")[1] for e in entries] == ["after-restart)", "before-restart)"]
        assert entries[0]["prev_hash"] == head["head_hash"]
        check = second.get("/v1/audit/verify").json()["data"]
        assert (check["ok"], check["entries_checked"], check["first_seq"], check["last_seq"]) == (True, 2, 1, 2)


def test_a_failing_database_does_not_lose_events(test_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from noesis.services import audit

    log = audit.active()
    assert log is not None
    real_scope = audit.session_scope

    def broken() -> Any:
        raise OSError("disk is full")

    monkeypatch.setattr(audit, "session_scope", broken)
    asyncio.run(audit.record_event(kind="test.event", action="first"))
    assert asyncio.run(log.flush()) == 0, "nothing could be written"
    monkeypatch.setattr(audit, "session_scope", real_scope)
    asyncio.run(audit.record_event(kind="test.event", action="second"))
    assert [e["action"] for e in _entries(test_client, kind="test.event", **{"all": "true"})] == ["second", "first"]
    assert _verify(test_client)["ok"] is True
