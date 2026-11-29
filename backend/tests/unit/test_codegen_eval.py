"""Tests for the functional-correctness evaluator (noesis.benchmarks.codegen)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from noesis.benchmarks.codegen import (
    BaselineSystem,
    NoesisSystem,
    ReferenceSystem,
    Task,
    build_program,
    compare,
    evaluate,
    extract_code,
    load_humaneval,
    load_mbpp,
    mcnemar_exact,
    run_program,
    wilson_ci,
)
from noesis.types import ProviderResponse, ProviderType, TokenUsage

if TYPE_CHECKING:
    from pathlib import Path

HE_ROWS = [
    {
        "task_id": "HumanEval/0",
        "prompt": 'def add(a, b):\n    """Return a + b."""\n',
        "entry_point": "add",
        "test": "def check(candidate):\n    assert candidate(2, 3) == 5\n    assert candidate(-1, 1) == 0\n",
    },
    {
        "task_id": "HumanEval/1",
        "prompt": 'def is_even(n):\n    """True when n is even."""\n',
        "entry_point": "is_even",
        "test": "def check(candidate):\n    assert candidate(4) is True\n    assert candidate(3) is False\n",
    },
    {
        "task_id": "HumanEval/2",
        "prompt": 'def rev(s):\n    """Reverse a string."""\n',
        "entry_point": "rev",
        "test": "def check(candidate):\n    assert candidate('abc') == 'cba'\n",
    },
]

GOOD = {
    "add": "def add(a, b):\n    return a + b\n",
    "is_even": "def is_even(n):\n    return n % 2 == 0\n",
    "rev": "def rev(s):\n    return s[::-1]\n",
}
WRONG_REV = "def rev(s):\n    return s\n"


class FakeProvider:
    """Answers baseline prompts with code blocks and agent prompts with file JSON."""

    provider_id = "fake"
    model = "fake-coder"

    def __init__(self, *, break_rev: bool = True) -> None:
        self.break_rev = break_rev
        self.calls = 0

    async def chat(self, messages: Any, *, system_prompt: str | None = None, **_: Any) -> ProviderResponse:
        self.calls += 1
        prompt = messages[-1].content
        fn = next(name for name in GOOD if f"def {name}(" in prompt or f"`{name}`" in prompt)
        code = WRONG_REV if (fn == "rev" and self.break_rev) else GOOD[fn]
        if system_prompt and "coding agent" in system_prompt:
            tests = f"from solution import {fn}\n\n\ndef test_smoke():\n    assert callable({fn})\n"
            text = json.dumps(
                {"summary": "done", "files": [{"path": "solution.py", "content": code}, {"path": "tests/test_solution.py", "content": tests}]}
            )
        else:
            text = f"Here you go:\n```python\n{code}```\n"
        return ProviderResponse(
            provider=ProviderType.OLLAMA, model=self.model, content=text, usage=TokenUsage(prompt_tokens=10, completion_tokens=20, total_tokens=30)
        )


@pytest.fixture()
def he_dataset(tmp_path: Path):
    path = tmp_path / "he.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in HE_ROWS))
    return load_humaneval(path)


def test_run_program_pass_fail_error_timeout() -> None:
    assert run_program("assert 1 + 1 == 2\n").status == "passed"
    failed = run_program("assert 1 == 2\n")
    assert failed.status == "failed" and not failed.passed
    assert run_program("raise ValueError('x')\n").status == "error"
    assert run_program("while True:\n    pass\n", timeout_s=1).status == "timeout"


def test_build_program_grafts_body_only_completion() -> None:
    task = Task("HumanEval/0", "humaneval", HE_ROWS[0]["prompt"], "add", HE_ROWS[0]["test"])
    assert run_program(build_program(task, "    return a + b\n")).passed
    assert run_program(build_program(task, GOOD["add"])).passed
    assert not run_program(build_program(task, "def add(a, b):\n    return a - b\n")).passed


def test_extract_code_prefers_fenced_block() -> None:
    assert extract_code("text\n```python\nx = 1\n```\nmore") == "x = 1\n"
    assert extract_code("x = 2") == "x = 2\n"


def test_baseline_system_is_graded_by_official_tests(he_dataset) -> None:
    summary, results = evaluate(he_dataset, BaselineSystem(FakeProvider()))
    assert [r.passed for r in results] == [True, True, False]
    assert summary.pass_at_1 == round(2 / 3, 4)
    assert summary.per_task_first_pass == {"HumanEval/0": True, "HumanEval/1": True, "HumanEval/2": False}
    assert summary.tokens_out == 60
    # A 3-task file is not the real benchmark.
    assert summary.dataset_complete is False and summary.valid_for_reporting is False
    assert len(summary.dataset_sha256) == 64


def test_noesis_system_grades_the_agents_solution_file(he_dataset) -> None:
    summary, results = evaluate(he_dataset, NoesisSystem(FakeProvider(break_rev=False)))
    assert all(r.passed for r in results), [(r.task_id, r.detail, r.note) for r in results]
    assert summary.pass_at_1 == 1.0
    assert all("own_tests=pass" in r.note for r in results)


def test_pass_at_k_uses_unbiased_estimator(he_dataset) -> None:
    summary, _ = evaluate(he_dataset, BaselineSystem(FakeProvider()), samples=2)
    assert summary.pass_at_k == {"pass@1": round(2 / 3, 4)}
    summary5, _ = evaluate(he_dataset, BaselineSystem(FakeProvider()), samples=5, limit=1)
    assert summary5.pass_at_k["pass@5"] == 1.0
    assert summary5.valid_for_reporting is False


def test_mcnemar_exact_and_wilson() -> None:
    assert mcnemar_exact(0, 0) == 1.0
    assert mcnemar_exact(10, 0) == pytest.approx(2 / 1024)
    assert mcnemar_exact(5, 5) == 1.0
    lo, hi = wilson_ci(50, 100)
    assert lo == pytest.approx(0.4038, abs=1e-3) and hi == pytest.approx(0.5962, abs=1e-3)


def test_compare_builds_contingency() -> None:
    a = {
        "benchmark": "humaneval",
        "system": "baseline",
        "model": "m",
        "valid_for_reporting": True,
        "per_task_first_pass": {"t1": True, "t2": False, "t3": False, "t4": True},
    }
    b = {
        "benchmark": "humaneval",
        "system": "noesis",
        "model": "m",
        "valid_for_reporting": True,
        "per_task_first_pass": {"t1": True, "t2": True, "t3": True, "t4": False},
    }
    out = compare(a, b)
    assert out["contingency"] == {"both": 1, "only_baseline": 1, "only_noesis": 2, "neither": 0}
    assert out["pass_at_1"] == [0.5, 0.75]
    assert out["difference_pp"] == 25.0
    assert out["mcnemar_exact_p"] == 1.0


def test_load_mbpp_test_split_and_entry_points(tmp_path: Path) -> None:
    rows = [
        {
            "task_id": 11,
            "text": "Remove first and last occurrence of a char.",
            "code": "def remove_Occ(s,ch): pass",
            "test_list": ["assert remove_Occ('hello','l') == 'heo'"],
            "test_setup_code": "",
        },
        {"task_id": 600, "text": "outside test split", "code": "", "test_list": ["assert f(1) == 1"]},
    ]
    path = tmp_path / "mbpp.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows))
    ds = load_mbpp(path)
    assert [t.task_id for t in ds.tasks] == ["MBPP/11"]
    assert ds.tasks[0].entry_point == "remove_Occ"
    assert "remove_Occ('hello','l')" in ds.tasks[0].prompt
    good = "def remove_Occ(s, ch):\n    i = s.find(ch)\n    s = s[:i] + s[i + 1:]\n    j = s.rfind(ch)\n    return s[:j] + s[j + 1:]\n"
    assert run_program(build_program(ds.tasks[0], good)).passed


def test_reference_system_validates_grader(tmp_path: Path) -> None:
    rows = [dict(r, canonical_solution=GOOD[r["entry_point"]].split("\n", 1)[1]) for r in HE_ROWS]
    path = tmp_path / "he_ref.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows))
    summary, results = evaluate(load_humaneval(path), ReferenceSystem())
    assert summary.pass_at_1 == 1.0, [(r.task_id, r.detail) for r in results]
    assert summary.model == "reference-solutions"
