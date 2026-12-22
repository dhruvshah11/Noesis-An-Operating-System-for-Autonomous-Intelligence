"""OpenAI-compatible API (/v1/models, /v1/chat/completions) over HTTP."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from tests.conftest import auth_headers
from tests.unit.test_knowledge_api import HANDBOOK, _upload
from tests.unit.test_llm_runtime import ScriptedChatPort

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    import pytest
    from fastapi.testclient import TestClient

    from noesis.types import ChatMessage


class StreamingPort(ScriptedChatPort):
    """Scripted model that also streams, three words at a time."""

    async def chat_stream(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: list[dict] | None = None,
        tool_choice: str | dict | None = None,
        system_prompt: str | None = None,
        **override_kwargs: object,
    ) -> AsyncIterator[str]:
        response = await self.chat(messages, system_prompt=system_prompt)
        words = response.content.split(" ")
        for i in range(0, len(words), 3):
            yield " ".join(words[i : i + 3]) + (" " if i + 3 < len(words) else "")


def _attach_model(client: TestClient, answer: str = "Batteries last up to 38 minutes during eclipse [1].") -> StreamingPort:
    port = StreamingPort({"You are Noesis": lambda _prompt: answer})
    client.app.state.kernel.register_chat_port(port)  # type: ignore[attr-defined]
    return port


def _chat(client: TestClient, content: str, model: str = "noesis-chat", **extra: Any) -> Any:
    return client.post("/v1/chat/completions", json={"model": model, "messages": [{"role": "user", "content": content}], **extra})


def _sse(resp: Any) -> list[Any]:
    frames = [line[len("data: ") :] for line in resp.text.splitlines() if line.startswith("data: ")]
    assert frames[-1] == "[DONE]"
    return [json.loads(f) for f in frames[:-1]]


def test_models_are_listed(test_client: TestClient) -> None:
    body = test_client.get("/v1/models").json()
    assert body["object"] == "list"
    assert [m["id"] for m in body["data"]] == ["noesis-chat", "noesis-agent"]
    assert test_client.get("/v1/models/noesis-agent").json()["object"] == "model"
    assert test_client.get("/v1/models/gpt-4o").status_code == 404


def test_requires_authentication(test_client: TestClient) -> None:
    test_client.headers.pop("Authorization")
    assert test_client.get("/v1/models").status_code == 401
    assert _chat(test_client, "hello there").status_code == 401


def test_errors_use_the_openai_shape(test_client: TestClient) -> None:
    r = _chat(test_client, "hello there", model="gpt-4o")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "model_not_found" and "noesis-chat" in r.json()["error"]["message"]

    r = test_client.post("/v1/chat/completions", json={"model": "noesis-chat", "messages": [{"role": "system", "content": "be brief"}]})
    assert r.status_code == 400 and r.json()["error"]["param"] == "messages"

    r = _chat(test_client, "hello there")  # no model attached in unit tests
    assert r.status_code == 503 and r.json()["error"]["code"] == "model_unavailable"


def test_chat_is_grounded_in_the_callers_documents(test_client: TestClient) -> None:
    doc = _upload(test_client, "handbook.md", HANDBOOK.encode())
    port = _attach_model(test_client)

    r = _chat(test_client, "How long do the batteries last during eclipse?", temperature=0.1, max_tokens=200, top_p=0.9)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["object"] == "chat.completion" and body["model"] == "noesis-chat"
    message = body["choices"][0]["message"]
    assert message["role"] == "assistant" and body["choices"][0]["finish_reason"] == "stop"
    assert message["content"].startswith("Batteries last up to 38 minutes during eclipse [1].")
    assert message["content"].endswith("Sources:\n[1] Orbital Station Handbook")
    assert body["noesis"]["sources"] == [
        {
            "index": 1,
            "document_id": doc["id"],
            "document_title": "Orbital Station Handbook",
            "chunk_index": body["noesis"]["sources"][0]["chunk_index"],
        }
    ]
    assert body["usage"]["total_tokens"] == body["usage"]["prompt_tokens"] + body["usage"]["completion_tokens"] > 0

    system, prompt = port.calls[-1]
    assert "38 minutes" in system and "[1] Orbital Station Handbook" in system
    assert prompt == "How long do the batteries last during eclipse?"


def test_uncited_sources_are_not_listed(test_client: TestClient) -> None:
    _upload(test_client, "handbook.md", HANDBOOK.encode())
    _attach_model(test_client, answer="Paris is the capital of France.")
    body = _chat(test_client, "What is the capital of France?").json()
    assert body["choices"][0]["message"]["content"] == "Paris is the capital of France."
    assert body["noesis"]["sources"] == []


def test_history_system_text_and_memories_reach_the_model(test_client: TestClient) -> None:
    r = test_client.post("/v1/memory", json={"content": "The user's favourite editor is Helix.", "memory_type": "semantic", "importance": 0.9})
    assert r.status_code in (200, 201), r.text
    port = _attach_model(test_client, answer="Helix.")
    messages = [
        {"role": "system", "content": "Answer in one word."},
        {"role": "user", "content": "Hi"},
        {"role": "assistant", "content": "Hello!"},
        {"role": "user", "content": [{"type": "text", "text": "Which editor is my favourite editor?"}]},
    ]
    r = test_client.post("/v1/chat/completions", json={"model": "noesis-chat", "messages": messages})
    assert r.status_code == 200, r.text
    assert r.json()["noesis"]["memories_used"] == 1
    system, prompt = port.calls[-1]
    assert "Answer in one word." in system and "favourite editor is Helix" in system
    assert prompt == "Which editor is my favourite editor?"


def test_documents_of_other_users_are_never_used(test_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from noesis.config import get_settings

    _upload(test_client, "handbook.md", HANDBOOK.encode())
    monkeypatch.setenv("ALLOW_REGISTRATION", "true")
    get_settings.cache_clear()
    bob = auth_headers(test_client, "bob@example.com")
    port = _attach_model(test_client, answer="I have no documents about that.")

    r = test_client.post(
        "/v1/chat/completions",
        headers=bob,
        json={"model": "noesis-chat", "messages": [{"role": "user", "content": "How long do the batteries last?"}]},
    )
    assert r.status_code == 200, r.text
    assert r.json()["noesis"]["sources"] == []
    assert "38 minutes" not in port.calls[-1][0] and "Sources from the user's documents" not in port.calls[-1][0]


def test_streaming_chat(test_client: TestClient) -> None:
    _upload(test_client, "handbook.md", HANDBOOK.encode())
    _attach_model(test_client)
    r = _chat(test_client, "How long do the batteries last during eclipse?", stream=True, stream_options={"include_usage": True})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    events = _sse(r)
    assert all(e["object"] == "chat.completion.chunk" and e["model"] == "noesis-chat" for e in events)
    assert events[0]["choices"][0]["delta"] == {"role": "assistant", "content": ""}
    deltas = [e["choices"][0]["delta"].get("content", "") for e in events if e["choices"]]
    assert len([d for d in deltas if d]) >= 3, "the answer should arrive in several chunks"
    assert "".join(deltas) == "Batteries last up to 38 minutes during eclipse [1].\n\nSources:\n[1] Orbital Station Handbook"
    assert [e["choices"][0]["finish_reason"] for e in events if e["choices"]][-1] == "stop"
    assert events[-1]["choices"] == [] and events[-1]["usage"]["completion_tokens"] > 0


def test_model_calls_go_through_the_kernel(test_client: TestClient) -> None:
    _attach_model(test_client, answer="Hello.")
    assert _chat(test_client, "Say hello please").status_code == 200
    assert _chat(test_client, "Say hello again", stream=True).status_code == 200
    spans = test_client.get("/v1/kernel/traces", params={"limit": 50}).json()["data"]["spans"]
    mine = [s for s in spans if str(s.get("agent_id") or "").startswith("assistant-")]
    assert [s["syscall"] for s in mine].count("model_chat") == 2
    assert {"rag_search", "memory_search", "model_chat"} <= {s["syscall"] for s in mine}
    assert all(s["success"] and not s["denied"] for s in mine)
    # per-request agents are released again
    assert not [k for k in test_client.app.state.kernel._agents if k[0].startswith("assistant-")]  # type: ignore[attr-defined]


def test_agent_model_runs_the_pipeline(test_client: TestClient) -> None:
    r = _chat(test_client, "Summarise the benefits of unit testing in three bullet points", model="noesis-agent")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["model"] == "noesis-agent" and body["choices"][0]["message"]["content"]
    assert body["noesis"]["status"] in {"succeeded", "needs_review", "failed"}
    run = test_client.get(f"/v1/runs/{body['noesis']['run_id']}").json()["data"]
    assert run["goal"].startswith("Summarise the benefits") and run["status"] == body["noesis"]["status"]


def test_agent_model_streams_progress_then_the_answer(test_client: TestClient) -> None:
    r = _chat(test_client, "Summarise the benefits of unit testing in three bullet points", model="noesis-agent", stream=True)
    assert r.status_code == 200
    events = _sse(r)
    progress = "".join(e["choices"][0]["delta"].get("reasoning_content", "") for e in events if e["choices"])
    answer = "".join(e["choices"][0]["delta"].get("content", "") for e in events if e["choices"])
    assert "Plan:" in progress and "Step 1/" in progress
    assert answer.strip()
    assert events[-1]["choices"][0]["finish_reason"] == "stop"
