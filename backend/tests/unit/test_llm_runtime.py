"""End-to-end tests of the LLM-backed agent loop.

A scripted ChatPort is registered on a real Kernel, so every model call goes
through the MODEL_CHAT syscall and every tool call through TOOL_INVOKE —
exactly the production path, minus the network.  The coding agent really
writes files and really runs pytest in a subprocess.
"""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest

from noesis.agents.llm import KernelToolGateway, ScriptedLLM, parse_json
from noesis.core.ports import ChatPort
from noesis.kernel import Kernel
from noesis.kernel.capabilities import Capability, CapabilityOp, PermissionDenied
from noesis.services.kernel_services import AgentSvc, PlannerSvc, build_tool_registry
from noesis.types import AgentType, ProviderResponse, ProviderType, TaskStatus, TokenUsage
from tests._support.repos import InMemoryConversationRepository, InMemoryMessageRepository, InMemoryTaskExecutionRepository

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from noesis.types import ChatMessage

GOOD_MODULE = "def add(a, b):\n    return a + b\n"
BUGGY_MODULE = "def add(a, b):\n    return a - b\n"
TEST_MODULE = "from mathx import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"


class ScriptedChatPort(ChatPort):
    """Answers by matching the system prompt; records every call."""

    provider_id = "scripted"
    model = "scripted-7b"
    temperature = 0.0
    max_tokens = 1024

    def __init__(self, routes: dict[str, Callable[[str], str]]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, str]] = []

    async def chat(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: list[dict] | None = None,
        tool_choice: str | dict | None = None,
        system_prompt: str | None = None,
        **override_kwargs: object,
    ) -> ProviderResponse:
        system = system_prompt or ""
        prompt = str(messages[-1].content or "")
        self.calls.append((system, prompt))
        for needle, fn in self.routes.items():
            if needle in system:
                text = fn(prompt)
                break
        else:
            text = "ok"
        return ProviderResponse(
            provider=ProviderType.OLLAMA,
            model=self.model,
            content=text,
            usage=TokenUsage(prompt_tokens=len(prompt) // 4 + 1, completion_tokens=len(text) // 4 + 1, total_tokens=0),
            latency_ms=1.0,
            finish_reason="stop",
        )


def _routes(coding_responses: list[str]) -> dict[str, Callable[[str], str]]:
    coding_iter = iter(coding_responses)

    def coding(_prompt: str) -> str:
        return next(coding_iter, coding_responses[-1])

    return {
        "planning agent": lambda _p: json.dumps(
            {
                "reasoning": "research then code",
                "steps": [
                    {"agent": "research", "description": "Explain how integer addition works in Python", "depends_on": []},
                    {"agent": "coding", "description": "Write mathx.py with add(a, b) and a pytest test", "depends_on": [0]},
                ],
            }
        ),
        "research agent": lambda _p: "Python ints have arbitrary precision; `a + b` adds them. No external sources were consulted.",
        "coding agent": coding,
        "reflection agent": lambda _p: json.dumps({"confidence": 0.9, "summary": "Goal met; tests pass.", "issues": [], "replan_steps": []}),
        "critic agent": lambda _p: json.dumps(
            {
                "scores": {"structure": 0.9, "clarity": 0.95, "citation_support": 1.0, "completeness": 0.95, "correctness": 0.95},
                "praise": ["clear"],
                "improvements": [],
            }
        ),
        "You are Noesis. Write the final answer": lambda _p: "Created `mathx.py` with `add(a, b)`; `tests/test_mathx.py` passes.",
    }


def _files(module: str) -> str:
    return json.dumps(
        {"summary": "wrote add()", "files": [{"path": "mathx.py", "content": module}, {"path": "tests/test_mathx.py", "content": TEST_MODULE}]}
    )


async def _run(
    tmp_path: Path, port: ChatPort | None, goal: str = "Build an add function with tests"
) -> tuple[Any, Kernel, list[dict[str, Any]], Any]:
    kernel = Kernel.build_default()
    await kernel.start()
    if port is not None:
        kernel.register_chat_port(port)
    te = InMemoryTaskExecutionRepository()
    planner = PlannerSvc(kernel=kernel)
    agents = AgentSvc(task_exec_repo=te, kernel=kernel, workspace_root=tmp_path)
    events: list[dict[str, Any]] = []

    async def sink(ev: dict[str, Any]) -> None:
        events.append(ev)

    try:
        report = await planner.plan_async(goal, seed=7)
        outcome = await agents.execute(report.plan, on_event=sink)
    finally:
        await kernel.stop()
    return outcome, kernel, events, report


def test_llm_run_plans_codes_tests_and_signs_off(tmp_path: Path) -> None:
    port = ScriptedChatPort(_routes([_files(GOOD_MODULE)]))
    outcome, kernel, events, report = asyncio.run(_run(tmp_path, port))

    assert report.plan.metadata["planner_mode"] == "llm"
    assert [s.assigned_agent for s in report.plan.steps] == [AgentType.RESEARCH, AgentType.CODING, AgentType.REFLECTION]
    assert all(s.status == TaskStatus.PENDING for s in report.plan.steps)

    by_agent = {s.agent_type: s for s in outcome.steps}
    coding = by_agent["coding"]
    assert coding.status == TaskStatus.SUCCESS, coding.result_preview
    assert coding.mode == "llm"
    assert coding.report["test_result"]["ok"] is True
    assert coding.report["test_result"]["passed"] == 1
    assert sorted(coding.report["files_written"]) == ["mathx.py", "tests/test_mathx.py"]
    assert (tmp_path / outcome.run_id.hex / "mathx.py").read_text() == GOOD_MODULE
    assert by_agent["research"].report["mode"] == "llm"
    assert by_agent["reflection"].report["mode"] == "llm"

    # Token accounting flows from provider usage into steps and the run.
    assert coding.tokens_in > 0 and coding.tokens_out > 0
    assert outcome.tokens_in >= sum(s.tokens_in for s in outcome.steps) > 0

    assert outcome.final_answer.startswith("Created `mathx.py`")
    assert outcome.verdict["decision"] == "signoff"
    assert outcome.status == "succeeded"
    assert "mathx.py" in outcome.files

    # Every model + tool call crossed the kernel boundary and was traced.
    spans = kernel.dump_recent_spans(limit=500)
    chat_spans = [s for s in spans if s.get("syscall") == "model_chat"]
    tool_spans = [s for s in spans if s.get("syscall") == "tool_invoke"]
    assert len(chat_spans) == len(port.calls) >= 5
    assert any(s["target"] == "test_runner" and s["success"] for s in tool_spans)
    assert any(s["agent_id"].startswith("coding-") for s in tool_spans)
    # Per-step agents are released once the step ends.
    assert kernel.agents_registered_count() == 0

    types = [e["type"] for e in events]
    assert types[0] == "run_started" and types[-1] == "run_finished"
    assert types.count("step_started") == types.count("step_finished") == 3


def test_coding_agent_repairs_failing_tests(tmp_path: Path) -> None:
    port = ScriptedChatPort(_routes([_files(BUGGY_MODULE), _files(GOOD_MODULE)]))
    outcome, _kernel, _events, _report = asyncio.run(_run(tmp_path, port))
    coding = next(s for s in outcome.steps if s.agent_type == "coding")
    assert coding.status == TaskStatus.SUCCESS
    assert coding.report["attempts"] == 2
    repair_prompts = [p for sys_, p in port.calls if "coding agent" in sys_ and "Test output:" in p]
    assert repair_prompts and "assert" in repair_prompts[0]


def test_coding_failure_is_reported_not_hidden(tmp_path: Path) -> None:
    port = ScriptedChatPort(_routes([_files(BUGGY_MODULE)]))
    outcome, _kernel, _events, _report = asyncio.run(_run(tmp_path, port))
    coding = next(s for s in outcome.steps if s.agent_type == "coding")
    assert coding.status == TaskStatus.FAILED
    assert coding.report["attempts"] == 3
    assert coding.report["test_result"]["ok"] is False
    assert outcome.verdict["decision"] != "signoff"


def test_model_outage_falls_back_to_heuristics(tmp_path: Path) -> None:
    class DownPort(ScriptedChatPort):
        async def chat(self, *a: Any, **k: Any) -> ProviderResponse:
            raise ConnectionError("ollama is down")

    outcome, _kernel, _events, report = asyncio.run(_run(tmp_path, DownPort({}), goal="Research graph databases and reflect"))
    assert report.plan.metadata["planner_mode"] == "heuristic"
    assert outcome.steps, "run still executes"
    assert any((s.error or "").startswith("model fallback") for s in outcome.steps)
    assert outcome.final_answer.startswith("## Result:")


def test_without_model_coding_steps_ask_for_one(tmp_path: Path) -> None:
    outcome, _kernel, _events, _report = asyncio.run(_run(tmp_path, None, goal="Implement and test a CSV parser module"))
    coding = [s for s in outcome.steps if s.agent_type == "coding"]
    assert coding and all(s.status == TaskStatus.AWAITING_INPUT for s in coding)
    assert "language model" in coding[0].result_preview


def test_tool_gateway_enforces_step_capabilities(tmp_path: Path) -> None:
    async def scenario() -> list[dict[str, Any]]:
        kernel = Kernel.build_default()
        await kernel.start()
        loop = asyncio.get_running_loop()
        registry = build_tool_registry(tmp_path)
        handle = kernel.spawn_agent(agent_id="probe", agent_type="coding", capabilities=[Capability(CapabilityOp.TOOL_INVOKE, "files")])
        kernel.bind_tools(handle, registry)
        gw = KernelToolGateway(registry=registry, kernel=kernel, handle=handle, loop=loop)

        def worker() -> None:
            assert gw.invoke("files", {"operation": "write", "path": "a.txt", "content": "hi"}).success
            with pytest.raises(PermissionDenied):
                gw.invoke("test_runner", {"operation": "pytest"})

        await asyncio.to_thread(worker)
        spans = kernel.dump_recent_spans()
        await kernel.stop()
        return spans

    spans = asyncio.run(scenario())
    denied = [s for s in spans if s.get("denied")]
    assert len(denied) == 1 and denied[0]["target"] == "test_runner"
    assert (tmp_path / "a.txt").read_text() == "hi"


def test_conversation_gets_tool_and_assistant_messages(tmp_path: Path) -> None:
    conv_id = uuid4()

    async def scenario() -> list[Any]:
        kernel = Kernel.build_default()
        await kernel.start()
        kernel.register_chat_port(ScriptedChatPort(_routes([_files(GOOD_MODULE)])))
        msgs = InMemoryMessageRepository()
        agents = AgentSvc(
            task_exec_repo=InMemoryTaskExecutionRepository(),
            conversation_repo=InMemoryConversationRepository(),
            message_repo=msgs,
            kernel=kernel,
            workspace_root=tmp_path,
        )
        report = await PlannerSvc(kernel=kernel).plan_async("Build an add function with tests")
        await agents.execute(report.plan, conversation_id=conv_id)
        await kernel.stop()
        from noesis.types import PageParams

        page = await msgs.list_for_conversation(conv_id, PageParams(limit=50))
        return page.items

    items = asyncio.run(scenario())
    roles = [m.role for m in items]
    assert roles.count("assistant") == 1 and roles.count("tool") >= 3
    assistant = next(m for m in items if m.role == "assistant")
    assert "mathx.py" in (assistant.content or "")
    # Conversation workspace is keyed by conversation id so follow-ups iterate on it.
    assert (tmp_path / str(conv_id) / "mathx.py").exists()


def test_parse_json_handles_fences_and_prose() -> None:
    assert parse_json('Sure!\n```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json('noise {"steps": []} trailing') == {"steps": []}
    assert parse_json("not json at all") is None


def test_scripted_llm_records_usage() -> None:
    llm = ScriptedLLM(lambda _s, p: p.upper())
    call = llm.complete("hello world")
    assert call.content == "HELLO WORLD"
    assert llm.usage.calls == 1 and llm.usage.tokens_in > 0
