"""Scripted Ollama-compatible server for demos, UI work and end-to-end tests.

It speaks the subset of the Ollama HTTP API Noesis uses (``/api/tags``,
``/api/chat``, ``/api/embeddings``) and answers deterministically by looking
at the agent's system prompt.  It is NOT a language model: plans and code are
canned (an ``add`` function with tests), so the full pipeline — planner,
kernel syscalls, coding agent + pytest, reflection, critic, executor, RAG,
memory — can be exercised on machines without a GPU.

Run::

    python scripts/fake_ollama.py --port 11434
    DEFAULT_MODEL=fake-coder EMBEDDING_MODEL=fake-embed uvicorn noesis.api.main:app
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

CHAT_MODEL = "fake-coder"
EMBED_MODEL = "fake-embed"
CHAT_DELAY_S = 0.0  # set with --delay
DIMS = 768

MODULE = '''"""Small arithmetic helpers."""


def add(a: float, b: float) -> float:
    """Return the sum of a and b."""
    return a + b


def mean(values: list[float]) -> float:
    """Arithmetic mean; raises ValueError on an empty list."""
    if not values:
        raise ValueError("mean() of empty list")
    return sum(values) / len(values)
'''

TESTS = """import pytest

from mathx import add, mean


def test_add():
    assert add(2, 3) == 5


def test_mean():
    assert mean([1, 2, 3, 4]) == 2.5


def test_mean_empty():
    with pytest.raises(ValueError):
        mean([])
"""


def _plan(goal: str) -> dict[str, Any]:
    g = goal.lower()
    steps: list[dict[str, Any]] = []
    if any(w in g for w in ("document", "handbook", "my notes", "uploaded", "according to")):
        steps.append({"agent": "rag", "description": f"Find what the user's documents say: {goal[:120]}", "depends_on": []})
    if any(w in g for w in ("remember", "recall", "last time", "preference")):
        steps.append({"agent": "memory", "description": "Recall relevant memories for the goal", "depends_on": []})
    if any(w in g for w in ("code", "function", "module", "implement", "python", "script", "test")):
        steps.append({"agent": "research", "description": "Outline the approach and edge cases", "depends_on": []})
        steps.append({"agent": "coding", "description": "Write mathx.py with add() and mean() plus pytest tests", "depends_on": [len(steps) - 1]})
    if not steps:
        steps.append({"agent": "research", "description": f"Answer: {goal[:160]}", "depends_on": []})
    return {"reasoning": "Scripted plan from fake_ollama.", "steps": steps}


def _respond(system: str, prompt: str) -> str:
    s = system.lower()
    if "planning agent" in s:
        goal = re.search(r"Goal:\s*(.+)", prompt)
        return json.dumps(_plan(goal.group(1) if goal else prompt))
    if "coding agent" in s:
        return json.dumps(
            {
                "summary": "Implemented add() and mean() with pytest tests.",
                "files": [{"path": "mathx.py", "content": MODULE}, {"path": "tests/test_mathx.py", "content": TESTS}],
            }
        )
    if "research agent" in s:
        return (
            "**Approach.** Keep the functions pure and typed; validate the empty-list case for `mean`.\n\n"
            "- `add(a, b)` returns `a + b`\n- `mean(values)` divides the sum by the count and raises `ValueError` when empty\n\n"
            "_No external sources were consulted (scripted demo model)._"
        )
    if "you are noesis, a helpful assistant" in s:  # grounded chat (OpenAI-compatible endpoint, MCP "ask")
        first = re.search(r"\[1\] ([^\n]*)\n(.+?)(?:\n\n\[2\]|\Z)", system, re.S)
        if first:
            snippet = first.group(2).strip()[:300].replace("\n", " ")
            return f"According to {first.group(1).strip()}: {snippet} [1]"
        remembered = re.search(r"What you remember about this user:\n- ([^\n]+)", system)
        if remembered:
            return f"From what I remember: {remembered.group(1).strip()}"
        return f"(scripted demo model) You said: {prompt[:200]}"
    if "using only the passages" in s:
        first = re.search(r"\[1\][^\n]*\n(.+?)(?:\n\n\[2\]|\Z)", prompt, re.S)
        snippet = (first.group(1).strip()[:300] if first else "the passages do not answer this").replace("\n", " ")
        return f"According to your documents: {snippet} [1]"
    if "reflection agent" in s:
        return json.dumps(
            {"confidence": 0.86, "summary": "The work addresses the goal; tests cover the edge case.", "issues": [], "replan_steps": []}
        )
    if "critic agent" in s:
        return json.dumps(
            {
                "scores": {"structure": 0.85, "clarity": 0.9, "citation_support": 0.9, "completeness": 0.85, "correctness": 0.9},
                "praise": ["Clear and complete"],
                "improvements": [],
            }
        )
    if "judge agent" in s:
        ids = re.findall(r"^\[([^\]]+)\]", prompt, re.M)
        return json.dumps(
            {
                "ranking": [
                    {"id": i, "score": round(0.9 - 0.1 * n, 2), "strengths": [], "weaknesses": [], "rationale": "scripted"} for n, i in enumerate(ids)
                ]
            }
        )
    if "tool agent" in s:
        return json.dumps({"calls": [{"name": "python_sandbox", "args": {"code": "sum(range(10))"}}]})
    if "summarise which of these remembered facts" in s:
        return "- " + "\n- ".join(line.split(") ", 1)[-1] for line in prompt.splitlines() if line.startswith("- ("))[:3]
    if "write the final answer" in s:
        files = re.search(r"Files written in this run: (.+)", prompt)
        body = "Here is what Noesis did:\n\n"
        for block in re.findall(r"### (\w+) — (\w+)\n(.+?)(?=\n### |\Z)", prompt, re.S):
            body += f"- **{block[0]}** ({block[1].lower()}): {block[2].strip().splitlines()[0][:200]}\n"
        if files:
            body += f"\nFiles written: `{files.group(1)}` — the pytest suite passes."
        return body
    return "OK."


def _embed(text: str) -> list[float]:
    vec = [0.0] * DIMS
    for tok in re.findall(r"\w+", text.lower()):
        h = int(hashlib.md5(tok.encode()).hexdigest(), 16)
        vec[h % DIMS] += 1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:  # quiet
        return

    def _json(self, body: dict[str, Any]) -> None:
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _ndjson(self, text: str, model: str) -> None:
        """Ollama's streaming format: one JSON object per line, a few words each."""
        words = re.findall(r"\S+\s*", text) or [""]
        groups = ["".join(words[i : i + 3]) for i in range(0, len(words), 3)]
        lines: list[dict[str, Any]] = [{"model": model, "message": {"role": "assistant", "content": g}, "done": False} for g in groups]
        lines.append({"model": model, "message": {"role": "assistant", "content": ""}, "done": True, "eval_count": max(1, len(text) // 4)})
        raw = "".join(json.dumps(line) + "\n" for line in lines).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path.startswith("/api/tags"):
            self._json({"models": [{"name": f"{CHAT_MODEL}:latest"}, {"name": f"{EMBED_MODEL}:latest"}]})
        else:
            self.send_error(404)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        if self.path.startswith("/api/chat"):
            if CHAT_DELAY_S > 0:  # lets a demo show the agents at work
                time.sleep(CHAT_DELAY_S)
            msgs = body.get("messages") or []
            system = next((m.get("content", "") for m in msgs if m.get("role") == "system"), "")
            prompt = next((m.get("content", "") for m in reversed(msgs) if m.get("role") == "user"), "")
            text = _respond(system, prompt)
            if body.get("stream"):
                self._ndjson(text, str(body.get("model", CHAT_MODEL)))
                return
            self._json(
                {
                    "model": body.get("model", CHAT_MODEL),
                    "message": {"role": "assistant", "content": text},
                    "done": True,
                    "prompt_eval_count": max(1, len(prompt) // 4),
                    "eval_count": max(1, len(text) // 4),
                }
            )
        elif self.path.startswith("/api/embeddings"):
            self._json({"embedding": _embed(str(body.get("prompt") or ""))})
        else:
            self.send_error(404)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=11434)
    ap.add_argument("--delay", type=float, default=0.0, help="Seconds to wait before each chat reply (to watch a run unfold).")
    args = ap.parse_args()
    global CHAT_DELAY_S
    CHAT_DELAY_S = max(0.0, args.delay)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"fake_ollama listening on http://{args.host}:{args.port} (models: {CHAT_MODEL}, {EMBED_MODEL})", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
