"""Scoped API keys: each key reaches only what its scopes name, at the route and in the kernel."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest

from tests.unit.test_knowledge_api import HANDBOOK, _upload
from tests.unit.test_openai_compat import _attach_model

if TYPE_CHECKING:
    from fastapi.testclient import TestClient


def _key(client: TestClient, *scopes: str, **extra: Any) -> dict[str, str]:
    r = client.post("/v1/auth/api-keys", json={"name": "-".join(scopes) or "full", "scopes": list(scopes) or None, **extra})
    assert r.status_code == 201, r.text
    return {"Authorization": f"Bearer {r.json()['data']['key']}"}


def _tool(client: TestClient, headers: dict[str, str], name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    r = client.post(
        "/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    )
    assert r.status_code == 200, r.text
    return r.json()["result"]


def _chat(client: TestClient, headers: dict[str, str], model: str = "noesis-chat") -> Any:
    body = {"model": model, "messages": [{"role": "user", "content": "How long do the batteries last during eclipse?"}]}
    return client.post("/v1/chat/completions", headers=headers, json=body)


def test_keys_record_their_scopes(test_client: TestClient) -> None:
    created = test_client.post("/v1/auth/api-keys", json={"name": "reader", "scopes": ["memory:read", "documents:read"]}).json()["data"]
    assert created["scopes"] == ["documents:read", "memory:read"] and created["expires_at"] is None
    default = test_client.post("/v1/auth/api-keys", json={"name": "everything"}).json()["data"]
    assert default["scopes"] == ["api"]
    # "api" is full access, so naming narrower scopes next to it adds nothing
    assert test_client.post("/v1/auth/api-keys", json={"name": "both", "scopes": ["api", "chat"]}).json()["data"]["scopes"] == ["api"]

    listing = test_client.get("/v1/auth/api-keys").json()
    assert [k["scopes"] for k in listing["data"]] == [["documents:read", "memory:read"], ["api"], ["api"]]
    assert [s["name"] for s in listing["meta"]["scopes"]] == ["documents:read", "memory:read", "memory:write", "chat", "runs", "api"]

    bad = test_client.post("/v1/auth/api-keys", json={"name": "typo", "scopes": ["documents:write"]})
    assert bad.status_code == 422 and "documents:write" in bad.json()["error"]


def test_scoped_key_cannot_use_the_rest_api(test_client: TestClient) -> None:
    reader = _key(test_client, "documents:read", "memory:read", "memory:write", "chat")
    for method, path in (
        ("GET", "/v1/conversations"),
        ("GET", "/v1/documents"),
        ("GET", "/v1/memory"),
        ("GET", "/v1/kernel/traces"),
        ("GET", "/v1/audit"),
    ):
        r = test_client.request(method, path, headers=reader)
        assert r.status_code == 403 and "'api'" in r.json()["error"], (path, r.text)
    assert test_client.post("/v1/runs", headers=reader, json={"goal": "Summarise unit testing"}).status_code == 403
    assert test_client.get("/api/bench/results", headers=reader).status_code == 403
    assert test_client.get("/v1/auth/me", headers=reader).status_code == 200  # a key may always ask who it is
    assert test_client.get("/v1/models", headers=reader).status_code == 200

    full = _key(test_client)
    assert test_client.get("/v1/conversations", headers=full).status_code == 200
    assert test_client.get("/v1/audit", headers=full).status_code == 200


def test_runs_scope_reaches_runs_only(test_client: TestClient) -> None:
    runner = _key(test_client, "runs")
    started = test_client.post("/v1/runs", headers=runner, json={"goal": "Summarise the benefits of unit testing"})
    assert started.status_code == 202, started.text
    assert test_client.get(f"/v1/runs/{started.json()['data']['run_id']}", headers=runner).status_code == 200
    assert test_client.get("/v1/documents", headers=runner).status_code == 403
    assert _chat(test_client, runner).status_code == 403
    assert _chat(test_client, runner, model="noesis-agent").status_code == 200


def test_mcp_offers_and_runs_only_tools_in_scope(test_client: TestClient) -> None:
    _upload(test_client, "handbook.md", HANDBOOK.encode())
    reader = _key(test_client, "documents:read")
    listed = test_client.post("/mcp", headers=reader, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).json()["result"]["tools"]
    assert [t["name"] for t in listed] == ["search_documents", "list_documents"]

    found = _tool(test_client, reader, "search_documents", {"query": "batteries during eclipse"})
    assert found["isError"] is False and "38 minutes" in found["content"][0]["text"]
    for name, args in (
        ("remember", {"content": "The reader key tried to write."}),
        ("recall_memory", {"query": "anything"}),
        ("run_agent", {"goal": "do something"}),
    ):
        refused = _tool(test_client, reader, name, args)
        assert refused["isError"] is True and "scope" in refused["content"][0]["text"], name
    assert test_client.get("/v1/memory").json()["data"] == [], "nothing may have been written"

    writer = _key(test_client, "memory:write")
    assert _tool(test_client, writer, "remember", {"content": "The writer key stored this."})["isError"] is False
    assert _tool(test_client, writer, "recall_memory", {"query": "what did the writer key store"})["isError"] is True


def test_chat_is_grounded_only_in_what_the_key_may_read(test_client: TestClient) -> None:
    _upload(test_client, "handbook.md", HANDBOOK.encode())
    test_client.post(
        "/v1/memory", json={"content": "The user prefers answers about batteries in minutes.", "memory_type": "semantic", "importance": 0.9}
    )
    port = _attach_model(test_client, answer="I cannot see any documents.")

    chat_only = _chat(test_client, _key(test_client, "chat"))
    assert chat_only.status_code == 200, chat_only.text
    assert chat_only.json()["noesis"] == {"backing_model": port.model, "sources": [], "memories_used": 0}
    assert "38 minutes" not in port.calls[-1][0] and "prefers answers" not in port.calls[-1][0]

    with_documents = _chat(test_client, _key(test_client, "chat", "documents:read"))
    assert "38 minutes" in port.calls[-1][0] and "prefers answers" not in port.calls[-1][0]
    assert with_documents.json()["noesis"]["memories_used"] == 0

    no_chat = _chat(test_client, _key(test_client, "documents:read"))
    assert no_chat.status_code == 403 and no_chat.json()["error"]["code"] == "insufficient_scope"


def test_the_kernel_itself_refuses_what_a_scope_does_not_grant(test_client: TestClient) -> None:
    """Even if route code forgot a check, the per-request agent lacks the capability."""
    from noesis.services.assistant import kernel_session

    kernel = test_client.app.state.kernel  # type: ignore[attr-defined]

    async def scenario() -> tuple[int, str]:
        async with kernel_session(kernel, user_id="u-1", kind="probe", scopes=frozenset({"documents:read"}), actor="api_key:nsk_test") as session:
            hits = await session.search_documents("batteries")
            try:
                await session.store_memory("should never be stored")
            except PermissionError as exc:
                return len(hits), str(exc)
        return len(hits), "not refused"

    hits, refusal = asyncio.run(scenario())
    assert hits == 0 and "memory_write" in refusal.lower()
    spans = [s for s in kernel.dump_recent_spans(limit=10) if str(s.get("agent_id") or "").startswith("probe-")]
    assert [(s["syscall"], s["denied"]) for s in spans] == [("rag_search", False), ("memory_write", True)]


def test_expired_keys_stop_working(test_client: TestClient) -> None:
    from sqlalchemy import update

    from noesis.database.models import ApiKey
    from noesis.database.sql import session_scope

    r = test_client.post("/v1/auth/api-keys", json={"name": "short-lived", "expires_in_days": 30})
    created = r.json()["data"]
    expires = datetime.fromisoformat(created["expires_at"])
    assert timedelta(days=29) < expires - datetime.now(UTC) < timedelta(days=31)
    headers = {"Authorization": f"Bearer {created['key']}"}
    assert test_client.get("/v1/conversations", headers=headers).status_code == 200

    async def expire() -> None:
        async with session_scope() as s:
            await s.execute(update(ApiKey).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))

    asyncio.run(expire())
    refused = test_client.get("/v1/conversations", headers=headers)
    assert refused.status_code == 401 and "expired" in refused.json()["error"]
    assert test_client.post("/v1/auth/api-keys", json={"name": "never", "expires_in_days": 0}).status_code == 422


@pytest.mark.parametrize(("stored", "expected"), [("api", 6), ("chat runs", 2), ("", 6), ("chat bogus", 1)])
def test_effective_scopes(stored: str, expected: int) -> None:
    from noesis.services.api_keys import effective_scopes

    assert len(effective_scopes(stored)) == expected
