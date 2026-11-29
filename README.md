<div align="center">

# Noesis

**A multi-agent operating system for autonomous intelligence — plan, research, code and answer from your documents, with every agent action checked by a capability kernel.**

Runs on a laptop, a server, or an **NVIDIA Jetson Orin** with a local model (Ollama), or against a hosted model.

[![Backend CI](https://github.com/dhruvshah11/Noesis-An-Operating-System-for-Autonomous-Intelligence/actions/workflows/backend-ci.yml/badge.svg)](https://github.com/dhruvshah11/Noesis-An-Operating-System-for-Autonomous-Intelligence/actions/workflows/backend-ci.yml)
[![Frontend CI](https://github.com/dhruvshah11/Noesis-An-Operating-System-for-Autonomous-Intelligence/actions/workflows/frontend-ci.yml/badge.svg)](https://github.com/dhruvshah11/Noesis-An-Operating-System-for-Autonomous-Intelligence/actions/workflows/frontend-ci.yml)
[![Docker](https://github.com/dhruvshah11/Noesis-An-Operating-System-for-Autonomous-Intelligence/actions/workflows/docker.yml/badge.svg)](https://github.com/dhruvshah11/Noesis-An-Operating-System-for-Autonomous-Intelligence/actions/workflows/docker.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Dhruv Shah (500118979) · Manan Nasa (500123471) · Mentor: Dr. Archana Kumari
UPES School of Computer Science, Dehradun · AY 2026–2027

</div>

---

## What it does

You give Noesis a goal in a chat ("write a module that parses ISO-8601 durations, with tests", "what does my handbook say about power budgets?").

1. **Plan.** The planner agent asks the model to split the goal into 2–6 steps and assigns each to a specialist agent. Relevant long-term memories and the conversation so far are part of the prompt.
2. **Execute.** Each step runs as its own agent, spawned by the **kernel** with only the capabilities that agent needs. Every model call, tool call, document search and memory lookup is a kernel **syscall**, checked against that capability table and recorded as a trace span. A call outside the table is denied and logged.
3. **Verify.** The coding agent writes complete files into a sandboxed workspace, runs `pytest` on them in a subprocess, and repairs the code (up to twice) when tests fail. Failing tests are reported as a failed step, not hidden.
4. **Sign off.** The runtime writes a final answer from the step results, the critic scores it, and the executor issues a verdict (sign off / needs review / reject) against explicit acceptance criteria: no failed steps, no steps that could not run, critic quality, reflection confidence.
5. **Remember.** The run is stored as an episodic memory; documents you upload are chunked and indexed for the RAG agent, with citations back to the document and passage.

Without a model (`LLM_MODE=off`, or the model is not reachable) the same pipeline runs on deterministic heuristics. Coding steps then say they need a model instead of pretending to write code. This mode also keeps tests and the reproducibility manifest deterministic.

## Screens

| | |
|---|---|
| **Chat**: live plan and step progress, the answer, executor verdict with critic scores, workspace files | **Runs**: every step with its report — pytest output, retrieved passages, reflection issues, tool calls |
| **Documents**: drag-and-drop PDF/DOCX/Markdown/HTML/CSV, hybrid search with citations | **Memory**: typed long-term memories with recall ranked by relevance, importance and recency |
| **Agents**: the 12-agent roster with each agent's capability set, plus an invoke playground | **Observability**: syscall chart, trace log (denials highlighted), model-router profiles, usage |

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

Open <http://localhost:3000>. The first visit creates the administrator account (or set `ADMIN_EMAIL` / `ADMIN_PASSWORD` in `.env`). The `ollama-pull` service downloads `qwen2.5-coder:7b` and `nomic-embed-text` in the background; the API picks the model up automatically when the download finishes (Settings shows the status).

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

The script detects JetPack and memory, picks a model size (3B on Orin Nano 8 GB, 7B on Orin NX 16 GB, 14B on AGX Orin), installs and starts Ollama natively (or in a jetson-containers image with `--container-ollama`), pulls the models and starts Noesis. See [deploy/jetson/README.md](deploy/jetson/README.md).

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
cd backend && uv run pytest && uv run ruff check . && uv run ruff format --check .
```

```bash
cd frontend && npm run lint && npm run typecheck && npm test && npm run build
```

## Architecture

```
Browser ── Next.js dashboard ── /api/backend proxy ──► FastAPI (/v1, auth, SSE)
                                                         │
                                         RunManager (background runs, event stream)
                                                         │
                         PlannerSvc ──► AgentSvc runtime (topological steps, worker threads)
                                                         │
                       ┌────────────────── Kernel (capability table, syscalls, trace spans) ──────────┐
                       │ MODEL_CHAT · TOOL_INVOKE · RAG_SEARCH · MEMORY_SEARCH/WRITE · MODEL_ROUTE    │
                       └──────┬──────────────┬─────────────────┬─────────────────┬────────────────────┘
                         Chat model     Workspace tools   Knowledge base     Long-term memory
                     (Ollama/hosted)   files · pytest ·   (SQL chunks,       (SQL, hybrid
                                       web_fetch · sandbox BM25 + vectors)    recall)
```

- **Agents** (`backend/noesis/agents/`): planner, research, coding, RAG, memory, tool, reflection, judge, critic, executor, supervisor, orchestrator. Each declares `required_capabilities`; model-backed paths fall back to heuristics on outage.
- **Kernel** (`backend/noesis/kernel/`): capability table per spawned agent, syscall dispatch, span ring buffer, scheduler, allocator, model router.
- **Runtime** (`backend/noesis/services/`): `kernel_services.py` (plan execution, synthesis, verdict), `runs.py` (background runs + SSE), `knowledge.py` (documents, chunks, hybrid retrieval, memory), `llm_setup.py` (model probe).
- **Storage**: SQLite by default (Postgres via `DATABASE_URL`), migrations in `backend/alembic/`. No vector database is required; Qdrant is an optional extra.
- **Auth**: users in the database; the first account is admin; JWT access + refresh tokens; every resource route is scoped to its owner.

More detail: [ARCHITECTURE.md](ARCHITECTURE.md).

## Configuration

All settings are environment variables (or `backend/.env`).

| Variable | Default | Meaning |
|---|---|---|
| `SECRET_KEY` | — (required in production) | Signs login tokens |
| `AUTH_MODE` | `required` | `disabled` = single-user mode for a trusted machine only |
| `ADMIN_EMAIL`, `ADMIN_PASSWORD` | empty | Create the admin at startup (unattended installs) |
| `ALLOW_REGISTRATION` | `false` | Self-registration after the first account |
| `LLM_MODE` | `auto` | `auto`: use the model when reachable · `on` · `off`: heuristics only |
| `DEFAULT_PROVIDER` / `DEFAULT_MODEL` | `ollama` / `qwen2.5-coder:7b` | Chat model |
| `EMBEDDING_PROVIDER` / `EMBEDDING_MODEL` | `ollama` / `nomic-embed-text` | Embeddings (without them retrieval is BM25-only) |
| `OLLAMA_BASE_URL` | `http://localhost:11434` | Ollama server |
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GOOGLE_API_KEY`, `OPENROUTER_API_KEY` | empty | Hosted providers |
| `DATABASE_URL` | `sqlite+aiosqlite:///./data/noesis.db` | SQLAlchemy async URL |
| `WORKSPACE_ROOT` | `./var/workspace` | Per-run / per-conversation code workspaces |
| `MAX_CONCURRENT_RUNS` | `1` | Runs executed at once (one GPU → keep 1) |
| `TIMEOUT` | `300` | Seconds per model call |

## API

OpenAPI docs at `/docs` when `APP_ENV` is not `production`. Main routes (all under `/v1`, bearer token required except health, auth and `/metrics`):

| Area | Routes |
|---|---|
| Auth | `GET /auth/status`, `POST /auth/register`, `POST /auth/login`, `POST /auth/refresh`, `GET /auth/me` |
| Chat | `GET/POST /conversations`, `GET/PATCH/DELETE /conversations/{id}`, `POST /conversations/{id}/chat` |
| Runs | `POST /runs`, `GET /runs`, `GET /runs/{id}`, `GET /runs/{id}/events` (SSE), `POST /runs/{id}/cancel`, `GET /runs/{id}/files[/content]`, `POST /runs/plan`, `POST /runs/execute` |
| Agents | `GET /agents`, `POST /agents/invoke` |
| Knowledge | `GET/POST /documents`, `POST /documents/upload`, `POST /documents/search`, `GET/DELETE /documents/{id}` |
| Memory | `GET/POST /memory`, `DELETE /memory/{id}`, `POST /memory/query`, `POST /memory/compress` |
| System | `GET /llm/status`, `POST /llm/probe`, `GET /kernel/state|stats|traces`, `GET /health/readyz`, `GET /metrics` |

## Evaluation status

The benchmark harnesses live in `backend/scripts/` (SE-50, HumanEval, MBPP, determinism manifest). Numbers in earlier drafts of the thesis and paper were not produced by these harnesses; those sections are marked **unverified** until they are regenerated from real runs. See [docs/eval/README.md](docs/eval/README.md).

## Repository layout

```
backend/            FastAPI app, kernel, agents, runtime, knowledge base, migrations, tests
frontend/           Next.js 14 dashboard (App Router, TanStack Query, Tailwind)
deploy/jetson/      Jetson Orin compose file + setup script
docker-compose.yml  Full stack: Ollama + API + dashboard
docs/               Thesis, paper, evaluation artefacts
final_documentation/ SRS, report and presentation
```

## Acknowledgements

Dr. Archana Kumari (mentor, UPES School of Computer Science) for guidance throughout the project, and the UPES SCS faculty for the Major Project track.

## License

MIT © 2026 Dhruv Shah, Manan Nasa. See [LICENSE](LICENSE).
