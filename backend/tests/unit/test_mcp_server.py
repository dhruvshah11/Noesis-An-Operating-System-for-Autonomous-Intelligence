"""MCP server (POST /mcp): JSON-RPC protocol handling and the tools."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from tests.conftest import auth_headers
from tests.unit.test_knowledge_api import HANDBOOK, _upload
from tests.unit.test_openai_compat import _attach_model

if TYPE_CHECKING:
    import pytest
    from fastapi.testclient import TestClient


def _rpc(
    client: TestClient, method: str, params: dict[str, Any] | None = None, *, msg_id: int | None = 1, headers: dict[str, str] | None = None
) -> Any:
    msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if msg_id is not None:
        msg["id"] = msg_id
    if params is not None:
        msg["params"] = params
    return client.post("/mcp", json=msg, headers=headers or {})


def _call(client: TestClient, name: str, arguments: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> dict[str, Any]:
    r = _rpc(client, "tools/call", {"name": name, "arguments": arguments or {}}, headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert "result" in body, body
    return body["result"]


def test_initialize_and_lifecycle(test_client: TestClient) -> None:
    r = _rpc(test_client, "initialize", {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
    result = r.json()["result"]
    assert r.json()["id"] == 1 and result["protocolVersion"] == "2025-03-26"
    assert result["capabilities"] == {"tools": {"listChanged": False}}
    assert result["serverInfo"]["name"] == "noesis" and result["instructions"]

    newer = _rpc(test_client, "initialize", {"protocolVersion": "2099-01-01", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
    assert newer.json()["result"]["protocolVersion"] == "2025-06-18"

    notified = _rpc(test_client, "notifications/initialized", msg_id=None)
    assert notified.status_code == 202 and notified.content == b""
    assert _rpc(test_client, "ping").json()["result"] == {}


def test_protocol_errors(test_client: TestClient) -> None:
    assert _rpc(test_client, "resources/list").json()["error"]["code"] == -32601
    assert _rpc(test_client, "tools/call", {"name": "format_disk", "arguments": {}}).json()["error"]["code"] == -32602
    bad = test_client.post("/mcp", content=b"{not json", headers={"Content-Type": "application/json"})
    assert bad.status_code == 400 and bad.json()["error"]["code"] == -32700
    assert test_client.post("/mcp", json={"id": 1, "method": "ping"}).json()["error"]["code"] == -32600
    assert test_client.get("/mcp").status_code == 405
    batch = test_client.post("/mcp", json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"jsonrpc": "2.0", "method": "notifications/initialized"}])
    assert batch.json() == [{"jsonrpc": "2.0", "id": 1, "result": {}}]


def test_transport_checks(test_client: TestClient) -> None:
    assert _rpc(test_client, "ping", headers={"MCP-Protocol-Version": "2025-06-18"}).status_code == 200
    unsupported = _rpc(test_client, "ping", headers={"MCP-Protocol-Version": "1999-01-01"})
    assert unsupported.status_code == 400 and "2025-06-18" in unsupported.json()["error"]["message"]
    # a browser page on another origin (DNS rebinding) is refused; the dashboard origin is not
    assert _rpc(test_client, "ping", headers={"Origin": "http://evil.example:8000"}).status_code == 403
    assert _rpc(test_client, "ping", headers={"Origin": "http://localhost:3000"}).status_code == 200


def test_authentication(test_client: TestClient) -> None:
    key = test_client.post("/v1/auth/api-keys", json={"name": "mcp"}).json()["data"]["key"]
    test_client.headers.pop("Authorization")
    assert _rpc(test_client, "tools/list").status_code == 401
    assert _rpc(test_client, "tools/list", headers={"Authorization": f"Bearer {key}"}).status_code == 200


def test_tools_are_described(test_client: TestClient) -> None:
    tools = _rpc(test_client, "tools/list").json()["result"]["tools"]
    assert [t["name"] for t in tools] == ["search_documents", "list_documents", "ask", "recall_memory", "remember", "run_agent", "get_run"]
    for tool in tools:
        assert tool["description"] and tool["inputSchema"]["type"] == "object"
        assert set(tool["inputSchema"]["required"]) <= set(tool["inputSchema"]["properties"])


def test_document_tools(test_client: TestClient) -> None:
    assert "empty" in _call(test_client, "list_documents")["content"][0]["text"]
    assert _call(test_client, "search_documents", {"query": "batteries"})["structuredContent"] == {"results": []}

    doc = _upload(test_client, "handbook.md", HANDBOOK.encode())
    listed = _call(test_client, "list_documents")
    assert listed["structuredContent"]["documents"][0]["id"] == doc["id"]

    found = _call(test_client, "search_documents", {"query": "how long do the batteries last during eclipse", "k": 2})
    assert found["isError"] is False
    assert "38 minutes" in found["content"][0]["text"] and "Orbital Station Handbook" in found["content"][0]["text"]
    assert found["structuredContent"]["results"][0]["document_id"] == doc["id"]


def test_ask_answers_with_citations(test_client: TestClient) -> None:
    no_model = _call(test_client, "ask", {"question": "How long do the batteries last?"})
    assert no_model["isError"] is True and "search_documents" in no_model["content"][0]["text"]

    _upload(test_client, "handbook.md", HANDBOOK.encode())
    _attach_model(test_client)
    answered = _call(test_client, "ask", {"question": "How long do the batteries last during eclipse?"})
    assert answered["isError"] is False
    assert answered["content"][0]["text"].endswith("Sources:\n[1] Orbital Station Handbook")
    assert answered["structuredContent"]["sources"][0]["document_title"] == "Orbital Station Handbook"


def test_memory_tools(test_client: TestClient) -> None:
    assert _call(test_client, "recall_memory", {"query": "deploy target"})["structuredContent"] == {"memories": []}
    stored = _call(test_client, "remember", {"content": "The production deploy target is a Jetson Orin in rack 4.", "importance": 0.8})
    assert stored["isError"] is False and stored["structuredContent"]["id"]
    recalled = _call(test_client, "recall_memory", {"query": "where is the production deploy target"})
    assert "Jetson Orin in rack 4" in recalled["content"][0]["text"]


def test_repeated_memories_do_not_crowd_out_others(test_client: TestClient) -> None:
    for _ in range(6):
        r = test_client.post("/v1/memory", json={"content": "succeeded: build the mathx module", "memory_type": "episodic", "importance": 0.9})
        assert r.status_code in (200, 201), r.text
    _call(test_client, "remember", {"content": "The mathx module is deployed to the staging cluster.", "importance": 0.2})
    recalled = _call(test_client, "recall_memory", {"query": "where is the mathx module deployed", "k": 3})
    texts = [m["content"] for m in recalled["structuredContent"]["memories"]]
    assert texts.count("succeeded: build the mathx module") == 1
    assert "The mathx module is deployed to the staging cluster." in texts


def test_invalid_arguments_are_tool_errors(test_client: TestClient) -> None:
    for name, args in (
        ("search_documents", {}),
        ("remember", {"content": "ok", "importance": 7}),
        ("run_agent", {"goal": "hi"}),
        ("get_run", {"run_id": "nope"}),
    ):
        result = _call(test_client, name, args)
        assert result["isError"] is True and result["content"][0]["text"], name


def test_run_agent_and_get_run(test_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from noesis.config import get_settings

    finished = _call(test_client, "run_agent", {"goal": "Summarise the benefits of unit testing in three bullet points", "wait_seconds": 60})
    data = finished["structuredContent"]
    assert data["status"] in {"succeeded", "needs_review", "failed"} and finished["content"][0]["text"]

    again = _call(test_client, "get_run", {"run_id": data["run_id"]})
    assert again["structuredContent"]["status"] == data["status"]

    monkeypatch.setenv("ALLOW_REGISTRATION", "true")
    get_settings.cache_clear()
    bob = auth_headers(test_client, "bob@example.com")
    hidden = _call(test_client, "get_run", {"run_id": data["run_id"]}, headers=bob)
    assert hidden["isError"] is True and "not found" in hidden["content"][0]["text"]


def test_tool_calls_are_kernel_checked(test_client: TestClient) -> None:
    _call(test_client, "remember", {"content": "Noesis runs on port 8010 on the lab Jetson."})
    spans = test_client.get("/v1/kernel/traces", params={"limit": 20}).json()["data"]["spans"]
    mine = [s for s in spans if str(s.get("agent_id") or "").startswith("mcp-")]
    assert [s["syscall"] for s in mine] == ["memory_write"] and mine[0]["success"]
