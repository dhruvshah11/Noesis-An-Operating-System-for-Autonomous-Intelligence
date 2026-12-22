# Contributing to Noesis

Thanks for taking the time. Bug reports, questions, documentation fixes and code are all welcome.

## Reporting a problem

Open an issue with the bug-report template. The most useful reports include:

- what you ran (Docker, Jetson script or local development) and on which hardware,
- the model in use (Settings shows it) and whether `LLM_MODE` is `auto`, `on` or `off`,
- the run id or the relevant lines from `docker compose logs backend`.

Security issues: please follow [.github/SECURITY.md](.github/SECURITY.md) instead of opening a public issue.

## Setting up

You need Python 3.12+, [uv](https://docs.astral.sh/uv/) and Node 20+. No GPU is required: the scripted model in `backend/scripts/fake_ollama.py` stands in for Ollama.

```bash
cd backend
uv sync --extra dev
uv run python scripts/fake_ollama.py --port 11434
```

In a second terminal:

```bash
cd backend
DEFAULT_MODEL=fake-coder EMBEDDING_MODEL=fake-embed uv run uvicorn noesis.api.main:app --reload --port 8000
```

In a third:

```bash
cd frontend
npm ci
npm run dev
```

Open <http://localhost:3000>; the first visit creates the administrator account.

## Before you open a pull request

Run what CI runs:

```bash
cd backend && uv run ruff check . && uv run ruff format --check . && uv run mypy noesis && uv run pytest
```

```bash
cd frontend && npm run lint && npm run typecheck && npm test && npm run build
```

A change is easiest to review when it:

- does one thing, with a description of what changed and how you tested it,
- comes with a test that fails without the change (API behaviour: `backend/tests/unit/`; anything that touches the OpenAI-compatible API or the MCP server: also `backend/tests/integration/test_client_sdks.py`, which uses the real client SDKs),
- keeps agent actions behind the kernel: new model calls, tool calls, searches and memory access go through `Kernel.syscall` with a declared capability, not around it,
- reports only what was measured. Benchmark numbers in documentation must come from the harnesses described in [docs/eval/README.md](docs/eval/README.md).

Database changes need an Alembic migration in `backend/alembic/versions/` and a matching baseline entry in `backend/noesis/database/migrate.py`.

## Where things are

| You want to change | Look in |
|---|---|
| An agent's behaviour or prompt | `backend/noesis/agents/` |
| What an agent is allowed to do | `backend/noesis/kernel/` and the agent's `required_capabilities` |
| How a run is executed or judged | `backend/noesis/services/kernel_services.py`, `runs.py` |
| Retrieval and memory | `backend/noesis/services/knowledge.py` |
| API key scopes or the audit log | `backend/noesis/services/api_keys.py`, `audit.py`, `backend/noesis/api/routes/v1_audit.py` |
| The OpenAI-compatible API or MCP tools | `backend/noesis/api/routes/openai_compat.py`, `mcp_server.py`, `backend/noesis/services/assistant.py` |
| A dashboard page | `frontend/app/<page>/page.tsx`, shared pieces in `frontend/src/components/` |
| Jetson deployment | `deploy/jetson/` |

By contributing you agree that your work is released under the project's [MIT licence](LICENSE).
