"""Evaluate functional correctness on HumanEval or MBPP.

Examples (model served by Ollama; set OLLAMA_BASE_URL if it is not local)::

    # single-model baseline vs. the Noesis coding agent, same model, full HumanEval
    python scripts/eval_codegen.py --benchmark humaneval --system baseline --model qwen2.5-coder:7b
    python scripts/eval_codegen.py --benchmark humaneval --system noesis   --model qwen2.5-coder:7b
    python scripts/eval_compare.py docs/eval/codegen/humaneval_baseline_summary.json \
                                   docs/eval/codegen/humaneval_noesis_summary.json

    # quick smoke test on 10 tasks (marked valid_for_reporting=false)
    python scripts/eval_codegen.py --benchmark mbpp --system baseline --limit 10

Datasets are downloaded once from the official repositories and cached under
benchmarks/; pass --dataset to use a local copy.  Every summary records the
dataset source and SHA-256, model, system, sampling settings and git commit.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_ROOT))

from noesis.benchmarks.codegen import BaselineSystem, NoesisSystem, ReferenceSystem, evaluate, load_humaneval, load_mbpp, write_outputs


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--benchmark", choices=["humaneval", "mbpp"], required=True)
    ap.add_argument(
        "--system", choices=["baseline", "noesis", "reference"], required=True, help="reference = grade the official solutions (grader check)"
    )
    ap.add_argument("--provider", default=None, help="ollama | openai | anthropic | gemini | openrouter (default: settings)")
    ap.add_argument("--model", default=None, help="model id (default: DEFAULT_MODEL)")
    ap.add_argument("--samples", type=int, default=1, help="samples per task (pass@k needs k <= samples)")
    ap.add_argument("--temperature", type=float, default=0.2)
    ap.add_argument("--limit", type=int, default=None, help="first N tasks only (results marked not for reporting)")
    ap.add_argument("--timeout", type=float, default=10.0, help="seconds per test execution")
    ap.add_argument("--dataset", default=None, help="local dataset file instead of downloading")
    ap.add_argument("--outdir", default=str(BACKEND_ROOT.parent / "docs" / "eval" / "codegen"))
    args = ap.parse_args(argv)

    loader = load_humaneval if args.benchmark == "humaneval" else load_mbpp
    dataset = loader(args.dataset, cache_dir=BACKEND_ROOT / "benchmarks" / args.benchmark)
    if args.system == "reference":
        system = ReferenceSystem()
    else:
        from noesis.llm import get_provider

        provider = get_provider(args.provider, model=args.model, temperature=args.temperature, use_fallback=False)
        system = (BaselineSystem if args.system == "baseline" else NoesisSystem)(provider, temperature=args.temperature)
    n = min(len(dataset.tasks), args.limit or len(dataset.tasks))
    model = getattr(system.provider, "model", "")
    print(f"[eval] {args.benchmark} · {args.system} · {model} · {n} tasks × {args.samples} samples · source={dataset.source}", flush=True)
    done = {"n": 0, "passed": 0}

    def progress(r) -> None:
        done["n"] += 1
        done["passed"] += int(r.passed)
        mark = "✓" if r.passed else "✗"
        print(f"  {mark} {r.task_id}#{r.sample} {r.status:<7} {r.duration_ms / 1000:6.1f}s  ({done['passed']}/{done['n']} passed)", flush=True)

    summary, results = evaluate(dataset, system, samples=args.samples, limit=args.limit, timeout_s=args.timeout, on_result=progress)
    csv_path, json_path = write_outputs(Path(args.outdir), summary, results)
    lo, hi = summary.pass_at_1_ci95
    print(f"[eval] pass@1 = {summary.pass_at_1:.3f} (95% CI {lo:.3f}–{hi:.3f}) {summary.pass_at_k}")
    print(f"[eval] valid_for_reporting = {summary.valid_for_reporting}")
    print(f"[eval] wrote {csv_path} and {json_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
