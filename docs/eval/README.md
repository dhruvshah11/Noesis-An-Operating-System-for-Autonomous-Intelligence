# Evaluation

This directory holds evaluation procedures and results. **Only results produced by the procedure below count as measured functional correctness.** Everything else in this directory is legacy material (see the last section).

## What is measured

`backend/scripts/eval_codegen.py` (library code in `backend/noesis/benchmarks/codegen.py`) measures **functional correctness** on two public benchmarks:

| Benchmark | Tasks | Source | Grading |
|---|---|---|---|
| HumanEval | 164 | `HumanEval.jsonl.gz` from the official `openai/human-eval` repository | the task's `check(candidate)` function |
| MBPP | 500 (test split, task ids 11–510) | `mbpp.jsonl` from `google-research/mbpp` | the task's `test_list` assertions (after `test_setup_code`) |

For every sample the harness builds one program (candidate code + setup + official tests) and runs it with `python -I` in a fresh temporary directory, with a scrubbed environment and a timeout. A sample passes only when that process exits 0. Nothing is self-assessed: the model never sees the official tests and its own opinion of its code is not used.

Three systems can be evaluated with the same model:

| `--system` | What produces the code |
|---|---|
| `baseline` | one chat call to the model, code extracted from the reply |
| `noesis` | the Noesis `CodingAgent`: writes `solution.py` plus its own tests, runs them with pytest, repairs up to twice; `solution.py` is then graded by the official tests |
| `reference` | the benchmark's own reference solutions — a check of the grader, not of any model |

### Statistics

- **pass@k** uses the unbiased estimator of Chen et al. (2021): with *n* samples per task and *c* passing, pass@k = 1 − C(n−c, k) / C(n, k), averaged over tasks. Only k ≤ n is reported.
- **95 % confidence interval** for pass@1 (first sample per task): Wilson score interval.
- **Baseline vs Noesis**: exact two-sided McNemar test on the per-task first-sample outcomes (same tasks, same model). `eval_compare.py` refuses to compare runs on different benchmarks and warns when the models differ or a run is not valid for reporting.

### Validity flags

Each summary JSON records the dataset SHA-256, task count, git commit, model, temperature and sample count. `valid_for_reporting` is `true` only when the full benchmark was run (no `--limit`, complete dataset). Do not report numbers from a summary where it is `false`.

## Grader check (done)

The grader was run on the official reference solutions. Both pass every task, so a failing model sample is a real failure, not a harness artefact:

| Benchmark | Reference pass@1 | File |
|---|---|---|
| HumanEval | 164 / 164 | [`codegen/humaneval_reference_summary.json`](codegen/humaneval_reference_summary.json) |
| MBPP | 500 / 500 | [`codegen/mbpp_reference_summary.json`](codegen/mbpp_reference_summary.json) |

No model results are committed yet: they must be produced on a machine with the model available (a laptop with Ollama, or the Jetson).

## How to run

From `backend/`, with the model pulled (`ollama pull qwen2.5-coder:7b`) and Ollama running:

```bash
uv run python scripts/eval_codegen.py --benchmark humaneval --system reference
```

```bash
uv run python scripts/eval_codegen.py --benchmark humaneval --system baseline --model qwen2.5-coder:7b --temperature 0
```

```bash
uv run python scripts/eval_codegen.py --benchmark humaneval --system noesis --model qwen2.5-coder:7b --temperature 0
```

```bash
uv run python scripts/eval_compare.py ../docs/eval/codegen/humaneval_baseline_summary.json ../docs/eval/codegen/humaneval_noesis_summary.json ../docs/eval/codegen/humaneval_compare.json
```

Repeat with `--benchmark mbpp`. Notes:

- Output goes to `docs/eval/codegen/<benchmark>_<system>_{samples.csv,summary.json}`. Use `--outdir` to keep runs of different models apart (files are named by benchmark and system, not model).
- pass@10: `--samples 10 --temperature 0.8` (ten generations per task — budget roughly ten times the time).
- Hosted model: `--provider openai --model gpt-4o-mini` (needs the matching API key in the environment).
- `--limit 5` is useful as a smoke test; such results are marked `valid_for_reporting: false`.
- Offline: download the dataset once and pass `--dataset path/to/file`.
- Generated code runs as a subprocess on the evaluation machine. The backend image ships both scripts, so you can run them inside the container instead of on your workstation:

  ```bash
  docker compose exec backend python scripts/eval_codegen.py --benchmark humaneval --system noesis --temperature 0 --outdir /app/eval
  ```

  ```bash
  docker compose cp backend:/app/eval ./eval-results
  ```

## SE-50

`backend/scripts/bench_se50_batch.py` runs the 50 Noesis-SE tasks through the full pipeline. SE-50 has no reference tests, so its "pass" is the **executor's sign-off** — a self-assessed rate. Its summary says so (`metric_definition`, `valid_as_functional_accuracy: false`). Use it to track pipeline behaviour (latency, sign-off, critic scores), never as accuracy.

## Legacy material in this directory

The following were produced before this harness existed and **do not measure functional correctness** (they graded on executor sign-off or heuristics, or are smoke/dry runs with placeholder systems): `results_*_smoke/`, `verify_tables_*`, `w7_*`, `paper_tables/`, `figures/`, `se50_determinism_3runs.csv*`, the milestone evidence files and `viva_qa_cheat_sheet.md`. The determinism manifest (`determinism_manifest*.csv`) is still valid for what it measures: byte-identical replay of the deterministic (no-model) pipeline.

Thesis Chapter 6 (`docs/thesis/chapters/06_evaluation.md`) now reports measured results only: the grader check above, a 5-task smoke test on a Jetson Orin, and the determinism manifest re-run on the current code (`docs/eval/determinism/determinism_manifest_20261206.csv`). Full-benchmark model results are listed there as pending. The paper's evaluation section (`docs/paper/`) and the older scaffold `docs/thesis/Ch06_Evaluation_scaffold.md` are still marked **UNVERIFIED**.
