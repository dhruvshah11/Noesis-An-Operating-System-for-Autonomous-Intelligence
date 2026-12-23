<div align="center">

# Noesis

**An offline software engineer and document assistant that runs on a box you own.**
Twelve agents plan, write and test code, and answer from your documents. Every action they take is checked by a capability kernel and written to a tamper-evident audit log.

Use it from the dashboard, from your terminal (`noesis code "fix the bug"`), from any **OpenAI-compatible client**, or as an **MCP server** inside your editor.
Runs on a laptop, a server, or an **NVIDIA Jetson Orin** with a local model. No cloud account needed.

Created by **Dhruv Shah**.

[![Backend CI](https://github.com/dhruvshah11/Noesis-An-Operating-System-for-Autonomous-Intelligence/actions/workflows/backend-ci.yml/badge.svg)](https://github.com/dhruvshah11/Noesis-An-Operating-System-for-Autonomous-Intelligence/actions/workflows/backend-ci.yml)
[![Frontend CI](https://github.com/dhruvshah11/Noesis-An-Operating-System-for-Autonomous-Intelligence/actions/workflows/frontend-ci.yml/badge.svg)](https://github.com/dhruvshah11/Noesis-An-Operating-System-for-Autonomous-Intelligence/actions/workflows/frontend-ci.yml)
[![Docker](https://github.com/dhruvshah11/Noesis-An-Operating-System-for-Autonomous-Intelligence/actions/workflows/docker.yml/badge.svg)](https://github.com/dhruvshah11/Noesis-An-Operating-System-for-Autonomous-Intelligence/actions/workflows/docker.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](backend/pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

[Quick start](#quick-start-docker) · [Offline software engineer](#an-offline-software-engineer) · [Use it from your tools](#use-it-from-your-tools) · [How a run works](#how-a-run-works) · [Jetson Orin](#nvidia-jetson-orin) · [Known limits](#known-limits)

<img src="docs/assets/orchestration.png" alt="A finished run: the orchestrator at the centre with the eleven other agents around it, all ticked, next to the list of what each one did" width="880">

</div>

---

## Why Noesis

- **Your code and documents stay on your machine.** A local model through [Ollama](https://ollama.com), SQLite for storage, no external service required. Hosted models are an option, not a dependency.
- **It works on real projects.** Run `noesis code "<task>"` in any git repository, upload a project as a zip, or attach a repository in a chat. The agents change the code, run the tests, review the diff and hand you a patch. Nothing is committed or pushed for you ([offline software engineer](#an-offline-software-engineer)).
- **Agents that check their own work.** The coding agent runs `pytest` on what it wrote and repairs failures. A failing test is reported as a failed step, not papered over.
- **Twelve agents, each with a job, and you can watch them do it.** The dashboard shows them light up as they work and lists what each one actually did.
- **Answers from your documents, with citations.** Upload PDF, DOCX, Markdown, HTML or CSV; retrieval is hybrid (BM25 + embeddings) and every claim points back to a passage.
- **Nothing happens off the record.** Each agent gets only the capabilities its job needs. Every model call, tool call, search and memory access is a kernel syscall: checked, and written to a permanent, hash-chained [audit log](#audit-log) together with who was behind it.
- **A person can be in the loop.** List the actions that need a human yes ([approval gates](#approval-gates)); the kernel pauses them until you approve or deny in the dashboard.
- **Generated code runs in a sandbox, and runs survive a restart.** Tests execute with no network and a read-only filesystem where the host allows it; a run interrupted by a restart continues from its last finished step.
- **It plugs into the tools you already use.** An OpenAI-compatible API and an MCP server ship in the box. An API key can be limited to exactly what a tool needs and given an expiry date; the limit is enforced by the kernel, not just by the route.
- **Small enough to read.** One FastAPI service and one Next.js dashboard. Strict mypy, 500+ backend tests and 140+ frontend tests run in CI on Linux and Windows.

## Quick start (Docker)

```bash
git clone https://github.com/dhruvshah11/Noesis-An-Operating-System-for-Autonomous-Intelligence.git noesis
cd noesis
cp .env.example .env
```

Set `SECRET_KEY` in `.env` (generate one with `openssl rand -hex 32`), then:

```bash
docker compose up -d --build
```

Open <http://localhost:3000>. The first visit creates your account (or set `ADMIN_EMAIL` / `ADMIN_PASSWORD` in `.env`). The `ollama-pull` service downloads `qwen2.5-coder:7b` and `nomic-embed-text` in the background; the API picks the model up automatically when the download finishes (Settings shows the status).

Then try it: open **Chat**, ask for something small ("write a module that parses ISO-8601 durations, with tests"), and watch the agents work. Upload a document under **Documents** and ask a question about it to see cited answers.

NVIDIA GPU on a Linux/Windows machine:

```bash
docker compose -f docker-compose.yml -f docker-compose.gpu.yml up -d --build
```

Hosted model instead of Ollama: set `DEFAULT_PROVIDER` (`openai`, `anthropic`, `gemini` or `openrouter`), the matching API key and `CHAT_MODEL` in `.env`.

### NVIDIA Jetson Orin

```bash
cd deploy/jetson
./setup.sh
```

The script detects JetPack and memory, picks a model size (3B on Orin Nano 8 GB, 7B on Orin NX 16 GB, 14B on AGX Orin), installs and starts Ollama natively (or in a jetson-containers image with `--container-ollama`), pulls the models and starts Noesis. `./test.sh check` then verifies the installation end to end. See [deploy/jetson/README.md](deploy/jetson/README.md).

## Use it from your tools

Create a key in the dashboard under **Settings → API keys & integrations**. A key acts as you and sees only your documents, memories and runs. It is shown once and stored only as a hash; revoke it any time from the same page.

<p align="center"><img src="docs/assets/integrations.png" alt="Creating a limited API key in Settings: permissions, expiry and copy-paste connection examples" width="820"></p>

### Limited keys

A key has full access by default. Choose **Limited** to grant only some of these, and optionally an expiry of 30 days, 90 days or a year:

| Scope | Lets the key | Used by |
|---|---|---|
| `documents:read` | Search and list your documents | `search_documents`, `list_documents`, grounding in `noesis-chat` |
| `memory:read` | Recall your long-term memories | `recall_memory`, grounding in `noesis-chat` |
| `memory:write` | Store new memories | `remember` |
| `chat` | Ask the model | `noesis-chat`, `ask` |
| `runs` | Start agent runs and read their results | `noesis-agent`, `run_agent`, `get_run`, `/v1/runs` |
| `api` | Everything, including the rest of the REST API | full access |

How it is enforced: the request is served by a short-lived kernel agent that is spawned with only the capabilities the key's scopes map to, so a `documents:read` key cannot write memory even if a route forgot to check. An MCP client is offered only the tools its key may call, and `noesis-chat` grounds its answer only in what the key may read. One thing to know: a run's agents work with your full data, so `runs` is a broad permission.

The API listens on port 8000 (`http://localhost:8000`). The dashboard forwards to it as well, so `http://<host>:3000/api/backend` works wherever only the dashboard port is reachable.

### OpenAI-compatible API

Point any client that lets you set an OpenAI base URL at `/v1`:

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8000/v1", api_key="nsk_...")
reply = client.chat.completions.create(
    model="noesis-chat",
    messages=[{"role": "user", "content": "What does the handbook say about power budgets?"}],
)
print(reply.choices[0].message.content)
```

| Model | What you get | Speed |
|---|---|---|
| `noesis-chat` | One call to your model, grounded in passages retrieved from your documents and in your long-term memories. Cites sources as `[1]`, `[2]` and lists them under the answer. Streams token by token. | One model call |
| `noesis-agent` | The full pipeline: plan, specialist agents, tests for generated code, executor verdict. With `stream=True` the plan and each step arrive as `reasoning_content`, then the answer as `content`. | Several model calls |

Both accept `stream`, `temperature` and `max_tokens`. Responses carry one extra field, `noesis`, with the cited sources (`noesis-chat`) or the run id, verdict and written files (`noesis-agent`). Supported: `GET /v1/models` and `POST /v1/chat/completions`. Not supported: embeddings, tool calling, images.

### MCP server

`POST /mcp` speaks the [Model Context Protocol](https://modelcontextprotocol.io) (Streamable HTTP, protocol versions 2024-11-05 to 2025-06-18), so an MCP-capable assistant can use your Noesis as a private knowledge base and agent runner.

Claude Code:

```bash
claude mcp add --transport http noesis http://localhost:8000/mcp --header "Authorization: Bearer nsk_..."
```

Any client that takes a JSON server list:

```json
{
  "mcpServers": {
    "noesis": {
      "type": "http",
      "url": "http://localhost:8000/mcp",
      "headers": { "Authorization": "Bearer nsk_..." }
    }
  }
}
```

| Tool | Does |
|---|---|
| `search_documents` | Hybrid search over your uploaded documents; returns passages with their document titles |
| `list_documents` | Lists the documents in your knowledge base |
| `ask` | Answers a question with the local model, grounded in your documents, with citations |
| `recall_memory` | Retrieves long-term memories relevant to a query |
| `remember` | Stores a durable fact or preference |
| `run_agent` | Starts a full multi-agent run and waits for the result (or returns a run id) |
| `get_run` | Status and result of a run started with `run_agent` |

Tool calls run as kernel agents under your identity, so they pass the same capability checks and show up in the same traces as everything else.

Runnable versions of all of this are in [`examples/`](examples/). The interoperability tests in [`backend/tests/integration/test_client_sdks.py`](backend/tests/integration/test_client_sdks.py) drive a live server with the official `openai` and `mcp` Python SDKs on every CI run; other clients are expected to work but are not tested here.

## Audit log

<p align="center"><img src="docs/assets/audit.png" alt="The Audit log page: entry counts, chain verification with the head hash, and the list of agent actions attributed to an API key" width="820"></p>

Every kernel syscall, allowed or denied, is written to the `audit_log` table with the user, the agent, the target, the outcome and **how the user was acting**: a dashboard session or a particular API key. Key creation, key revocation and requests refused for a missing scope are recorded too. The log survives restarts; the dashboard's **Audit log** page shows it, filters it, and exports it as JSON Lines. You see your own entries, and can switch to the entries of all accounts.

Entries are chained: each stores the SHA-256 of its own fields plus the hash of the entry before it. **Verify chain** recomputes the chain and names the first entry that was edited, removed or inserted. The hash is plain SHA-256 over documented fields, so an export can be checked without Noesis.

What this does not do: someone with write access to the database could rewrite the whole chain from some point on, or cut off its end. To close that gap, copy the head hash that verification shows to somewhere outside the machine from time to time; a later export that still contains it proves nothing before it changed.

## Approval gates

<p align="center"><img src="docs/assets/approval.png" alt="A banner in the dashboard: the coding agent wants to write a file; the exact arguments are shown with Deny and Approve buttons" width="820"></p>

A capability says an agent *may* do something. A gate adds that a person must also agree *this time*. List the actions that need approval in `APPROVAL_REQUIRED`, as `syscall:target[:operation]` rules with `*` wildcards:

```bash
APPROVAL_REQUIRED=tool_invoke:web_fetch,tool_invoke:files:delete
```

When an agent makes a matching call, the kernel pauses it and every dashboard page shows a banner with what exactly the agent wants to do and who started the run. The user the agent works for approves or denies. No answer within `APPROVAL_TIMEOUT_S` (default 300 seconds) is a denial. Deciding needs a dashboard session, so an API key cannot approve its own request. Requests and decisions are in the audit log. Gates are off by default.

## An offline software engineer

Give Noesis a project and a task in plain words. The agents read the relevant code, change it, run the tests in the sandbox, review the change, and hand you a patch. With a local model, none of it needs the internet.

**From your terminal.** Install the command once, from a checkout of this repository (a virtual environment is recommended):

```bash
pip install ./backend
```

Then, inside any git repository, while Noesis is running:

```bash
export NOESIS_API_KEY=nsk_...        # a full-access key from Settings → API keys
noesis code "add a mathx module with add and mean functions, and pytest tests"
```

```text
Sending 2 file(s) from demo to http://localhost:8000 (0 KB)
Agents at work:
  ▸ planner: Break the goal into steps
    ✓ 3 step(s): research → coding → reflection.
  ▸ coding: Write mathx.py with add() and mean() plus pytest tests
    ✓ coding: Implemented add() and mean() with pytest tests. Tests passed (3 passed) after 1 attempt(s).
  ▸ reflection: Review the combined results against the goal; flag gaps or errors.
    ✓ reflection: The work addresses the goal; tests cover the edge case.
  ▸ tool: Collect the changes as a patch
    ✓ 2 file(s) changed, 29 insertion(s), 0 deletion(s).
  ...
Run succeeded; verdict: signoff
2 file(s) changed:
  mathx.py (+13 −0)
  tests/test_mathx.py (+16 −0)
Applied to your working tree. Review with: git diff   (new files: git status)
```

(Shortened output of a real run against the scripted demo model; with your own model the wording and the code will differ.)

The command sends the project to your Noesis as a zip (tracked files and untracked files that are not ignored; ignored files such as `.env` stay where they are), prints each agent's stage as it happens, then inspects the patch on your machine and applies it to your working tree. A patch that does not apply cleanly, creates a symbolic link, or writes files your `.gitignore` hides is saved as `noesis-changes.patch` instead of being applied. Nothing is committed: review with `git diff`. `--no-apply` only saves `noesis-changes.patch`; `--server` (or `NOESIS_URL`) points at a Noesis on another machine, for example `http://<jetson-ip>:8000`.

**From the dashboard**, the **Repository** card in a chat takes a project three ways:

- **Upload a zip.** Works with no internet at all. The archive becomes a repository with one commit; a `.git` folder inside the zip is ignored.
- **A folder on the server**, by path, if the operator listed its parent in `REPO_LOCAL_ROOTS` (mount your projects into the container there).
- **A public repository address** (https, from the hosts in `REPO_CLONE_HOSTS`: GitHub, GitLab, Bitbucket and Codeberg by default), cloned without credentials.

What happens in a run:

- The coding agent is shown the files most relevant to the task. Small files are shown whole; a large file is shown as an outline of its functions and classes plus the lines around what the task mentions.
- It changes files with **targeted edits** (find this exact text, replace it with that), so a file of any size can be changed. An edit is applied only if its text occurs exactly once; one that does not match is sent back to the model with the reason. New files, and files shown whole, may be written in full.
- The test suite runs in the sandbox. Failures go back to the coding agent, up to two repair rounds.
- The reviewing agent reads the actual `git diff`, not just the other agents' summaries.
- The chat shows which files changed, the run page shows the diff, and **Download patch** gives you a file that `git apply` accepts. Nothing is pushed anywhere.

Guard rails: archives are unpacked defensively (no absolute paths, no `..`, no links or special files, ordinary deflate compression only, at most `REPO_MAX_MB` actually written and 20,000 files), and a failed upload leaves the previous project in place. Agents cannot write into `.git`. Git only ever runs inside the sandbox and reads no configuration from the project or the service account, so a `.gitconfig` in a project is just a file. An existing file is replaced whole only if the model was shown all of it, so a large file cannot be overwritten by a fragment.

What to expect today: this is aimed at Python projects with pytest tests. Tests run with the packages installed in the Noesis environment, so a project that needs other dependencies will fail to import them. How good the changes are depends on your model; the tests and the review are the check. `CODING_MAX_FILE_CHARS` (6,000 characters by default, sized for small local models) decides which files are shown whole; raise it together with your model's context window.

## Sandbox for generated code

Tests and generated code run through a sandbox that uses the best isolation the host allows. **Settings → Services** shows which level is active and why.

| Level | Where | What it gives |
|---|---|---|
| `namespaces` | Linux with unprivileged user namespaces | No network, only its own processes visible, filesystem read-only outside the workspace, resource limits |
| `limits` | Other POSIX hosts, and Linux where user namespaces are blocked | CPU-time, file-size and open-file limits, timeout kills everything it started, scrubbed environment. The code can still reach the network and the service user's files |
| `none` | Windows | Scrubbed environment and timeout only |

Inside Docker the default is `limits`, because Docker's default seccomp profile blocks the system calls that namespaces need. To get `namespaces` there, allow them for the backend container (for example `security_opt: ["seccomp=unconfined"]` in the compose file); that loosens the container's own confinement, so it is your call. `SANDBOX_MODE=namespaces` makes Noesis refuse to run generated code unless namespace isolation is available.

## Accounts and backup

There is one kind of account. With `ALLOW_REGISTRATION=false` (the default) only the first account can register, which suits a box with one owner; set it to `true` to let more people create accounts. Each account sees only its own conversations, documents, memory, runs and approval requests. Functions that concern the whole installation are open to every signed-in account: re-checking the model, the usage figures, the audit log of all accounts, and the backup. So only open registration to people you would trust with the whole box.

**Settings → Services → Download backup** gives a consistent copy of the SQLite database (every account's conversations, runs, memory, and the audit log), taken with SQLite's online backup while the server keeps running. It needs a signed-in session; an API key cannot download it, and each download is written to the audit log. To restore, stop Noesis and put the file where `DATABASE_URL` points. Workspaces under `WORKSPACE_ROOT` are files on disk and are not in this backup.

## How a run works

You give Noesis a goal ("write a module that parses ISO-8601 durations, with tests", "what does my handbook say about power budgets?"). Twelve kinds of agent carry it out, in five phases. Each is spawned by the **kernel** with only the capabilities its job needs; every model call, tool call, search and memory access is a kernel **syscall**, checked against that capability table and recorded. A call outside the table is denied and logged.

| Phase | Agent | What it does in a run | Calls the model |
|---|---|---|---|
| Context | **Memory** | Recalls long-term memories that bear on the goal | no |
| | **RAG** | Checks whether your uploaded documents are relevant and tells the planner which ones | no |
| Plan | **Planner** | Splits the goal into 2–6 steps and assigns each to a specialist | yes |
| | **Orchestrator** | Sorts the steps by their dependencies into waves and dispatches them | no |
| Work | **Research** | Works out the approach | yes |
| | **Coding** | Writes new files and makes targeted edits to existing ones in the workspace, runs `pytest` in the sandbox, repairs failures (up to twice) | yes |
| | **RAG**, **Memory**, **Tool** | Answer from documents with citations, recall or store facts, use workspace tools, when the plan calls for them | when assigned |
| Review | **Reflection** | Reviews the combined results for gaps; in a repository it reads the actual `git diff` | yes |
| | **Tool** | Takes stock of the workspace: which files exist, which this run wrote; in a repository, collects the changes as a patch | no |
| | **Executor** | Writes the final answer from the step results | yes |
| | **Judge** | Checks the answer against what was actually done; an answer that hides a failed step or is empty loses to a factual digest of the results | no |
| | **Critic** | Scores the answer | yes |
| Close | **Executor** | Signs off, asks for review or rejects, against explicit criteria: no failed steps, no steps that could not run, critic quality, reflection confidence | no |
| | **Memory** | Stores the run as an episodic memory | no |
| | **Supervisor** | Reports on the whole run: what succeeded, what failed, what fell back, what was slowest | no |

The agents that do not call the model do retrieval, bookkeeping and rule-based checks, so involving all twelve costs no extra model time: a run makes the same model calls as the plan needs (planner, each step, the answer, the critic). On a Jetson that is what decides how long a run takes.

Failing tests are reported as a failed step, not hidden, and the Judge enforces that on the final answer too.

Without a model (`LLM_MODE=off`, or the model is not reachable) the same pipeline runs on deterministic heuristics. Coding steps then say they need a model instead of pretending to write code. This mode also keeps tests and the reproducibility manifest deterministic.

<p align="center"><img src="docs/assets/orchestration-live.png" alt="A run in progress in the chat: the coding agent is working, earlier agents are ticked, later ones are waiting" width="560"></p>

## The dashboard

| | |
|---|---|
| <img src="docs/assets/documents.png" alt="Documents page with hybrid search results"> | <img src="docs/assets/observability.png" alt="Observability page with syscall chart and trace log"> |
| **Documents**: drag-and-drop upload, hybrid search with citations | **Observability**: syscall chart, trace log with denials highlighted, model-router profiles, usage |

Also: **Chat** (the agents at work live, the answer, verdict, workspace files), **Runs** (the orchestration view of a run and every step with its report: pytest output, retrieved passages, reflection issues, tool calls), **Memory** (typed long-term memories, recall ranked by relevance, importance and recency), **Agents** (the 12-agent roster with each agent's capability set, plus an invoke playground), **Audit log** (the permanent record, with chain verification and export) and **Settings** (model status, API keys, service health).

The screenshots on this page were taken with the scripted demo model that ships in `backend/scripts/fake_ollama.py` (shown as `fake-coder`), so they can be reproduced without a GPU. The pipeline, the tests it runs and the traces are real; the wording of the answers comes from the script.

## Local development

Backend (Python 3.12+, [uv](https://docs.astral.sh/uv/)):

```bash
cd backend
uv sync --extra dev
uv run uvicorn noesis.api.main:app --reload --port 8000
```

Frontend (Node 20+):

```bash
cd frontend
npm ci
npm run dev
```

The dashboard proxies `/api/backend/*` to `BACKEND_BASE_URL` (default `http://localhost:8000`).

To exercise the whole pipeline without a GPU, run the scripted Ollama-compatible server (canned plans and code, real HTTP and real pytest):

```bash
cd backend
uv run python scripts/fake_ollama.py --port 11434
```

Then start the API with `DEFAULT_MODEL=fake-coder EMBEDDING_MODEL=fake-embed`.

Tests and lint:

```bash
cd backend && uv run pytest && uv run ruff check . && uv run ruff format --check . && uv run mypy noesis
```

```bash
cd frontend && npm run lint && npm run typecheck && npm test && npm run build
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for how to propose a change.

## Architecture

```
 Dashboard (Next.js)      OpenAI SDKs / tools        MCP clients
        │                        │                        │
        └── /api/backend ──┬─────┴── /v1 ─────────────────┴── /mcp
                           ▼
                 FastAPI (sessions + API keys, SSE)
                           │
          RunManager (background runs, event stream)      Assistant (grounded chat, tools)
                           │                                        │
          PlannerSvc ──► AgentSvc runtime (topological steps)       │
                           │                                        │
        ┌──────────── Kernel (capability table, syscalls, trace spans) ────────────┐
        │ MODEL_CHAT · TOOL_INVOKE · RAG_SEARCH · MEMORY_SEARCH/WRITE · MODEL_ROUTE │
        └──────┬──────────────┬─────────────────┬─────────────────┬─────────────────┘
          Chat model     Workspace tools   Knowledge base     Long-term memory
      (Ollama/hosted)   files · pytest ·   (SQL chunks,       (SQL, hybrid
                        web_fetch · sandbox BM25 + vectors)    recall)
```

- **Agents** (`backend/noesis/agents/`): planner, research, coding, RAG, memory, tool, reflection, judge, critic, executor, supervisor, orchestrator. Each declares `required_capabilities`; model-backed paths fall back to heuristics on outage. All twelve take part in every run (`backend/noesis/services/orchestration.py` records who did what).
- **Kernel** (`backend/noesis/kernel/`): capability table per spawned agent, syscall dispatch, span ring buffer, scheduler, allocator, model router.
- **Runtime** (`backend/noesis/services/`): `kernel_services.py` (plan execution, synthesis, verdict), `runs.py` (background runs + SSE), `knowledge.py` (documents, chunks, hybrid retrieval, memory), `assistant.py` (grounded chat and tool sessions for the OpenAI-compatible API and MCP), `llm_setup.py` (model probe).
- **Integrations** (`backend/noesis/api/routes/`): `openai_compat.py`, `mcp_server.py`, `v1_keys.py`.
- **Storage**: SQLite by default (Postgres via `DATABASE_URL`), migrations in `backend/alembic/`. No vector database is required; Qdrant and Redis are optional.
- **Auth**: users in the database, one kind of account; JWT access + refresh tokens for the dashboard, hashed personal API keys with scopes and optional expiry for programs; every resource route is scoped to its owner.
- **Safety** (`backend/noesis/services/approvals.py`, `backend/noesis/tools/sandbox.py`): approval gates in the kernel's syscall path, and the namespace sandbox that tests, generated code and git run in.
- **Durability** (`backend/noesis/services/run_store.py`): runs are saved at each checkpoint and restored, or resumed, at startup.
- **Audit** (`backend/noesis/services/audit.py`): the kernel hands every syscall span to one background writer, which appends it to the hash-chained `audit_log` table.

More detail: [ARCHITECTURE.md](ARCHITECTURE.md).

## Configuration

All settings are environment variables (or `backend/.env`).

| Variable | Default | Meaning |
|---|---|---|
| `SECRET_KEY` | — (required in production) | Signs login tokens |
| `AUTH_MODE` | `required` | `disabled` = single-user mode for a trusted machine only |
| `ADMIN_EMAIL`, `ADMIN_PASSWORD` | empty | Create the first account at startup (unattended installs) |
| `ALLOW_REGISTRATION` | `false` | Let more people register after the first account |
| `LLM_MODE` | `auto` | `auto`: use the model when reachable · `on` · `off`: heuristics only |
| `DEFAULT_PROVIDER` / `DEFAULT_MODEL` | `ollama` / `qwen2.5-coder:7b` | Chat model |
| `EMBEDDING_PROVIDER` / `EMBEDDING_MODEL` | `ollama` / `nomic-embed-text` | Embeddings (without them retrieval is BM25-only) |
| `OLLAMA_BASE_URL` | `http://localhost:11434` | Ollama server |
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GOOGLE_API_KEY`, `OPENROUTER_API_KEY` | empty | Hosted providers |
| `DATABASE_URL` | `sqlite+aiosqlite:///./data/noesis.db` | SQLAlchemy async URL |
| `WORKSPACE_ROOT` | `./var/workspace` | Per-run / per-conversation code workspaces |
| `MAX_CONCURRENT_RUNS` | `1` | Runs executed at once (one GPU → keep 1) |
| `TIMEOUT` | `300` | Seconds per model call |
| `CORS_ORIGINS` | `http://localhost:3000` | Browser origins allowed to call the API and the MCP endpoint |
| `APPROVAL_REQUIRED` | empty (off) | Agent actions a person must approve, e.g. `tool_invoke:web_fetch,tool_invoke:files:delete` |
| `APPROVAL_TIMEOUT_S` | `300` | Seconds to wait for a decision before treating it as a denial |
| `SANDBOX_MODE` | `auto` | `auto` · `namespaces` (refuse to run generated code without isolation) · `limits` · `off` |
| `REPO_CLONE_HOSTS` | `github.com,gitlab.com,bitbucket.org,codeberg.org` | Hosts a repository may be cloned from (`*` = any https host) |
| `REPO_MAX_MB` | `200` | Largest repository or uploaded archive that may be attached |
| `REPO_LOCAL_ROOTS` | empty | Folders on the server whose repositories may be attached by path, comma-separated |
| `CODING_CONTEXT_CHARS` / `CODING_MAX_FILE_CHARS` | `8000` / `6000` | Existing code shown to the coding agent per step, and the largest existing file shown (and replaceable) whole; larger files are changed with targeted edits |

## API

OpenAPI docs at `/docs` when `APP_ENV` is not `production`. Routes are under `/v1` unless noted; a bearer token (session token or API key) is required except for health, auth and `/metrics`. An API key needs the `api` scope for these routes (`runs` is enough for the Runs row); the OpenAI-compatible routes and MCP check the scope each operation needs.

| Area | Routes |
|---|---|
| Auth | `GET /auth/status`, `POST /auth/register`, `POST /auth/login`, `POST /auth/refresh`, `GET /auth/me` |
| API keys | `GET/POST /auth/api-keys` (`scopes`, `expires_in_days`), `DELETE /auth/api-keys/{id}` (dashboard session only: a key cannot manage keys) |
| Approvals | `GET /approvals` (`history`), `POST /approvals/{id}` (dashboard session only) |
| Repository | `GET/POST/DELETE /conversations/{id}/repository`, `POST /conversations/{id}/repository/upload` (zip), `GET /conversations/{id}/repository/diff` |
| Backup | `GET /backup` (dashboard session only: a key cannot download the database) |
| Audit log | `GET /audit` (`outcome`, `kind`, `actor`, `before_seq`, `all`), `GET /audit/verify`, `GET /audit/export` |
| OpenAI-compatible | `GET /models`, `POST /chat/completions` |
| MCP | `POST /mcp` (not under `/v1`) |
| Chat | `GET/POST /conversations`, `GET/PATCH/DELETE /conversations/{id}`, `POST /conversations/{id}/chat` |
| Runs | `POST /runs`, `GET /runs`, `GET /runs/{id}`, `GET /runs/{id}/events` (SSE), `POST /runs/{id}/cancel`, `GET /runs/{id}/files[/content]`, `POST /runs/plan`, `POST /runs/execute` |
| Agents | `GET /agents`, `POST /agents/invoke` |
| Knowledge | `GET/POST /documents`, `POST /documents/upload`, `POST /documents/search`, `GET/DELETE /documents/{id}` |
| Memory | `GET/POST /memory`, `DELETE /memory/{id}`, `POST /memory/query`, `POST /memory/compress` |
| System | `GET /llm/status`, `POST /llm/probe`, `GET /kernel/state|stats|traces`, `GET /health/readyz`, `GET /metrics` |

## Evaluation

The benchmark harnesses live in `backend/scripts/` (HumanEval and MBPP graded by the benchmarks' own tests, SE-50, determinism manifest). Only numbers produced by these harnesses are reported; how to run them, what has been measured so far and which older material does not count are documented in [docs/eval/README.md](docs/eval/README.md). The test and coverage evidence behind the project report is in [final_documentation/evidence/](final_documentation/evidence/).

## Known limits

- A run interrupted by a restart continues from its last finished step; the step that was in progress runs again, and approval requests that were waiting are asked again. A run that is interrupted three times is marked failed.
- Repository work targets Python projects with pytest and needs the project's dependencies to be present in the Noesis environment. `noesis code` sends files up to 5 MB each and does not delete or rename files through a patch it cannot apply cleanly; it saves the patch instead.
- The backup download covers the built-in SQLite database only, not workspaces on disk or an external database.
- Accounts are equals: there is no administrator, no way to disable an account from the dashboard, and any signed-in account can download the backup.
- Inside Docker the sandbox runs at the `limits` level unless you allow user namespaces for the container.
- One run at a time by default (`MAX_CONCURRENT_RUNS=1`), which is what a single GPU can serve.
- Small local models make mistakes. The tests the coding agent runs are the check; read the verdict, not just the answer.
- The OpenAI-compatible API covers chat completions only, and the MCP server exposes tools only (no resources or prompts).
- The audit log detects edits and deletions; it cannot detect a rewrite of the entire chain unless you keep a copy of the head hash elsewhere. It is never pruned, so it grows with use (roughly one row per agent action).
- `AUTH_MODE=disabled` is for a single trusted machine. Do not expose such an instance to a network.

## Repository layout

```
backend/              FastAPI app, kernel, agents, runtime, knowledge base, migrations, tests
frontend/             Next.js 14 dashboard (App Router, TanStack Query, Tailwind)
examples/             Runnable OpenAI-SDK, MCP and curl examples
deploy/jetson/        Jetson Orin compose file, setup and test scripts
docker-compose.yml    Full stack: Ollama + API + dashboard
docs/                 Evaluation procedures and results, thesis, paper, archive of earlier notes
final_documentation/  SRS, project report, presentation and evidence
scripts/              One-off maintenance scripts
```

## Contributing

Bug reports, questions and pull requests are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md) and the [security policy](.github/SECURITY.md). If Noesis is useful to you, a star helps other people find it.

## Authors and acknowledgements

Created by Dhruv Shah (500118979), with Manan Nasa (500123471), UPES School of Computer Science, Dehradun, AY 2026–2027. Built as a Major Project under the guidance of Dr. Archana Kumari (mentor), with thanks to the UPES SCS faculty. To cite the project, see [CITATION.cff](CITATION.cff).

## License

MIT © 2026 Dhruv Shah, Manan Nasa. See [LICENSE](LICENSE).
