# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html)
for API-stable releases (1.0.0+).  Pre-1.0.0 releases may break minor-version
compat; see individual migration notes in the release notes.

---

## [Unreleased]

### Added

- **Offline software engineer.**  `noesis code "<task>"`, run inside a git
  repository, sends the project to a running Noesis, shows the agents at
  work and applies their tested patch to the working tree.  Projects can be
  uploaded as a zip or attached from folders listed in `REPO_LOCAL_ROOTS`,
  so no internet is needed.  The coding agent changes files of any size with
  targeted edits that must match exactly one place, and the reviewing agent
  reads the real diff.
- **Database backup** (`GET /v1/backup`, Settings → Services): a consistent
  copy of the SQLite database taken while the server runs.  Dashboard
  session only.
- **Security headers** on every API and dashboard response (no MIME
  sniffing, no framing, no referrer leaks; auth and backup responses are not
  cached).
- **Runs survive a restart** (`runs` table, migration 0007): state is saved at
  each checkpoint; finished runs come back whole; in-flight runs continue
  from their last finished step without re-planning.
- **Approval gates** (`APPROVAL_REQUIRED`): the kernel pauses listed agent
  actions until the user approves or denies them in a
  dashboard banner; no answer is a denial; an API key cannot decide.
- **Sandbox for generated code** (`SANDBOX_MODE`): tests, generated scripts and
  git run in Linux namespaces (no network, own process tree, read-only
  filesystem outside the workspace) where the host allows, otherwise with
  resource limits; the health page reports the level.
- **Repository work**: attach a public git repository to a conversation, let
  the agents change it, and download the tested result as a patch.  Agents
  cannot write into `.git`, and an existing file is only rewritten if the
  model saw all of it.
- **All twelve agents take part in every run.**  Memory recalls and later
  stores the run, RAG points the planner at relevant documents, the
  Orchestrator turns the plan into dependency waves that set the execution
  order, the Tool agent inventories the workspace, the Judge checks the final
  answer against the evidence (an answer that hides a failed step loses to a
  digest of the results), and the Supervisor reports real tallies.  These
  supporting agents make no model calls, so a run costs the same model time.
- **Orchestration record and events**: `outcome.orchestration`, and
  `agent_started` / `agent_finished` on the run event stream.
- **Live orchestration view** in the dashboard (chat and run pages): the
  orchestrator and eleven agents as a graph that lights up as they work, the
  five phases, and a list of what each agent did.  Colours were checked
  against WCAG AA in both themes; state is never shown by colour alone.
- `fake_ollama.py --delay N` to watch a run unfold without a GPU.
- **Scoped API keys**: a key can be limited to `documents:read`, `memory:read`,
  `memory:write`, `chat` and/or `runs` (default `api`, full access) and given
  an expiry.  Scopes are enforced on the REST routers, per model on the
  OpenAI-compatible endpoint, per tool on the MCP server (which also lists
  only the tools in scope), and by the kernel: the per-request agent is
  spawned with only the capabilities the scopes map to.
- **Permanent, tamper-evident audit log** (`audit_log`, migration 0006): every
  kernel syscall with user, agent, target, outcome and actor (dashboard
  session or which API key), plus key lifecycle and scope-denial events.
  Entries form a SHA-256 hash chain; `GET /v1/audit/verify` reports the first
  edited, missing or inserted entry.  `GET /v1/audit` lists and filters,
  `GET /v1/audit/export` streams JSON Lines.  New **Audit log** dashboard page.
- Runs record how they were started (`RunRecord.actor`), and every agent of a
  run inherits that attribution (`kernel.set_acting`).
- **Personal API keys** (`/v1/auth/api-keys`, Settings → API keys & integrations):
  `nsk_…` keys for programs, stored as SHA-256 hashes, shown once, revocable,
  scoped to their owner.  A key cannot create or revoke keys.
- **OpenAI-compatible API**: `GET /v1/models` and `POST /v1/chat/completions`
  with two models.  `noesis-chat` answers in one model call grounded in the
  caller's documents and memories, with `[n]` citations and token streaming;
  `noesis-agent` runs the full pipeline and streams its progress as
  `reasoning_content`.
- **MCP server** (`POST /mcp`, Streamable HTTP, stateless): tools
  `search_documents`, `list_documents`, `ask`, `recall_memory`, `remember`,
  `run_agent` and `get_run`.  Every call runs as a kernel agent under the
  caller's identity.
- **Kernel**: `model_chat_stream`, a capability-checked streaming model call
  recorded as one trace span.
- **Interoperability tests** that drive a live server with the official
  `openai` and `mcp` Python SDKs (dev dependencies only).
- `examples/` with runnable OpenAI-SDK, MCP and curl programs; `CONTRIBUTING.md`.

### Changed

- **No administrator role.**  There is one kind of account.  Each account
  sees its own data; re-checking the model, usage figures, the whole audit
  log and the backup are open to every signed-in account.  `is_admin` is no
  longer in API responses (the database column stays, unused, so no
  migration is needed).  Listing or deciding other accounts' approval
  requests is gone.

- SQLite now runs with write-ahead logging, `synchronous=NORMAL`, a 5 s busy
  timeout and enforced foreign keys.  Measured with one-row commits in
  production mode on the development machine: 341–354 commits/s before,
  523–533 after.
- A search query is embedded once and the vector reused (last 256 queries),
  instead of once per agent that searches with it.
- Development logs no longer print two lines per SQL statement.

- The Supervisor and Orchestrator agents no longer return placeholder numbers:
  the Supervisor reports on steps that actually ran, and with only a goal
  reports every task as pending; the Orchestrator dispatches a real plan.
- README rewritten around what the project does for a user, with screenshots
  and an integrations guide.
- Milestone notes, checklists and submission documents moved out of the
  repository root into `docs/archive/`, `docs/synopsis/` and `docs/thesis/`;
  helper scripts moved to `scripts/`.
- Memory recall returns one result per distinct text, so repeated run summaries
  no longer crowd out other memories.

### Fixed

- **A project could make git run a command.**  Git was started with its home
  directory set to the workspace, so a `.gitconfig` in an uploaded or cloned
  project (or written by an agent) was read as global configuration and its
  filter ran during `git add`.  Git now gets no configuration from outside
  the repository's own `.git`.  Found in review and reproduced before fixing.
- Repair rounds of the coding agent rewrote every file from its first-round
  content and undid edits applied in between; each round now writes only
  what it names, and feedback and the final report are read from disk.
- The rule that an existing file may be replaced whole only if the model saw
  all of it could be sidestepped with `./file` spellings or in repositories
  of more than 500 files; paths are normalised and existence is checked on
  disk.
- Files with Windows line endings keep them, and their patches apply.
- Zip import: clashing or damaged entries no longer cause a server error and
  a half-unpacked workspace; bzip2/LZMA members, special files and `.GIT`
  under any spelling are refused or skipped; executable bits are kept; a
  failed upload leaves the previous project in place.
- Patches carry binary files in a form `git apply` accepts, leave out test
  leftovers (`__pycache__`, `.coverage`), and are never served truncated.
- `noesis code`: projects whose files all sit in one folder work; the patch
  is inspected locally (symbolic links and git-ignored paths are not
  applied automatically); control characters from the server are stripped
  from output; a stream that ends early no longer reads as "no changes".
- The backup's temporary copy is removed even when the download is cut off.

### Removed

- `.github/FUNDING.yml`, which pointed the Sponsor button at placeholder accounts.

### Added (earlier)

- **Milestone 0 foundation**: `noesis` Python package, strict mypy, ruff
  profile, Pydantic v2 shared types, 5-provider LLM Strategy layer,
  SQLAlchemy 2.0 Async (6 ORM models), typed Qdrant wrapper, Redis TTL
  cache helpers, FastAPI application factory with lifespan startup,
  /health/{livez,readyz} probes, structlog scrubbed structured logging.
- **CI/CD**: 3-job GitHub Actions matrix (lint/typecheck; pytest ubuntu/windows
  × py3.12/3.13; Docker smoke buildx).
- **Deployment**: Multi-stage backend Dockerfile + 3-service Docker Compose
  stack (backend / Qdrant 1.11 / Redis 7.4) with health-based `depends_on`
  and named persistent volumes.
- **Pagination**: `Page[T]` / `PageParams` cursor-based shared envelope.
- **API v1 prefix**: New `/v1` router mount; legacy `/health` redirects retained.
- **Alembic migrations**: Baseline `0001_milestone0_schema` revision covering
  all 6 ORM tables + indexes.
- **12-agent roster**: `AgentType` now includes JUDGE, CRITIC, EXECUTOR,
  SUPERVISOR (hierarchical Judge/Critic/Executor/Supervisor pattern).
- **Typed inter-agent signals**: `AgentMessageEnvelope` discriminated union
  over Think/Say/ToolCall/ToolResult/MemoryStore/Critic/Handoff.
- **Governance files**: MIT LICENSE, SECURITY.md (90-day disclosure policy),
  CODE_OF_CONDUCT.md (Contributor Covenant 2.1), bug/feature YAML issue
  templates, PR template, CODEOWNERS, FUNDING.yml, CITATION.cff,
  Dependabot config, pre-commit hooks.
- **World-class engineering audit**: 20-dimension `docs/archive/AUDIT.md` covering
  repository architecture, software architecture, code quality, API design,
  agent architecture, LLM engineering, memory, RAG, database, security,
  performance, frontend, DevOps, testing, documentation, OSS readiness,
  deployment, AI benchmarking, DX, and a 15-item future innovation
  roadmap with MoSCoW prioritization.

### Changed

- `AgentType` enumeration expanded from 8 to 12 entries.
- Root `/` endpoint now reports `"current_api_prefix": "/v1"` and points
  health checks at the v1 mount.
- CORS middleware now exposes `Idempotency-Key` header; `Idempotency-Key`
  middleware tracks the request header for M1+ idempotent writes.

### Security

- Structlog secret scrubbing is now recursive into nested dict/list values
  and additionally detects bearer-token / authorization patterns and
  `"secret"` suffixes anywhere in the key.

### Deprecated

- Bare `/health` (without `/v1` prefix) still works but is considered the
  legacy mount. Clients should migrate to `/v1/health/*`.

### Removed

- (None — first release.)

### Fixed

- CORS CSV env-variable parser runs via `Any` typed field to avoid
  pydantic-settings' pre-validator JSON parsing attempt on raw CSV strings.
- `tenacity` retry decorators dropped unsupported `min` / `multiplier` kwargs.
- `ChatMessage` invariants run as a `model_validator(mode="after")` so
  cross-field (role vs tool_call_id vs content) rules work consistently.
- `noesis.database` package uses `__getattr__` lazy loader for `QdrantStore` /
  `get_qdrant` so unit tests without `qdrant-client` installed still import.
- `OllamaProvider`/`ollama_provider.py` no longer uses `__import__` for
  `json` / `asyncio`.
- `_validate_sqlite_path` no longer performs side-effecting `os.makedirs`
  inside a Pydantic validator (side effect moved to `init_database`).
- All 5 providers share one `with_provider_retry` decorator.

### Known Issues

- No providers yet implement native circuit-breaker / fallback routing
  (added as ports + adapters; tracked by Milestone 0.2 SH-2).
- Prompt injection defence for RAG ingestion is not yet wired into the
  document pipeline (Milestone 3 hardening).
