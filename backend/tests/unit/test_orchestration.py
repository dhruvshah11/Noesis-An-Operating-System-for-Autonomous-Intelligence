"""All twelve agent types take part in a run, each doing real work, and every stage is announced."""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any

from noesis.agents.core import AgentRunContext, JudgeAgent, OrchestratorAgent, SupervisorAgent
from noesis.kernel.capabilities import Capability, CapabilityOp
from noesis.services.kernel_services import mint_token
from noesis.services.orchestration import ROSTER
from noesis.tools import ToolRegistry
from noesis.types import AgentType, ExecutionPlan, PlanStep, TaskStatus
from tests.unit.test_knowledge_api import HANDBOOK, _upload
from tests.unit.test_llm_runtime import BUGGY_MODULE, GOOD_MODULE, ScriptedChatPort, _files, _routes

if TYPE_CHECKING:
    from fastapi.testclient import TestClient

GOAL = "Write a mathx module with an add function and tests"
ALL = tuple(Capability(op=op) for op in CapabilityOp)


def _ctx() -> AgentRunContext:
    return AgentRunContext(token=mint_token(subject="test"), capabilities=ALL, tools=ToolRegistry())


def _run(client: TestClient, goal: str = GOAL, routes: dict[str, Any] | None = None) -> dict[str, Any]:
    port = ScriptedChatPort(routes or _routes([_files(GOOD_MODULE)]))
    client.app.state.kernel.register_chat_port(port)  # type: ignore[attr-defined]
    started = client.post("/v1/runs", json={"goal": goal})
    assert started.status_code == 202, started.text
    run_id = started.json()["data"]["run_id"]
    for _ in range(300):
        detail = client.get(f"/v1/runs/{run_id}").json()["data"]
        if detail["status"] in {"succeeded", "needs_review", "failed", "cancelled"}:
            return {**detail, "_port": port}
        time.sleep(0.05)
    raise AssertionError("the run did not finish")


def _stages(run: dict[str, Any]) -> list[dict[str, Any]]:
    return run["outcome"]["orchestration"]


# ---------------------------------------------------------------------------
# A whole run
# ---------------------------------------------------------------------------


def test_every_agent_type_takes_part_in_a_run(test_client: TestClient) -> None:
    run = _run(test_client)
    assert run["status"] == "succeeded", run["outcome"]["verdict"]
    stages = _stages(run)
    assert {s["agent"] for s in stages} == set(ROSTER) and len(ROSTER) == 12
    assert all(s["status"] in {"done", "skipped"} for s in stages), [(s["agent"], s["status"], s["summary"]) for s in stages]
    assert all(s["summary"] and s["title"] for s in stages)
    # the run moves through its phases in order
    order = ["context", "plan", "work", "review", "close"]
    seen = [s["phase"] for s in stages]
    assert seen == sorted(seen, key=order.index)
    assert [(s["agent"], s["kind"]) for s in stages[:4]] == [("memory", "stage"), ("rag", "stage"), ("planner", "stage"), ("orchestrator", "stage")]
    assert stages[-1]["agent"] == "supervisor"


def test_each_stage_reports_what_actually_happened(test_client: TestClient) -> None:
    run = _run(test_client)
    by_title = {s["title"]: s for s in _stages(run)}
    assert by_title["Recall what is already known"]["summary"] == "Nothing relevant is remembered yet."
    assert by_title["Check the user's documents"]["status"] == "skipped", "no documents were uploaded"
    assert by_title["Break the goal into steps"]["summary"] == "3 step(s): research → coding → reflection."
    assert by_title["Dispatch the plan to the specialists"]["summary"] == "Dispatching 3 step(s) in 3 wave(s): research → coding → reflection."
    assert by_title["Take stock of the workspace"]["summary"] == "2 file(s) in the workspace; this run wrote 2."
    assert by_title["Write the final answer"]["summary"] == "Wrote the answer with the model."
    assert "Chose 'model' of 2 candidate answer(s)" in by_title["Check the answer against what was done"]["summary"]
    assert by_title["Score the answer"]["summary"].startswith("Overall quality 0.")
    assert by_title["Decide whether to sign off"]["summary"] == "Verdict: signoff."
    assert by_title["Remember this run"]["summary"] == "Stored an episodic memory of this run."
    assert by_title["Report on the run"]["summary"].startswith("Supervised 14 agent(s): 3 of 3 step(s) succeeded; slowest was")
    steps = [s for s in _stages(run) if s["kind"] == "step"]
    assert [(s["agent"], s["phase"], s["status"]) for s in steps] == [
        ("research", "work", "done"),
        ("coding", "work", "done"),
        ("reflection", "review", "done"),
    ]
    assert steps[1]["step_id"] == run["outcome"]["steps"][1]["step_id"]


def test_stages_are_announced_live_in_order(test_client: TestClient) -> None:
    run = _run(test_client)
    with test_client.stream("GET", f"/v1/runs/{run['run_id']}/events") as resp:
        events = [json.loads(line[6:]) for line in resp.iter_lines() if line.startswith("data: ") and line != "data: {}"]
    started = [e["stage"] for e in events if e["type"] == "agent_started"]
    finished = [e["stage"] for e in events if e["type"] == "agent_finished"]
    assert [s["id"] for s in started] == [s["id"] for s in finished] == [s["id"] for s in _stages(run)]
    assert all(s["status"] == "running" and not s["summary"] for s in started)
    assert [s["summary"] for s in finished] == [s["summary"] for s in _stages(run)]
    kinds = [e["type"] for e in events]
    assert kinds.index("planning") < kinds.index("agent_started") < kinds.index("run_started") < kinds.index("run_finished")


def test_the_supporting_agents_cost_no_extra_model_calls(test_client: TestClient) -> None:
    """Planner, the three plan steps, the answer and the critic call the model; the other agents work without it."""
    run = _run(test_client)
    prompts = [system.split(".")[0][:40] for system, _ in run["_port"].calls]
    assert len(prompts) == 6, prompts
    spans = test_client.get("/v1/kernel/traces", params={"limit": 200}).json()["data"]["spans"]
    by_agent: dict[str, set[str]] = {}
    for span in spans:
        by_agent.setdefault(str(span["agent_id"]).split("-")[0], set()).add(span["syscall"])
    assert by_agent["memory"] == {"memory_search", "memory_write"}
    assert by_agent["rag"] == {"rag_search"}
    assert by_agent["tool"] == {"tool_invoke"}
    assert "model_chat" in by_agent["planner"] and "model_chat" in by_agent["critic"] and "model_chat" in by_agent["executor"]
    assert all(s["success"] for s in spans)


def test_memory_and_documents_feed_the_planner(test_client: TestClient) -> None:
    _upload(test_client, "handbook.md", HANDBOOK.encode())
    test_client.post("/v1/memory", json={"content": "The user wants every mathx module to be typed.", "memory_type": "semantic", "importance": 0.9})
    run = _run(test_client, goal="Write a mathx module for the station power budget in the handbook")
    by_title = {s["title"]: s for s in _stages(run)}
    assert by_title["Recall what is already known"]["summary"] == "Recalled 1 relevant memory."
    assert "Orbital Station Handbook" in by_title["Check the user's documents"]["summary"]
    planner_prompt = next(prompt for system, prompt in run["_port"].calls if "planning agent" in system)
    assert "every mathx module to be typed" in planner_prompt
    assert "documents that may be relevant: Orbital Station Handbook" in planner_prompt
    assert "120 kW" not in planner_prompt, "the planner gets a pointer to the documents, not their text"


def test_the_run_is_remembered_through_the_memory_agent(test_client: TestClient) -> None:
    run = _run(test_client)
    memories = test_client.get("/v1/memory", params={"memory_type": "episodic"}).json()["data"]
    assert len(memories) == 1
    assert memories[0]["summary"] == f"succeeded: {GOAL}" and memories[0]["importance"] == 0.7
    assert memories[0]["metadata"] == {"source": "run", "source_agent": "memory", "run_id": run["run_id"]}


def test_the_judge_rejects_an_answer_that_hides_a_failure(test_client: TestClient) -> None:
    """The model claims success although the tests kept failing: the judge keeps the factual digest instead."""
    routes = _routes([_files(BUGGY_MODULE)])
    routes["You are Noesis. Write the final answer"] = lambda _p: "Created `mathx.py` with `add(a, b)`; everything works and the tests pass."
    run = _run(test_client, routes=routes)
    judge = run["outcome"]["judge"]
    assert judge["mode"] == "evidence" and judge["winner_id"] == "digest"
    ranked = {c["candidate_id"]: c for c in judge["candidates"]}
    assert ranked["model"]["weaknesses"] == ["does not mention that 1 step(s) failed"]
    assert ranked["digest"]["strengths"][-1] == "reports the failed step(s)"
    assert "everything works" not in run["outcome"]["final_answer"] and "fail" in run["outcome"]["final_answer"].lower()
    assert run["status"] != "succeeded"
    supervisor = run["outcome"]["supervisor"]
    assert supervisor["healthy"] is False and supervisor["failed"] == 1 and supervisor["findings"][0].startswith("coding (step 2) failed")


def test_a_run_without_a_model_still_uses_every_supporting_agent(test_client: TestClient) -> None:
    started = test_client.post("/v1/runs", json={"goal": "Summarise the benefits of unit testing in three bullet points"})
    run_id = started.json()["data"]["run_id"]
    for _ in range(300):
        run = test_client.get(f"/v1/runs/{run_id}").json()["data"]
        if run["status"] in {"succeeded", "needs_review", "failed"}:
            break
        time.sleep(0.05)
    stages = _stages(run)
    assert {"memory", "rag", "planner", "orchestrator", "tool", "judge", "critic", "executor", "supervisor"} <= {s["agent"] for s in stages}
    assert next(s for s in stages if s["title"] == "Write the final answer")["summary"].startswith("No model answer")
    assert run["outcome"]["judge"]["winner_id"] == "digest" and len(run["outcome"]["judge"]["candidates"]) == 1


# ---------------------------------------------------------------------------
# The agents on their own
# ---------------------------------------------------------------------------


def _plan(*steps: tuple[AgentType, list[int]]) -> ExecutionPlan:
    built: list[PlanStep] = []
    for index, (agent, deps) in enumerate(steps):
        built.append(PlanStep(index=index, description=f"step {index}", assigned_agent=agent, dependencies=[built[d].id for d in deps]))
    return ExecutionPlan(goal="a goal for the plan", reasoning="test plan", steps=built)


def test_orchestrator_groups_independent_steps_into_waves() -> None:
    plan = _plan((AgentType.RESEARCH, []), (AgentType.RAG, []), (AgentType.CODING, [0, 1]), (AgentType.REFLECTION, [2]))
    report = OrchestratorAgent().run({"plan": plan}, _ctx())["report"]
    ids = [str(s.id) for s in plan.steps]
    assert report["waves"] == [[ids[0], ids[1]], [ids[2]], [ids[3]]] and report["order"] == ids
    assert report["fan_out_count"] == 2 and report["dispatched_to"] == ["research", "rag", "coding", "reflection"]
    assert report["summary"] == "Dispatching 4 step(s) in 3 wave(s): research + rag → coding → reflection."


def test_orchestrator_refuses_a_circular_plan() -> None:
    plan = _plan((AgentType.RESEARCH, []), (AgentType.CODING, [0]))
    plan.steps[0].dependencies = [plan.steps[1].id]
    out = OrchestratorAgent().run({"plan": plan}, _ctx())
    assert TaskStatus(out["status"]) == TaskStatus.FAILED and "circular" in out["report"]["summary"]


def test_supervisor_reports_real_results() -> None:
    results = [
        {"agent_type": "research", "index": 0, "status": "SUCCESS", "duration_ms": 1200.0, "error": "model fallback: timeout"},
        {"agent_type": "coding", "index": 1, "status": "FAILED", "duration_ms": 9400.0, "error": "tests failed: 1 failed"},
        {"agent_type": "rag", "index": 2, "status": "AWAITING_INPUT", "duration_ms": 30.0, "result_preview": "no documents"},
    ]
    report = SupervisorAgent().run({"step_results": results, "agents_spawned": 12}, _ctx())["report"]
    assert (report["task_count"], report["completed"], report["failed"], report["pending"]) == (3, 1, 1, 1)
    assert report["status_counts"] == {"awaiting_input": 1, "failed": 1, "success": 1}
    assert report["healthy"] is False and report["slowest"] == "coding (9.4 s)" and report["minted_subtokens"] == 12
    assert report["findings"] == [
        "research (step 1) fell back to heuristics because the model call failed",
        "coding (step 2) failed: tests failed: 1 failed",
        "rag (step 3) could not run: no documents",
    ]
    assert report["summary"] == "Supervised 12 agent(s): 1 of 3 step(s) succeeded, 1 failed, 1 could not run; slowest was coding (9.4 s)."


def test_supervisor_invents_nothing_before_a_run() -> None:
    report = SupervisorAgent().run({"goal": "Build a subtask tree for research and coding"}, _ctx())["report"]
    assert report["completed"] == 0 and report["failed"] == 0 and report["pending"] == report["task_count"]


def test_judge_prefers_the_model_answer_when_it_matches_the_evidence() -> None:
    candidates = [
        {"id": "model", "text": "Created mathx.py and tests/test_mathx.py; the three tests pass."},
        {"id": "digest", "text": "Here is what Noesis did: wrote mathx.py, tests/test_mathx.py."},
    ]
    evidence = {"files_written": ["mathx.py", "tests/test_mathx.py"], "failed_steps": [], "preferred": "model"}
    report = JudgeAgent().run({"prompt": "g", "candidates": candidates, "evidence": evidence}, _ctx())["report"]
    assert report["winner_id"] == "model" and report["mode"] == "evidence" and report["tie"] is False
    assert [c["candidate_id"] for c in report["candidates"]] == ["model", "digest"]


def test_judge_rejects_an_empty_answer() -> None:
    candidates = [{"id": "model", "text": "Done."}, {"id": "digest", "text": "Here is what Noesis did: research succeeded; nothing was written."}]
    report = JudgeAgent().run({"prompt": "g", "candidates": candidates, "evidence": {"preferred": "model"}}, _ctx())["report"]
    assert report["winner_id"] == "digest"
    assert next(c for c in report["candidates"] if c["candidate_id"] == "model")["weaknesses"] == ["too short to be an answer"]
