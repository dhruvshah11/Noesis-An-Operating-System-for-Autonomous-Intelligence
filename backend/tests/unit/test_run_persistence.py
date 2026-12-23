"""Runs are saved at checkpoints and survive a restart of the API."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import TYPE_CHECKING, Any

from fastapi.testclient import TestClient

from tests.conftest import auth_headers
from tests.unit.test_llm_runtime import GOOD_MODULE, ScriptedChatPort, _files, _routes

if TYPE_CHECKING:
    from collections.abc import Callable

    import pytest

GOAL = "Write a mathx module with an add function and tests"
DONE = {"succeeded", "needs_review", "failed", "cancelled"}


def _boot() -> TestClient:
    from noesis.api.main import create_app
    from noesis.database import sql as _sql

    _sql._engine = None
    _sql._session_factory = None
    return TestClient(create_app(), raise_server_exceptions=False)


def _model_at_startup(monkeypatch: pytest.MonkeyPatch, port: ScriptedChatPort) -> None:
    """Attach ``port`` during startup, as the model probe does, so resumed runs find a model."""
    from noesis.services import llm_setup

    real = llm_setup.configure_llm

    async def with_model(kernel: Any, settings: Any) -> Any:
        status = await real(kernel, settings)
        kernel.register_chat_port(port)
        return status

    monkeypatch.setattr(llm_setup, "configure_llm", with_model)


def _login(client: TestClient) -> None:
    client.headers.update(auth_headers(client, "admin@example.com"))


def _wait(client: TestClient, run_id: str, until: Callable[[dict[str, Any]], bool], timeout_s: float = 20.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        run = client.get(f"/v1/runs/{run_id}").json()["data"]
        if until(run):
            return run
        time.sleep(0.03)
    raise AssertionError(f"condition not reached; last status {run['status']}")


def _row(run_id: str) -> dict[str, Any]:
    from sqlalchemy import text

    from noesis.database.sql import session_scope

    async def go() -> dict[str, Any]:
        async with session_scope() as s:
            row = (
                await s.execute(
                    text("SELECT status, resumes, events_json, outcome_json FROM runs WHERE replace(run_id, '-', '') = :i"),
                    {"i": run_id.replace("-", "")},
                )
            ).one()
            return {"status": row[0], "resumes": row[1], "events": json.loads(row[2]), "outcome": json.loads(row[3]) if row[3] else None}

    return asyncio.run(go())


class GatedPort(ScriptedChatPort):
    """Scripted model whose coding reply waits until the test lets it go."""

    def __init__(self, routes: dict[str, Any], gate: threading.Event, reached: threading.Event) -> None:
        super().__init__(routes)
        self._gate, self._reached = gate, reached

    async def chat(self, messages: Any, **kwargs: Any) -> Any:
        if "coding agent" in str(kwargs.get("system_prompt") or ""):
            self._reached.set()
            while not self._gate.is_set():
                await asyncio.sleep(0.02)
        return await super().chat(messages, **kwargs)


def test_a_finished_run_comes_back_whole_after_a_restart(test_settings: Any) -> None:
    with _boot() as first:
        _login(first)
        first.app.state.kernel.register_chat_port(ScriptedChatPort(_routes([_files(GOOD_MODULE)])))  # type: ignore[attr-defined]
        run_id = first.post("/v1/runs", json={"goal": GOAL}).json()["data"]["run_id"]
        before = _wait(first, run_id, lambda r: r["status"] in DONE)
        assert before["status"] == "succeeded"
    saved = _row(run_id)
    assert saved["status"] == "succeeded" and saved["resumes"] == 0 and saved["outcome"]["final_answer"] == before["outcome"]["final_answer"]
    assert all("outcome" not in e for e in saved["events"] if e["type"] == "run_finished"), "the outcome is stored once, not inside the event too"

    with _boot() as second:
        _login(second)
        after = second.get(f"/v1/runs/{run_id}").json()["data"]
        assert after["status"] == "succeeded", "served from the restored record, not the archive fallback"
        assert after["outcome"]["verdict"] == before["outcome"]["verdict"]
        assert after["outcome"]["orchestration"] == before["outcome"]["orchestration"]
        assert after["steps_done"] == after["steps_total"] == 3
        assert [r["run_id"] for r in second.get("/v1/runs").json()["data"]] == [run_id]
        with second.stream("GET", f"/v1/runs/{run_id}/events") as resp:
            kinds = [json.loads(line[6:])["type"] for line in resp.iter_lines() if line.startswith("data: ") and line != "data: {}"]
        assert kinds[0] == "queued" and "run_finished" in kinds and "resumed" not in kinds


def test_a_run_interrupted_mid_step_continues_after_the_restart(test_settings: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    gate, reached = threading.Event(), threading.Event()
    with _boot() as first:
        _login(first)
        first.app.state.kernel.register_chat_port(GatedPort(_routes([_files(GOOD_MODULE)]), gate, reached))  # type: ignore[attr-defined]
        run_id = first.post("/v1/runs", json={"goal": GOAL}).json()["data"]["run_id"]
        assert reached.wait(15), "the coding step should have started"
        mid = _wait(first, run_id, lambda r: r["steps_done"] == 1)
        assert mid["status"] == "running"
        # leaving the block shuts the API down while the coding step is still waiting for the model

    saved = _row(run_id)
    assert saved["status"] == "running" and saved["outcome"] is None, "an interrupted run is not marked cancelled or failed"
    assert [e["type"] for e in saved["events"]].count("step_finished") == 1
    checkpoint = [e["type"] for e in saved["events"]].index("step_finished")
    closed = [e["stage"]["agent"] for e in saved["events"][:checkpoint] if e["type"] == "agent_finished" and e["stage"]["kind"] == "step"]
    assert closed == ["research"], "the finished step's stage is part of the checkpoint, so a hard kill does not lose it"

    port = ScriptedChatPort(_routes([_files(GOOD_MODULE)]))
    _model_at_startup(monkeypatch, port)
    with _boot() as second:
        _login(second)
        done = _wait(second, run_id, lambda r: r["status"] in DONE)
        assert done["status"] == "succeeded", done.get("error")
        prompts = [system for system, _ in port.calls]
        assert not any("planning agent" in p or "research agent" in p for p in prompts), "the plan and the finished step are not redone"
        assert any("coding agent" in p for p in prompts)
        stages = done["outcome"]["orchestration"]
        titles = [s["title"] for s in stages]
        assert titles.count("Break the goal into steps") == 1 and titles.count("Dispatch the plan to the specialists") == 1
        resumed = next(s for s in stages if s["title"] == "Pick the run up after a restart")
        assert resumed["agent"] == "supervisor" and resumed["summary"] == "1 of 3 step(s) were already finished; continuing with the remaining 2."
        assert [s["agent"] for s in stages if s["kind"] == "step"] == ["research", "coding", "reflection"]
        assert [s["status"] for s in done["outcome"]["steps"]] == ["SUCCESS"] * 3
        assert {"mathx.py", "tests/test_mathx.py"} <= set(done["outcome"]["files"])
    assert _row(run_id)["resumes"] == 1


def test_a_run_interrupted_before_it_had_a_plan_starts_over(test_settings: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlalchemy import text

    from noesis.database.sql import session_scope

    with _boot() as first:
        _login(first)
        first.app.state.kernel.register_chat_port(ScriptedChatPort(_routes([_files(GOOD_MODULE)])))  # type: ignore[attr-defined]
        run_id = first.post("/v1/runs", json={"goal": GOAL}).json()["data"]["run_id"]
        _wait(first, run_id, lambda r: r["status"] in DONE)

    async def rewind() -> None:  # as if the process had died right after the run was queued
        async with session_scope() as s:
            queued = json.dumps([{"type": "queued", "run_id": run_id, "goal": GOAL}])
            await s.execute(text("UPDATE runs SET status = 'planning', outcome_json = NULL, events_json = :e"), {"e": queued})

    asyncio.run(rewind())
    port = ScriptedChatPort(_routes([_files(GOOD_MODULE)]))
    _model_at_startup(monkeypatch, port)
    with _boot() as second:
        _login(second)
        done = _wait(second, run_id, lambda r: r["status"] in DONE)
        assert done["status"] == "succeeded"
        assert any("planning agent" in system for system, _ in port.calls)


def test_a_run_that_keeps_being_interrupted_is_given_up(test_settings: Any) -> None:
    from sqlalchemy import text

    from noesis.database.sql import session_scope

    with _boot() as first:
        _login(first)
        run_id = first.post("/v1/runs", json={"goal": "Summarise the benefits of unit testing"}).json()["data"]["run_id"]
        _wait(first, run_id, lambda r: r["status"] in DONE)

    async def crash_loop() -> None:
        async with session_scope() as s:
            await s.execute(text("UPDATE runs SET status = 'running', resumes = 2, outcome_json = NULL"))

    asyncio.run(crash_loop())
    with _boot() as second:
        _login(second)
        run = second.get(f"/v1/runs/{run_id}").json()["data"]
        assert run["status"] == "failed" and "not resumed again" in run["error"]
    assert _row(run_id)["status"] == "failed"


def test_cancelling_is_still_final(test_settings: Any) -> None:
    gate, reached = threading.Event(), threading.Event()
    with _boot() as first:
        _login(first)
        first.app.state.kernel.register_chat_port(GatedPort(_routes([_files(GOOD_MODULE)]), gate, reached))  # type: ignore[attr-defined]
        run_id = first.post("/v1/runs", json={"goal": GOAL}).json()["data"]["run_id"]
        assert reached.wait(15)
        assert first.post(f"/v1/runs/{run_id}/cancel").status_code == 200
        _wait(first, run_id, lambda r: r["status"] == "cancelled")
    assert _row(run_id)["status"] == "cancelled"
    with _boot() as second:
        _login(second)
        time.sleep(0.3)
        assert second.get(f"/v1/runs/{run_id}").json()["data"]["status"] == "cancelled", "a cancelled run is not resumed"


def test_step_results_round_trip() -> None:
    from uuid import uuid4

    from noesis.services.kernel_services import StepRunResult
    from noesis.types import TaskStatus

    original = StepRunResult(
        step_id=uuid4(), agent_type="coding", status=TaskStatus.FAILED, duration_ms=12.5, result_preview="x", error="boom", index=2, report={"a": 1}
    )
    restored = StepRunResult.from_dict(json.loads(json.dumps(original.to_dict())))
    assert restored == original
