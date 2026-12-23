# Noesis architecture

This document describes the code as it is. Paths are relative to `backend/noesis/` unless noted.

## 1. Request flow

```
POST /v1/conversations/{id}/chat ──► RunManager.start()            services/runs.py
                                       │  (background task, bounded by MAX_CONCURRENT_RUNS)
                                       ▼
                         PlannerSvc.plan_async(goal, context)       services/kernel_services.py
                           context = last chat turns + recalled memories
                                       ▼
                         AgentSvc.execute(plan)
                           for each step in topological order:
                             kernel.spawn_agent(caps = agent.required_capabilities + tool hints + MODEL_INFERENCE)
                             kernel.bind_context(tools = workspace registry, user_id)
                             asyncio.to_thread(agent.run(state, ctx))   ← ctx.llm / ctx.tools / ctx.syscalls are kernel bridges
                             persist TaskExecution, append "tool" message, emit step_finished
                             kernel.release_agent()
                           synthesis → CriticAgent → ExecutorAgent(acceptance criteria)
                           store episodic memory, append assistant message, emit run_finished
                                       ▼
GET /v1/runs/{id}/events  ◄── Server-Sent Events (history replayed on connect)
```

Agents are synchronous (`dict` state in, `dict` state out) and run in worker threads. Every model, tool, retrieval and memory call they make goes back to the API event loop as a kernel syscall (`agents/llm.py`: `KernelLLM`, `KernelToolGateway`, `KernelSyscalls`). Persistence and syscalls therefore run on one event loop; provider HTTP clients stay bound to it.

### Orchestration: the twelve agents in a run

`services/orchestration.py` records a run as an ordered list of *stages*: `{agent, phase, title, status, summary, duration_ms, kind}`, where `kind` is `"step"` for a step of the plan and `"stage"` for orchestration work. Each stage is announced as `agent_started` / `agent_finished` on the run's event stream and the full list is stored on the outcome (`outcome.orchestration`), so a finished run can be drawn the same way as a live one.

`RunManager._run` opens with the Memory agent (recall) and the RAG agent (which documents are relevant; the planner gets their titles, not their text), then the Planner. `AgentSvc.execute` continues: the Orchestrator turns the plan's dependencies into waves and that order is the order the steps run in; each step is a stage; then the Tool agent inventories the workspace, the Executor writes candidate answers (the model's and a digest of the step results), the Judge picks the one consistent with the evidence (`JudgeAgent._judge_against_evidence`: written files, failed steps), the Critic scores it, the Executor issues the verdict, the Memory agent stores the episode through `MEMORY_WRITE`, and the Supervisor reports real tallies. Supporting agents run through `AgentSvc._support` as their own kernel agents with their own capability tables and make no model calls; `_stage_with_model` is used where a model is needed.

### Durability, approval and isolation

- **Runs survive a restart.** `RunManager._publish` saves a run to the `runs` table (`services/run_store.py`) at each checkpoint event (queued, run_started, step_finished, terminal). `RunManager.restore()` runs in the lifespan after the model probe: finished runs are loaded as they were; in-flight runs are resumed with `AgentSvc.execute(plan, completed=...)`, where the plan, the finished steps and the finished stages are all recovered from the saved event stream (`_resume_point`). A step's stage is closed before its `step_finished` event so a hard kill cannot lose it. A graceful shutdown leaves in-flight runs untouched; `MAX_RESUMES` bounds crash loops.
- **Approval gates.** `Kernel.syscall` calls `ApprovalGate.check` after the capability check and before the handler. A matching call waits on a future that `POST /v1/approvals/{id}` resolves; a timeout resolves it as denied. A refusal is returned as a denied `SysCallResult`, so it is traced and audited like a capability denial. `RunManager.on_approval` mirrors requests onto the run's event stream.
- **Sandbox.** `tools/sandbox.py` probes once whether `unshare` with user, mount, network, PID, IPC and UTS namespaces works, and runs commands through `tools/sandbox_init.py`, which remounts everything read-only except the workspace and applies rlimits before `exec`. The launcher refuses to touch mounts unless its mount namespace differs from its parent's. `TestRunnerTool` and `GitTool` both go through it; `/health/readyz` reports the level.
- **Repository work.** `services/repos.py` validates and shallow-clones a repository into a conversation's workspace (API process, with network). `build_tool_registry` adds `GitTool` when the workspace has `.git`; `FilesTool` refuses writes under `.git`. `CodingAgent._repository_snapshot` ranks files by relevance to the task and tracks which were shown in full; only those may be rewritten. After the steps, the Tool agent runs `git diff` (in the sandbox) and the patch is stored on the outcome (`outcome.diff`, `outcome.diff_stat`).
- **Offline intake and edits.** `repos.import_archive` turns an uploaded zip into a one-commit repository (entries with absolute paths, `..` or link modes are refused; an embedded `.git` is skipped); `REPO_LOCAL_ROOTS` allows clones from listed server folders. The coding agent replies with whole `files` and/or `edits` (find/replace). `CodingAgent._apply_edits` applies an edit only when its text occurs exactly once (trailing-whitespace tolerant) and returns the failures, which the repair loop sends back to the model. Files too large to show are rendered by `_excerpt` as an outline plus the lines around task keywords. The Reflection step receives the workspace's `git diff` in its state (`changes`).
- **`noesis code`.** `noesis/client_cli.py` is an HTTP client of the same API: it zips `git ls-files --cached --others --exclude-standard`, uploads it, follows the run's event stream, downloads the patch and runs `git apply` in the caller's repository.
- **Backup.** `routes/v1_backup.py`: `GET /backup` takes an SQLite online backup into a temporary directory and streams it; the copy is removed when the stream ends, however it ends. Dashboard session only; each download is an audit event.
- **Accounts.** One kind of account (`CurrentUser.roles == ("user",)`). Ownership checks (`can_access`) scope conversations, documents, memory, runs and approvals to their owner; model probe, usage summary, the full audit log and backup are open to every signed-in account.
- **Git on untrusted content.** `tools.git_env()` is the only environment git is ever started with: no global or system configuration, home pointed at a path that does not exist. `tools.is_git_dir()` recognises `.git` under any spelling a case-insensitive filesystem would accept.
- **Database tuning.** `database/sql.py` sets WAL, `synchronous=NORMAL`, `busy_timeout` and `foreign_keys=ON` on every SQLite connection. `KnowledgeService._embed_query` keeps the last 256 query vectors per embedding model.

## 2. Kernel (`kernel/`)

- `kernel.py` — `Kernel.syscall(handle, call, payload)` is the single trust boundary. It maps the syscall to a `(CapabilityOp, target)` pair, checks the agent's capability table, dispatches to a handler, and records a span (`syscall`, `agent_id`, `target`, `success`, `denied`, `latency_ms`). Spans are kept in a 10 000-entry ring buffer (`GET /v1/kernel/traces`).
- Handlers: `MODEL_CHAT` (registered ChatPort, provider-specific JSON mode / token limits), `TOOL_INVOKE` (the agent's bound workspace registry), `RAG_SEARCH`, `MEMORY_SEARCH`, `MEMORY_WRITE` (knowledge service), `MEMORY_READ`, `MODEL_ROUTE`, `GET_CLOCK`.
- `capabilities.py` — `Capability(op, target)` with glob targets; `PermissionDenied`.
- `model_router.py` — scored model profiles; the configured model is registered at startup.
- `scheduler.py`, `allocators.py`, `interrupts.py` — priority scheduler, token-quota allocator, interrupt delivery.

## 3. Agents (`agents/core.py`)

| Agent | Model-backed behaviour | Without a model |
|---|---|---|
| planner | JSON plan of 2–6 steps (+ reflection step) | seeded deterministic decomposition |
| research | answer with `[srcNN]` citations from fetched URLs, or model knowledge (stated) | plan-only report, needs seed URLs |
| coding | complete files → workspace → `pytest` → up to 2 repairs | step reports it needs a model |
| rag | answer only from retrieved passages, `[n]` citations | returns the passages |
| memory | recall / store via syscalls, model summarises recalled facts | recall / store without summary |
| tool | model chooses up to 4 calls from the tool manifest | runs explicit `calls` |
| reflection | issues + confidence vs. the goal, merged with tool-failure checks | heuristic checks |
| critic, judge | rubric scores / ranking | lexical heuristics |
| executor | deterministic tri-state verdict from acceptance criteria | same |
| supervisor, orchestrator | declarative fan-out/tree reports | same |

`AgentRoster` registers all twelve; `/v1/agents` lists them with their capability sets.

## 4. Tools (`tools/__init__.py`)

`ToolRegistry` with `FilesTool` (path-traversal guarded, `tree` listing), `TestRunnerTool` (pytest / script in a subprocess, scrubbed environment, timeout, host pytest plugins disabled), `WebFetchTool`, `PythonSandboxTool`, `ShellTool` (dry-run unless commands are allow-listed), plus GitHub/weather/calendar/email/DB adapters. Each run (or conversation) gets its own registry rooted at `WORKSPACE_ROOT/<conversation-or-run-id>`.

The test runner isolates processes, not a security sandbox: run the backend in its container (as the compose files do) so generated code cannot reach the host.

## 5. Knowledge and memory (`services/knowledge.py`, `rag/pipeline.py`)

- Ingest: parsers for text/Markdown/HTML/CSV/PDF/DOCX → 1 000-char chunks with 150-char overlap → `document_chunks` table, with embeddings when an embedding model is available.
- Search: BM25 over the user's chunks fused with cosine similarity by Reciprocal Rank Fusion. Hits carry document, chunk index and character span.
- Memory: `memories` table; recall = hybrid score × 0.7 + importance × 0.2 + recency × 0.1; access counts tracked; old, rarely used memories can be compressed to their summary.
- No external vector database is required. `database/qdrant.py` remains as an optional adapter (`pip install noesis[qdrant]`).

## 6. Model access (`llm/`, `services/llm_setup.py`)

Providers call the HTTP APIs directly with httpx: Ollama, OpenAI-compatible (OpenAI, OpenRouter, llama.cpp), Anthropic, Gemini; `FailoverProvider` wraps a primary and a fallback. `configure_llm` probes the configured provider at startup (`LLM_MODE=auto`: Ollama must be up and the model pulled) and re-probes every 30 s while unavailable.

## 7. API and auth (`api/`)

- `main.py` — app factory and lifespan: DI container → kernel → plugins → database → first-account bootstrap → knowledge service → model probe → services → `RunManager`.
- `auth.py` — `current_user` dependency: a dashboard session (JWT `sub` = user UUID) or a personal API key (`nsk_…`, looked up by SHA-256 in `api_keys`; `services/api_keys.py`), `AUTH_MODE=disabled` local user, admin bootstrap. `request.state.auth_kind` tells the two apart, and key management (`routes/v1_keys.py`) requires a session. Resource routers are mounted with `Depends(current_user)`; ownership checks return 404 for other users' data.
- Routes: `routes/v1_m5.py` (conversations, agents, plan/execute, documents, memory, UAP), `routes/v1_runs.py` (runs, SSE, files, chat, model status), `routes/v1_m3.py` (auth, observability summary), `routes/kernel.py`, `routes/health.py` (SQL required; Redis/Qdrant optional), `routes/bench_results.py`, `routes/llm_benchmark.py` (capability-token or signed-in user).
- Responses use the envelope `{ok, data, error, request_id, meta}`.
- Scopes: an API key carries scope names (`services/api_keys.SCOPES`); `current_user` puts them on `request.state.scopes` (a session has all). `require_scope("api")` guards the REST routers in `routes/v1.py` (`"api"` or `"runs"` for the runs router); the OpenAI-compatible route and each MCP tool check the one scope they need; and `assistant.capabilities_for` turns scopes into the capability table of the per-request kernel agent, so the kernel refuses what the scope does not grant.
- Audit: `services/audit.py` owns the `audit_log` table. `Kernel.set_audit_sink` delivers every syscall span with the acting user and actor (`"session"` or `"api_key:<prefix>"`); agents inherit both at spawn from a context variable that `RunManager` sets for the run's task (`kernel.set_acting`), so a whole run is attributed without threading the caller through the runtime. One writer task batches rows and extends the hash chain (`hash = sha256(prev_hash + canonical JSON of the entry)`); `verify` walks it. `routes/v1_audit.py` lists, verifies and exports.
- Integrations: `routes/openai_compat.py` (`/v1/models`, `/v1/chat/completions`; OpenAI wire format, no envelope) and `routes/mcp_server.py` (`POST /mcp`, stateless JSON-RPC over Streamable HTTP; refuses browser origins outside `CORS_ORIGINS`). Both work through `services/assistant.py`: each request spawns a short-lived kernel agent bound to the caller with `MODEL_INFERENCE`, `RAG_SEARCH` and `MEMORY_*` capabilities, so retrieval, memory access and model calls (including streamed ones, via `Kernel.model_chat_stream`) are checked and traced like any run. `noesis-agent` and the `run_agent` tool start an ordinary run through `RunManager`.

## 8. Persistence (`database/`)

SQLAlchemy 2 async; SQLite by default, Postgres-compatible types. Migrations: `alembic/versions/0001`–`0007`. Containers run `python -m noesis.database.migrate` on start, which also adopts databases created by `create_all()` in development. Development startup additionally adds missing nullable columns to old SQLite files.

## 9. Frontend (`frontend/`)

Next.js 14 App Router. `src/lib/api/client.ts` (typed client), `src/lib/api/http.ts` (envelope unwrapping, token refresh), `src/lib/auth.tsx` (session), `src/lib/hooks/useRunStream.ts` (fetch-based SSE so the bearer token can be sent). `app/api/backend/[...path]/route.ts` proxies to `BACKEND_BASE_URL` at runtime and streams SSE. Pages: dashboard, chat, runs, agents, documents, memory, observability, benchmarks, settings, login.

## 10. Deployment

- `docker-compose.yml`: Ollama + model pull + API + dashboard; `docker-compose.gpu.yml` adds an NVIDIA GPU.
- `deploy/jetson/`: host-networked compose file and `setup.sh` for Jetson Orin.
- Images: `backend/Dockerfile` (uv.lock, non-root, migrations on start, one worker because run state is in-process), `frontend/Dockerfile` (standalone Next.js). Both build for `linux/amd64` and `linux/arm64` in CI.

## 11. Invariants worth keeping

1. Agents never call providers, tools or storage directly inside a kernel run — only through `ctx.llm`, `ctx.tools`, `ctx.syscalls`.
2. A step's capability table is the agent's `required_capabilities` plus its tool hints; widen it in code, not at runtime.
3. Heuristic paths stay deterministic (no wall clock, no unseeded randomness) so tests and the reproducibility manifest stay stable.
4. A run's verdict must reflect reality: failed or skipped steps block sign-off.
5. Metrics and event listeners must never break a run (they are wrapped).
