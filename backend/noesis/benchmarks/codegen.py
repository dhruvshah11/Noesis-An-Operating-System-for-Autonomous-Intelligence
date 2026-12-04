"""Functional-correctness evaluation for code generation (HumanEval, MBPP).

What "pass" means here: the generated program runs the benchmark's official
tests in a separate Python process (timeout, scrubbed environment, temp dir)
and exits 0.  Compiling is not passing.

Two systems can be evaluated on the same tasks:

* ``baseline`` — one model call per sample: prompt in, code out.
* ``noesis``   — the Noesis coding agent: it writes the solution and its own
  pytest tests into a workspace, runs them and repairs up to twice.  Only
  the final solution file is graded with the official tests (the agent never
  sees them).

pass@k uses the unbiased estimator of Chen et al. (2021); paired systems are
compared with an exact (binomial) McNemar test on per-task pass@1.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from noesis.benchmarks.stats import pass_at_k

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

HUMANEVAL_JSONL_URL = "https://raw.githubusercontent.com/openai/human-eval/master/data/HumanEval.jsonl.gz"
MBPP_JSONL_URL = "https://raw.githubusercontent.com/google-research/google-research/master/mbpp/mbpp.jsonl"

BASELINE_SYSTEM_PROMPT = (
    "You are an expert Python programmer. Complete the task. Reply with a single Python code block "
    "containing the full implementation (imports included). No explanations."
)


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Task:
    task_id: str
    benchmark: str  # humaneval | mbpp
    prompt: str  # what the model sees
    entry_point: str
    test: str  # official test code (never shown to the model)
    setup: str = ""  # e.g. MBPP test_setup_code / imports
    reference: str = ""  # official solution (used only by ReferenceSystem)

    def instruction(self) -> str:
        if self.benchmark == "humaneval":
            return f"Complete this Python function so it satisfies its docstring:\n\n{self.prompt}"
        return f"{self.prompt}\nYour function must be named `{self.entry_point}`."


@dataclass
class Dataset:
    name: str
    tasks: list[Task]
    source: str
    sha256: str
    complete: bool  # False for subsets/stubs → results are not for reporting


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _read_jsonl(raw: bytes) -> list[dict[str, Any]]:
    return [json.loads(line) for line in raw.decode("utf-8").splitlines() if line.strip()]


def _fetch(url: str, timeout_s: float = 30.0) -> bytes:
    from urllib.request import Request, urlopen

    req = Request(url, headers={"User-Agent": "noesis-eval/1.0"})
    with urlopen(req, timeout=timeout_s) as resp:
        body: bytes = resp.read()
    return body


def load_humaneval(path: str | Path | None = None, *, cache_dir: Path | None = None) -> Dataset:
    """HumanEval (164 problems) from a local .jsonl/.jsonl.gz or the official repo."""
    import gzip

    if path is not None:
        raw = Path(path).read_bytes()
        source = str(path)
    else:
        cache = (cache_dir or Path("benchmarks/humaneval")) / "HumanEval.jsonl.gz"
        if cache.is_file():
            raw = cache.read_bytes()
        else:
            raw = _fetch(HUMANEVAL_JSONL_URL)
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_bytes(raw)
        source = HUMANEVAL_JSONL_URL
    digest = _sha256_bytes(raw)
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    rows = _read_jsonl(raw)
    tasks = [
        Task(
            task_id=r["task_id"],
            benchmark="humaneval",
            prompt=r["prompt"],
            entry_point=r["entry_point"],
            test=r["test"],
            reference=r.get("canonical_solution", ""),
        )
        for r in rows
    ]
    return Dataset("humaneval", tasks, source, digest, complete=len(tasks) == 164)


def _mbpp_entry_point(row: dict[str, Any]) -> str:
    for t in row.get("test_list") or []:
        m = re.search(r"assert\s+(?:not\s+)?\(?\s*([A-Za-z_]\w*)\s*\(", t)
        if m:
            return m.group(1)
    m = re.search(r"def\s+([A-Za-z_]\w*)\s*\(", row.get("code", ""))
    return m.group(1) if m else "solution"


def load_mbpp(path: str | Path | None = None, *, cache_dir: Path | None = None, split: str = "test") -> Dataset:
    """MBPP from a local .jsonl or the official repo.

    ``split="test"`` keeps task ids 11–510 (the standard 500-problem test split).
    """
    if path is not None:
        raw = Path(path).read_bytes()
        source = str(path)
    else:
        cache = (cache_dir or Path("benchmarks/mbpp")) / "mbpp.jsonl"
        if cache.is_file():
            raw = cache.read_bytes()
        else:
            raw = _fetch(MBPP_JSONL_URL)
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_bytes(raw)
        source = MBPP_JSONL_URL
    rows = _read_jsonl(raw)
    if split == "test":
        rows = [r for r in rows if 11 <= int(r.get("task_id", 0)) <= 510]
    tasks = []
    for r in rows:
        tests = "\n".join(r.get("test_list") or [])
        examples = "\n".join(r.get("test_list") or [])
        prompt = f"{r['text']}\nYour code should pass these tests:\n{examples}"
        tasks.append(
            Task(
                task_id=f"MBPP/{r['task_id']}",
                benchmark="mbpp",
                prompt=prompt,
                entry_point=_mbpp_entry_point(r),
                test=tests,
                setup=r.get("test_setup_code") or "",
                reference=r.get("code") or "",
            )
        )
    return Dataset("mbpp", tasks, source, _sha256_bytes(raw), complete=(split != "test" or len(tasks) == 500))


# ---------------------------------------------------------------------------
# Grading
# ---------------------------------------------------------------------------

_FENCE = re.compile(r"```(?:python|py)?\s*\n(.*?)```", re.DOTALL)


def extract_code(text: str) -> str:
    """Pull Python out of a model reply (last fenced block, else the raw text)."""
    blocks: list[str] = _FENCE.findall(text or "")
    if blocks:
        # Prefer the longest block: models sometimes add a short usage example.
        return max(blocks, key=len).strip() + "\n"
    return (text or "").strip() + "\n"


def build_program(task: Task, completion: str) -> str:
    """Program = solution + official tests (+ the HumanEval check() call)."""
    code = completion
    if task.benchmark == "humaneval" and not re.search(rf"def\s+{re.escape(task.entry_point)}\s*\(", completion):
        # Completion is only the function body: graft it onto the prompt.
        code = task.prompt + completion
    # MBPP setup code builds fixtures from the solution's classes, so it runs after it.
    parts = [code, task.setup, "", task.test]
    if task.benchmark == "humaneval":
        parts.append(f"\ncheck({task.entry_point})\n")
    return "\n".join(p for p in parts if p is not None)


@dataclass
class GradeResult:
    passed: bool
    status: str  # passed | failed | error | timeout
    detail: str = ""


def run_program(program: str, *, timeout_s: float = 10.0) -> GradeResult:
    """Execute ``program`` in a fresh interpreter inside a temp directory."""
    env = {k: v for k, v in os.environ.items() if k in {"PATH", "LANG", "LC_ALL", "SYSTEMROOT", "TMP", "TEMP"}}
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONHASHSEED="0", PYTHONIOENCODING="utf-8")
    with tempfile.TemporaryDirectory(prefix="noesis-eval-") as tmp:
        prog = Path(tmp) / "program.py"
        prog.write_text(program, encoding="utf-8")
        try:
            proc = subprocess.run(  # fixed argv, no shell
                [sys.executable, "-I", str(prog)],
                cwd=tmp,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return GradeResult(False, "timeout", f"exceeded {timeout_s:g}s")
    if proc.returncode == 0:
        return GradeResult(True, "passed")
    tail = (proc.stderr or proc.stdout).strip().splitlines()
    last = tail[-1] if tail else f"exit {proc.returncode}"
    status = "failed" if "AssertionError" in last else "error"
    return GradeResult(False, status, last[:300])


# ---------------------------------------------------------------------------
# Systems under test
# ---------------------------------------------------------------------------


@dataclass
class Generation:
    code: str
    tokens_in: int = 0
    tokens_out: int = 0
    model_calls: int = 0
    duration_ms: float = 0.0
    note: str = ""


class _ProviderLLM:
    """AgentLLM over a provider, callable from a worker thread."""

    def __init__(self, provider: Any, loop: asyncio.AbstractEventLoop, *, temperature: float) -> None:
        from noesis.agents.llm import UsageMeter

        self._provider = provider
        self._loop = loop
        self._temperature = temperature
        self.model = getattr(provider, "model", "")
        self.usage = UsageMeter()

    def complete(
        self, prompt: str, *, system: str | None = None, json_mode: bool = False, max_tokens: int | None = None, temperature: float | None = None
    ) -> Any:
        from noesis.agents.llm import LLMCall, LLMUnavailable
        from noesis.types import ChatMessage, MessageRole

        overrides: dict[str, Any] = {}
        if getattr(self._provider, "provider_id", "") == "ollama":
            overrides["options"] = {"temperature": self._temperature if temperature is None else temperature, "num_predict": max_tokens or 2048}
            if json_mode:
                overrides["format"] = "json"
        coro = self._provider.chat([ChatMessage(role=MessageRole.USER, content=prompt)], system_prompt=system, **overrides)
        try:
            resp = asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout=900)
        except Exception as exc:
            raise LLMUnavailable(str(exc)) from exc
        call = LLMCall(
            content=resp.content or "",
            tokens_in=resp.usage.prompt_tokens,
            tokens_out=resp.usage.completion_tokens,
            latency_ms=resp.latency_ms,
            model=resp.model,
        )
        self.usage.add(call)
        return call


class ReferenceSystem:
    """Grades the benchmark's own reference solutions — validates the grader (expect 100%)."""

    name = "reference"
    temperature = 0.0

    class _P:
        model = "reference-solutions"

    provider = _P()

    def generate(self, task: Task, loop: asyncio.AbstractEventLoop) -> Generation:
        _ = loop
        return Generation(code=task.reference, note="official reference solution")


class BaselineSystem:
    name = "baseline"

    def __init__(self, provider: Any, *, temperature: float = 0.2) -> None:
        self.provider = provider
        self.temperature = temperature

    def generate(self, task: Task, loop: asyncio.AbstractEventLoop) -> Generation:
        llm = _ProviderLLM(self.provider, loop, temperature=self.temperature)
        t0 = time.perf_counter()
        call = llm.complete(task.instruction(), system=BASELINE_SYSTEM_PROMPT, max_tokens=1024)
        return Generation(
            code=extract_code(call.content),
            tokens_in=call.tokens_in,
            tokens_out=call.tokens_out,
            model_calls=1,
            duration_ms=(time.perf_counter() - t0) * 1000,
        )


class NoesisSystem:
    """The coding agent with its own tests and repair loop."""

    name = "noesis"

    def __init__(self, provider: Any, *, temperature: float = 0.2) -> None:
        self.provider = provider
        self.temperature = temperature

    def generate(self, task: Task, loop: asyncio.AbstractEventLoop) -> Generation:
        from noesis.agents.core import AgentRunContext, CodingAgent
        from noesis.kernel.capabilities import Capability, CapabilityOp
        from noesis.services.kernel_services import build_tool_registry, mint_token

        llm = _ProviderLLM(self.provider, loop, temperature=self.temperature)
        with tempfile.TemporaryDirectory(prefix="noesis-agent-") as tmp:
            registry = build_tool_registry(Path(tmp))
            caps = (Capability(CapabilityOp.TOOL_INVOKE, "files"), Capability(CapabilityOp.TOOL_INVOKE, "test_runner"))
            ctx = AgentRunContext(token=mint_token(subject="eval"), capabilities=caps, tools=registry, llm=llm)
            goal = (
                f"{task.instruction()}\n\nWrite the implementation to solution.py (function `{task.entry_point}`) "
                "and pytest tests for it in tests/test_solution.py."
            )
            state = {"goal": goal, "step_description": f"Implement `{task.entry_point}` in solution.py with tests", "target_file": "solution.py"}
            t0 = time.perf_counter()
            out = CodingAgent().run(state, ctx)
            duration = (time.perf_counter() - t0) * 1000
            sol = Path(tmp) / "solution.py"
            code = sol.read_text(encoding="utf-8") if sol.is_file() else ""
            if not code:
                # Fall back to whichever written file defines the entry point.
                for p in Path(tmp).rglob("*.py"):
                    text = p.read_text(encoding="utf-8")
                    if re.search(rf"def\s+{re.escape(task.entry_point)}\s*\(", text) and "/tests/" not in p.as_posix():
                        code = text
                        break
            report = out.get("report") or {}
            note = f"attempts={report.get('attempts', 0)} own_tests={'pass' if (report.get('test_result') or {}).get('ok') else 'fail/none'}"
        return Generation(
            code=code,
            tokens_in=llm.usage.tokens_in,
            tokens_out=llm.usage.tokens_out,
            model_calls=llm.usage.calls,
            duration_ms=duration,
            note=note,
        )


# ---------------------------------------------------------------------------
# Evaluation loop + statistics
# ---------------------------------------------------------------------------


@dataclass
class SampleResult:
    task_id: str
    sample: int
    passed: bool
    status: str
    detail: str
    duration_ms: float
    tokens_in: int
    tokens_out: int
    model_calls: int
    note: str = ""


@dataclass
class EvalSummary:
    benchmark: str
    system: str
    model: str
    samples_per_task: int
    temperature: float
    tasks: int
    pass_at_1: float
    pass_at_k: dict[str, float]
    pass_at_1_ci95: tuple[float, float]
    dataset_source: str
    dataset_sha256: str
    dataset_complete: bool
    valid_for_reporting: bool
    tokens_in: int
    tokens_out: int
    wall_time_s: float
    started_at: str
    git_commit: str = ""
    per_task_first_pass: dict[str, bool] = field(default_factory=dict)


def wilson_ci(successes: int, n: int, z: float = 1.959963984540054) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, centre - margin), min(1.0, centre + margin))


def mcnemar_exact(b: int, c: int) -> float:
    """Two-sided exact McNemar p-value from discordant counts b and c."""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / (1 << n)
    return min(1.0, 2 * tail)


def evaluate(
    dataset: Dataset,
    system: BaselineSystem | NoesisSystem | ReferenceSystem,
    *,
    samples: int = 1,
    limit: int | None = None,
    timeout_s: float = 10.0,
    on_result: Callable[[SampleResult], None] | None = None,
) -> tuple[EvalSummary, list[SampleResult]]:
    """Generate + grade; runs the provider on its own event loop thread."""
    import threading
    from datetime import UTC, datetime

    tasks = dataset.tasks[:limit] if limit else dataset.tasks
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    started = time.perf_counter()
    started_at = datetime.now(UTC).isoformat()
    results: list[SampleResult] = []
    try:
        for task in tasks:
            for s in range(samples):
                try:
                    gen = system.generate(task, loop)
                    grade = (
                        run_program(build_program(task, gen.code), timeout_s=timeout_s)
                        if gen.code.strip()
                        else GradeResult(False, "error", "no code produced")
                    )
                except Exception as exc:  # a broken sample must not stop the run
                    gen = Generation(code="", note=f"{type(exc).__name__}: {exc}"[:200])
                    grade = GradeResult(False, "error", gen.note)
                r = SampleResult(
                    task.task_id,
                    s,
                    grade.passed,
                    grade.status,
                    grade.detail,
                    round(gen.duration_ms, 1),
                    gen.tokens_in,
                    gen.tokens_out,
                    gen.model_calls,
                    gen.note,
                )
                results.append(r)
                if on_result is not None:
                    on_result(r)
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)
    by_task: dict[str, list[SampleResult]] = {}
    for r in results:
        by_task.setdefault(r.task_id, []).append(r)
    ks = sorted({k for k in (1, 5, 10) if k <= samples})
    pak = {f"pass@{k}": round(sum(pass_at_k(len(v), sum(x.passed for x in v), k) for v in by_task.values()) / max(1, len(by_task)), 4) for k in ks}
    first = {t: v[0].passed for t, v in by_task.items()}
    p1 = pak.get("pass@1", 0.0)
    ci = wilson_ci(sum(first.values()), len(first))
    summary = EvalSummary(
        benchmark=dataset.name,
        system=system.name,
        model=str(getattr(system.provider, "model", "")),
        samples_per_task=samples,
        temperature=system.temperature,
        tasks=len(by_task),
        pass_at_1=p1,
        pass_at_k=pak,
        pass_at_1_ci95=(round(ci[0], 4), round(ci[1], 4)),
        dataset_source=dataset.source,
        dataset_sha256=dataset.sha256,
        dataset_complete=dataset.complete,
        valid_for_reporting=dataset.complete and limit is None,
        tokens_in=sum(r.tokens_in for r in results),
        tokens_out=sum(r.tokens_out for r in results),
        wall_time_s=round(time.perf_counter() - started, 1),
        started_at=started_at,
        git_commit=_git_commit(),
        per_task_first_pass=first,
    )
    return summary, results


def compare(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """Paired comparison of two summaries (same benchmark, same tasks)."""
    fa, fb = a["per_task_first_pass"], b["per_task_first_pass"]
    common = sorted(set(fa) & set(fb))
    if not common:
        raise ValueError("the two runs share no tasks")
    both = sum(1 for t in common if fa[t] and fb[t])
    only_a = sum(1 for t in common if fa[t] and not fb[t])
    only_b = sum(1 for t in common if fb[t] and not fa[t])
    neither = len(common) - both - only_a - only_b
    pa = (both + only_a) / len(common)
    pb = (both + only_b) / len(common)
    return {
        "benchmark": a["benchmark"],
        "systems": [a["system"], b["system"]],
        "models": [a["model"], b["model"]],
        "tasks_compared": len(common),
        "pass_at_1": [round(pa, 4), round(pb, 4)],
        "difference_pp": round((pb - pa) * 100, 2),
        "contingency": {"both": both, "only_" + a["system"]: only_a, "only_" + b["system"]: only_b, "neither": neither},
        "mcnemar_exact_p": round(mcnemar_exact(only_a, only_b), 6),
        "valid_for_reporting": bool(a.get("valid_for_reporting") and b.get("valid_for_reporting")),
    }


def write_outputs(outdir: Path, summary: EvalSummary, results: Sequence[SampleResult]) -> tuple[Path, Path]:
    import csv

    outdir.mkdir(parents=True, exist_ok=True)
    csv_path = outdir / f"{summary.benchmark}_{summary.system}_samples.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(asdict(results[0]).keys()) if results else ["task_id"])
        w.writeheader()
        for r in results:
            w.writerow(asdict(r))
    json_path = outdir / f"{summary.benchmark}_{summary.system}_summary.json"
    json_path.write_text(json.dumps(asdict(summary), indent=2), encoding="utf-8")
    return csv_path, json_path


def _git_commit() -> str:
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=5, check=False)
        return out.stdout.strip()
    except Exception:
        return ""


__all__ = [
    "BaselineSystem",
    "Dataset",
    "EvalSummary",
    "NoesisSystem",
    "ReferenceSystem",
    "SampleResult",
    "Task",
    "build_program",
    "compare",
    "evaluate",
    "extract_code",
    "load_humaneval",
    "load_mbpp",
    "mcnemar_exact",
    "run_program",
    "wilson_ci",
    "write_outputs",
]
