# Chapter 6 — Evaluation & Results

> **Status: measured results only.** Every number in this chapter comes from a run that is committed to the repository or reproducible with the command given next to it. Results that have not been measured yet are listed as pending in §6.7 and are not estimated anywhere.
>
> This chapter replaces an earlier draft whose result tables (five-system comparison, memory ablation, laptop and Jetson throughput and energy, token economics) were not produced by any run. Those tables have been removed rather than revised.

## 6.0 What Is Evaluated and How

**Functional correctness.** Code generation is measured with the evaluation harness in `backend/noesis/benchmarks/codegen.py`, driven by `backend/scripts/eval_codegen.py` (procedure in `docs/eval/README.md`). Two public benchmarks are used: HumanEval [29] (164 tasks, `HumanEval.jsonl.gz` from `openai/human-eval`) and MBPP [3] (500 tasks, test split, task ids 11–510). For every sample the harness assembles one program from the candidate code, the task's setup code and the task's official tests, and runs it with `python -I` in a fresh temporary directory with a scrubbed environment and a timeout. A sample passes only if that process exits with status 0. The model never sees the official tests, and no self-assessment by the system enters the score.

Three systems can be run against the same model:

| `--system` | What produces the code |
|---|---|
| `baseline` | one chat call to the model; code is extracted from the reply |
| `noesis` | the Noesis `CodingAgent`: writes `solution.py` and its own tests, runs them with pytest, and repairs up to twice; `solution.py` is then graded by the official tests |
| `reference` | the benchmark's own reference solutions (a check of the grader, not of a model) |

**Statistics.** pass@k uses the unbiased estimator of Chen et al. [29]. The 95 % confidence interval for pass@1 is the Wilson score interval [30]. Baseline and Noesis runs are compared with the exact two-sided McNemar test [27] on per-task outcomes (`backend/scripts/eval_compare.py`). Each summary records the dataset SHA-256, task count, git commit, model, temperature and sample count, and marks itself `valid_for_reporting` only when the complete benchmark was run.

**Hardware.** Two environments were used:

- *Development container* (x86-64 Linux): software verification (§6.6) and the determinism manifest (§6.2).
- *NVIDIA Jetson Orin* with 8 GB of unified memory (7 GB reported usable), JetPack 6 (Jetson Linux R36.4.7), power mode MAXN SUPER. Ollama was installed natively with its official installer (JetPack 6 build). The chat model was `qwen2.5-coder:3b`, which `deploy/jetson/setup.sh` selects automatically for 8 GB boards, and the embedding model was `nomic-embed-text`. The Noesis backend and dashboard ran as Docker containers built on the board, with host networking.

## 6.1 RQ1: Functional Correctness on HumanEval and MBPP

### 6.1.1 Grader validation

Before any model is scored, the grader must accept every correct solution; otherwise failing samples could be harness artefacts. The harness was run on the official reference solutions of both benchmarks (Table 6.1).

**Table 6.1 — Grader validation on the official reference solutions**

| Benchmark | Tasks passed | pass@1 (95 % Wilson CI) | Dataset SHA-256 (prefix) | Summary file |
|---|---|---|---|---|
| HumanEval | 164 / 164 | 100 % (97.7 – 100) | `b796127e635a` | `docs/eval/codegen/humaneval_reference_summary.json` |
| MBPP | 500 / 500 | 100 % (99.2 – 100) | `ccf64ceae9c5` | `docs/eval/codegen/mbpp_reference_summary.json` |

Both runs used commit `141b19f` and took 4.0 s and 12.8 s respectively. Since every reference solution passes, a failing model sample is a real failure of that sample.

### 6.1.2 Smoke test on the Jetson Orin

A five-task smoke test was run on the Jetson with the Noesis system (`./test.sh quick-eval`, i.e. `eval_codegen.py --benchmark humaneval --system noesis --temperature 0 --limit 5`). Table 6.2 lists the per-task outcome.

**Table 6.2 — Noesis + `qwen2.5-coder:3b` on Jetson Orin, HumanEval tasks 0–4 (temperature 0, one sample per task)**

| Task | Official tests | Time (s) | Model calls | Tokens in | Tokens out |
|---|---|---|---|---|---|
| HumanEval/0 | passed | 78.9 | 3 | 2 507 | 1 205 |
| HumanEval/1 | error | 351.3 | 2 | 1 084 | 6 000 |
| HumanEval/2 | passed | 377.1 | 3 | 2 762 | 6 360 |
| HumanEval/3 | passed | 15.9 | 1 | 342 | 243 |
| HumanEval/4 | passed | 21.1 | 1 | 344 | 335 |
| **Total** | **4 / 5** | **844.3 (14.1 min)** | **10** | **7 039** | **14 143** |

pass@1 on these five tasks is 80 % with a 95 % Wilson interval of 37.6 – 96.4 %. The summary is marked `valid_for_reporting = false` because only 5 of 164 tasks were run.

These numbers show that the complete pipeline works on the device with a real model: planning, code generation, self-written tests, repair attempts and official grading. They are not an estimate of HumanEval accuracy. The interval spans most of the possible range, and the first five HumanEval tasks are not a random sample. Two observations are still informative: the two tasks solved with a single model call took 16–21 s, whereas the three that needed further calls took 79–377 s and up to 6 360 output tokens. Repair attempts therefore dominate both latency and token use on the device.

### 6.1.3 Full-benchmark results

Full HumanEval and MBPP runs for both `baseline` and `noesis` have not been completed yet (§6.7). No accuracy figure for either system is claimed in this thesis until they are.

## 6.2 RQ2: Determinism of the Seeded Pipeline

The determinism manifest (`backend/scripts/determinism_manifest.py`) runs the deterministic pipeline path, which makes no model calls, repeatedly on five fixed goals with a fixed seed. It hashes the aggregate pipeline JSON of every run with SHA-256 after removing wall-clock fields. Equal (goal, seed) pairs should give equal hashes, and different goals should give different hashes.

The manifest was re-run on the current code (commit `db09816`, 6 December 2026) with `python scripts/determinism_manifest.py --runs 20 --seeds 42`. The raw rows and summary are committed as `docs/eval/determinism/determinism_manifest_20261206.csv` and `.summary.json`.

**Table 6.3 — Determinism manifest, 5 goals × 20 runs, seed 42**

| Goal | Runs | Distinct SHA-256 | Same-goal pairs identical | Pipeline status | Median time per run (ms, runs 2–20) |
|---|---|---|---|---|---|
| G0 Rust CLI todo list | 20 | 1 | 400 / 400 | FAILED | 0.488 |
| G1 Visitor-pattern refactor | 20 | 1 | 400 / 400 | FAILED | 0.427 |
| G2 TypeScript Zod payments schema | 20 | 1 | 400 / 400 | FAILED | 0.462 |
| G3 18-week capstone Gantt plan | 20 | 1 | 400 / 400 | FAILED | 0.453 |
| G4 Six-tier memory summary | 20 | 1 | 400 / 400 | SUCCESS | 0.470 |
| **All** | **100** | **5** | **2 000 / 2 000** | | |

Every run of a goal produced the same hash (reproducibility score 1.0), and the five goals produced five different hashes, so the manifest also discriminates between goals. The 100 runs took 2.2 s in total with no model calls.

Two qualifications apply. First, the property is replay identity, not task success: in this model-free mode four of the five goals end in a `FAILED` pipeline status, and they reproduce that failure exactly. Second, the result covers only the deterministic path. Runs that call a language model are not bit-reproducible in general, because the model's output is not.

## 6.3 RQ3: Contribution of the Six-Tier Memory

The contribution of the six-tier memory bus to task success has **not been measured**. The evaluation harness has no switch that replaces the tiered memory with a flat store, and no ablation run exists. The earlier per-category and leave-one-contribution-out ablation tables have therefore been removed.

Measuring this requires (i) a configuration flag that routes all memory reads and writes to a single tier, (ii) runs of a benchmark that actually exercises memory across steps (single-function benchmarks such as HumanEval do not), and (iii) a paired comparison with McNemar's test on the same tasks and model.

## 6.4 RQ4: Deployment on the Jetson Orin

**Procedure.** Noesis was installed on the board with `deploy/jetson/setup.sh`, which detects the platform, picks a model by memory size, writes a configuration file with a random secret key, installs Ollama with its official installer, pulls the models, builds the two container images on the board and starts them. No component was rebuilt from source, no memory split was configured (the Orin's memory is unified), and Redis and Qdrant were not used: both are optional and reported as disabled when unconfigured.

**Problems found on real hardware.** The first installation surfaced two problems that the development environment could not show. Both were fixed in the repository (pull request #18):

1. The board's user was not yet in the `docker` group, so the build step failed with "permission denied" after the models had already been downloaded. The script now checks Docker access before downloading anything and prints the fix.
2. Another service on the board already listened on port 8000. With host networking the backend could not bind that port, and the health check reached the other program, which answered 404. The API and dashboard ports are now configurable (`API_PORT`, `WEB_PORT`), and the script refuses to start when a port is taken. The board then ran Noesis with the API on port 8010.

**Measurements.** Table 6.4 lists what was measured on the board.

**Table 6.4 — Measured on Jetson Orin (8 GB, JetPack 6, MAXN SUPER, `qwen2.5-coder:3b`)**

| Quantity | Value | How it was measured |
|---|---|---|
| Service health | database, model, dashboard: pass | `./test.sh check` |
| Generation speed | 17.8 tokens/s | one 48-token chat completion with the model already loaded (`./test.sh check`, N = 1) |
| Time per benchmark task | 15.9 – 377.1 s (median 78.9 s) | Table 6.2 |
| End-to-end use | first-run admin setup and chat used from a browser on the local network | manual |

The generation speed is a single short measurement, not a sustained-throughput benchmark. Power draw and energy per token were **not measured**; a power meter or `tegrastats` logging during a full run would be needed.

## 6.5 RQ5: Token Use and Cost

Inference runs locally, so there is no per-token API cost. The only measured token counts are those of the smoke test (Table 6.2): 7 039 input and 14 143 output tokens for five tasks, about 4 200 tokens per task. The three tasks that needed more than one model call used 19 918 of the 21 182 tokens (94 %). Electricity cost and carbon footprint were not measured. The earlier cost and carbon comparison has been removed because its token totals did not come from a run.

## 6.6 Software Verification

The implementation was verified by automated tests and by end-to-end runs of the deployed stack.

**Table 6.5 — Verification status (repository `main`, December 2026)**

| Check | Result |
|---|---|
| Backend tests (`pytest`) | 378 passed; 74.6 % line coverage, 70 % line + branch coverage |
| Coverage of the capability-gate code | `kernel/capabilities.py` 70 %, `api/middleware/capability_gate.py` 72 %, `kernel/kernel.py` 73 % (line + branch) |
| Static typing (`mypy`, strict) | no issues in 78 source files |
| Lint (`ruff`) | clean |
| Continuous integration | backend tests on Ubuntu and Windows with Python 3.12 and 3.13; frontend type-check, lint, unit tests and accessibility audit; amd64 and arm64 container builds; compose stack smoke test |
| Jetson stack, end to end (scripted model) | first-run setup, a coding request that writes `mathx.py` and passing tests, and a question answered from an uploaded document, driven through the browser |

Verification found defects that unit tests alone had not. Each was fixed and has a regression test that fails on the previous code:

- In the container images every model call failed, because the HTTP clients requested HTTP/2 without the `h2` package installed. Agents silently fell back to heuristics.
- The kernel scheduler could not queue any task; a task that exceeded its time slice was re-queued forever; cancellations were never counted.
- Allocating memory above the hard cap raised `TypeError` instead of the out-of-memory interrupt.
- The Qdrant adapter called a client method that no longer exists; the Qdrant health probe always failed.
- `noesis run` crashed on every full-pipeline run; benchmark refresh silently did nothing; empty model output skipped the repair path.

## 6.7 Pending Measurements

**Table 6.6 — Not yet measured**

| Measurement | Command (from `deploy/jetson` on the board) | Expected duration on the Jetson |
|---|---|---|
| HumanEval, baseline and Noesis, with McNemar comparison | `./test.sh eval` | about 8 – 10 h |
| MBPP, baseline and Noesis, with McNemar comparison | `./test.sh eval mbpp` | longer than HumanEval (500 tasks) |
| Six-tier memory ablation (RQ3) | requires a flat-memory switch in the code (§6.3) | — |
| Power and energy per token (RQ4) | `tegrastats` logging or an external meter during a full run | — |

When these runs exist, their summary files will be committed under `docs/eval/codegen/` and the tables above extended with them.

## 6.8 Threats to Validity

**Sample size.** The only model-based accuracy measurement covers five tasks, so its confidence interval is too wide to support any accuracy claim (§6.1.2).

**Model choice.** The Jetson results use `qwen2.5-coder:3b`, the largest model that fits comfortably in 8 GB alongside the application. Results with the 7B model that the laptop configuration uses by default may differ and have not been measured.

**Benchmark contamination.** HumanEval and MBPP are public and may appear in the model's training data, which would inflate absolute scores for both systems alike. A paired baseline-versus-Noesis comparison on the same model limits, but does not remove, this effect.

**Self-written tests.** In the `noesis` system the agent writes and runs its own tests before grading. These never influence the score, which comes only from the official tests, but they affect how many repair attempts are made and therefore cost and latency.

**Determinism scope.** The determinism result (§6.2) holds for the model-free path only and says nothing about whether those runs succeed.

---

**Inline references for Chapter 6 (cross-chapter pool):**

[3] Austin et al., "Program Synthesis with Large Language Models," *arXiv:2108.07732*, 2021.  
[27] McNemar, Q., "Note on the sampling error of the difference between correlated proportions or percentages," *Psychometrika*, vol. 12, no. 2, pp. 153–157, 1947.  
[29] Chen et al., "Evaluating Large Language Models Trained on Code," *arXiv:2107.03374*, 2021.  
[30] Wilson, E. B., "Probable inference, the law of succession, and statistical inference," *Journal of the American Statistical Association*, vol. 22, no. 158, pp. 209–212, 1927.
