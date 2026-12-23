"""Knowledge base + memory over HTTP, and the RAG agent inside a real run."""

from __future__ import annotations

import io
import json
import time
from typing import TYPE_CHECKING, Any

from tests.unit.test_llm_runtime import ScriptedChatPort

if TYPE_CHECKING:
    from fastapi.testclient import TestClient

HANDBOOK = """# Orbital Station Handbook

## Power
The station's primary power comes from four gallium-arsenide solar wings rated at 120 kW combined.
During eclipse the station draws on lithium-titanate batteries for up to 38 minutes.

## Life support
Oxygen is produced by electrolysis of recycled water in the Elektron unit.
Carbon dioxide scrubbing uses regenerable amine beds that cycle every 10 minutes.

## Docking
Visiting vehicles approach along the R-bar and must hold at the 200 metre keep-out sphere for go/no-go.
"""


def _data(resp: Any) -> Any:
    body = resp.json()
    assert body["ok"] is True, body
    return body["data"]


def _upload(client: TestClient, name: str, content: bytes, mime: str = "text/markdown", headers: dict[str, str] | None = None) -> dict[str, Any]:
    resp = client.post("/v1/documents/upload", files={"file": (name, io.BytesIO(content), mime)}, headers=headers or {})
    assert resp.status_code == 201, resp.text
    return _data(resp)


def test_upload_chunks_and_search_with_citations(test_client: TestClient) -> None:
    doc = _upload(test_client, "handbook.md", HANDBOOK.encode())
    assert doc["ingestion_status"] == "ready"
    assert doc["chunk_count"] >= 1
    assert doc["title"] == "Orbital Station Handbook"

    hits = _data(test_client.post("/v1/documents/search", json={"query": "how long can the batteries last during eclipse", "k": 3}))
    assert hits, "expected at least one hit"
    top = hits[0]
    assert "38 minutes" in top["text"]
    assert top["document_id"] == doc["id"]
    assert top["document_title"] == "Orbital Station Handbook"
    assert top["bm25_rank"] == 1 and 0 < top["score"] <= 1

    detail = _data(test_client.get(f"/v1/documents/{doc['id']}"))
    assert detail["chunks"] and detail["chunks"][0]["index"] == 0
    listed = _data(test_client.get("/v1/documents"))
    assert [d["id"] for d in listed] == [doc["id"]]

    assert _data(test_client.delete(f"/v1/documents/{doc['id']}"))["deleted"] is True
    assert test_client.get(f"/v1/documents/{doc['id']}").status_code == 404
    assert _data(test_client.post("/v1/documents/search", json={"query": "batteries eclipse"})) == []


def test_create_document_from_text(test_client: TestClient) -> None:
    resp = test_client.post("/v1/documents", json={"title": "notes", "content": "Kubernetes pods are scheduled onto nodes by the kube-scheduler."})
    assert resp.status_code == 201
    hits = _data(test_client.post("/v1/documents/search", json={"query": "who schedules pods"}))
    assert hits and "kube-scheduler" in hits[0]["text"]


def test_docx_upload_is_parsed(test_client: TestClient) -> None:
    import docx

    d = docx.Document()
    d.add_heading("Quarterly Plan", level=1)
    d.add_paragraph("The migration to PostgreSQL 17 finishes in March.")
    buf = io.BytesIO()
    d.save(buf)
    doc = _upload(test_client, "plan.docx", buf.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    assert doc["ingestion_status"] == "ready"
    hits = _data(test_client.post("/v1/documents/search", json={"query": "when does the postgresql migration finish"}))
    assert hits and "March" in hits[0]["text"]


def test_empty_and_binary_uploads_are_handled(test_client: TestClient) -> None:
    r = test_client.post("/v1/documents/upload", files={"file": ("empty.txt", io.BytesIO(b""), "text/plain")})
    assert r.status_code == 422
    doc = _upload(test_client, "blank.txt", b"   \n  ", "text/plain")
    assert doc["ingestion_status"] == "failed" and doc["chunk_count"] == 0


def test_documents_are_private(test_client: TestClient, monkeypatch: Any) -> None:
    from noesis.config import get_settings
    from tests.conftest import auth_headers

    doc = _upload(test_client, "handbook.md", HANDBOOK.encode())
    monkeypatch.setenv("ALLOW_REGISTRATION", "true")
    get_settings.cache_clear()
    eve = auth_headers(test_client, "eve@example.com")
    assert test_client.get(f"/v1/documents/{doc['id']}", headers=eve).status_code == 404
    assert test_client.delete(f"/v1/documents/{doc['id']}", headers=eve).status_code == 404
    assert _data(test_client.get("/v1/documents", headers=eve)) == []
    assert _data(test_client.post("/v1/documents/search", json={"query": "solar wings"}, headers=eve)) == []


def test_memory_store_query_delete(test_client: TestClient) -> None:
    a = _data(test_client.post("/v1/memory", json={"content": "The user prefers Rust for systems code.", "importance": 0.9}))
    _data(test_client.post("/v1/memory", json={"content": "Weekly sync happens on Thursdays at 10:00.", "memory_type": "episodic"}))
    hits = _data(test_client.post("/v1/memory/query", json={"content": "which language does the user like for systems programming"}))
    assert hits[0]["id"] == a["id"]
    assert hits[0]["access_count"] == 1 or hits[0]["access_count"] == 0
    listed = _data(test_client.get("/v1/memory"))
    assert len(listed) == 2
    assert len(_data(test_client.get("/v1/memory?memory_type=episodic"))) == 1
    assert "embedding" not in json.dumps(listed)
    assert _data(test_client.delete(f"/v1/memory/{a['id']}"))["deleted"] is True
    assert test_client.delete(f"/v1/memory/{a['id']}").status_code == 404


def _routes_for_rag() -> dict[str, Any]:
    return {
        "planning agent": lambda _p: json.dumps(
            {
                "reasoning": "answer from docs",
                "steps": [{"agent": "rag", "description": "How long can the station run on batteries in eclipse?", "depends_on": []}],
            }
        ),
        "using ONLY the passages": lambda p: (
            "The batteries last up to 38 minutes during eclipse [1]." if "38 minutes" in p else "Not in the passages."
        ),
        "reflection agent": lambda _p: json.dumps({"confidence": 0.9, "summary": "grounded", "issues": [], "replan_steps": []}),
        "critic agent": lambda _p: json.dumps(
            {
                "scores": {"structure": 0.9, "clarity": 0.9, "citation_support": 0.95, "completeness": 0.9, "correctness": 0.95},
                "praise": [],
                "improvements": [],
            }
        ),
        "You are Noesis. Write the final answer": lambda _p: "During eclipse the station can run on its batteries for up to 38 minutes [1].",
    }


def test_run_answers_from_uploaded_document_and_remembers(test_client: TestClient) -> None:
    _upload(test_client, "handbook.md", HANDBOOK.encode())
    kernel = test_client.app.state.kernel
    port = ScriptedChatPort(_routes_for_rag())
    kernel.register_chat_port(port)
    try:
        run_id = _data(test_client.post("/v1/runs", json={"goal": "Using my handbook, how long can the station run on batteries?"}))["run_id"]
        deadline = time.time() + 30
        run: dict[str, Any] = {}
        while time.time() < deadline:
            run = _data(test_client.get(f"/v1/runs/{run_id}"))
            if run["status"] in {"succeeded", "needs_review", "failed"}:
                break
            time.sleep(0.1)
    finally:
        kernel._chat_port = None
    outcome = run["outcome"]
    rag = next(s for s in outcome["steps"] if s["agent_type"] == "rag")
    assert rag["status"] == "SUCCESS", rag
    assert rag["report"]["mode"] == "llm"
    assert "38 minutes" in rag["report"]["summary"]
    assert rag["report"]["cited_sources"] == ["Orbital Station Handbook"]
    assert any("38 minutes" in c["text"] for c in rag["report"]["chunks"])
    assert run["status"] == "succeeded", outcome["verdict"]
    # RAG retrieval crossed the kernel boundary.
    spans = _data(test_client.get("/v1/kernel/traces?limit=500"))["spans"]
    assert any(s.get("syscall") == "rag_search" and s.get("success") for s in spans)
    # The finished run was stored as an episodic memory.
    mems = _data(test_client.get("/v1/memory?memory_type=episodic"))
    assert any("38 minutes" in m["content"] for m in mems)


class _CountingEmbedder:
    """Stands in for the embedding model and counts round trips."""

    model = "count-embed"

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        return [[float(len(t) % 7), float(t.count("e")), 1.0] for t in texts]


def test_a_question_is_embedded_once_however_many_agents_search_with_it(test_client: TestClient) -> None:
    from noesis.services.knowledge import QUERY_CACHE_SIZE, KnowledgeService

    knowledge: KnowledgeService = test_client.app.state.knowledge  # type: ignore[attr-defined]
    embedder = _CountingEmbedder()
    knowledge.set_embedder(embedder)
    _upload(test_client, "leave.md", b"# Leave policy\n\nEmployees get twenty days of annual leave each year.\n")
    test_client.post("/v1/memory", json={"content": "The team prefers pytest for tests."})
    stored = len(embedder.calls)

    question = "How many days of annual leave do employees get?"
    first = test_client.post("/v1/documents/search", json={"query": question}).json()["data"]
    assert _data(test_client.post("/v1/memory/query", json={"content": question}))
    test_client.post("/v1/documents/search", json={"query": question})
    assert first and embedder.calls[stored:] == [[question]], "three searches, one round trip to the embedding model"

    test_client.post("/v1/documents/search", json={"query": "pytest"})
    assert len(embedder.calls) == stored + 2, "a different question is embedded"

    other = _CountingEmbedder()
    knowledge.set_embedder(other)  # a different model: earlier vectors must not be reused
    test_client.post("/v1/documents/search", json={"query": question})
    assert other.calls == [[question]]
    assert QUERY_CACHE_SIZE == 256 and len(knowledge._query_vectors) == 1
