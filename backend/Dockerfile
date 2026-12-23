# =====================================================================
# Noesis backend — multi-arch image (linux/amd64, linux/arm64 incl. Jetson)
# =====================================================================
# Dependencies come from uv.lock, so the image matches CI exactly.
#
#   docker build -t noesis-backend ./backend
#   docker run -p 8000:8000 -e SECRET_KEY=$(openssl rand -hex 32) \
#     -e OLLAMA_BASE_URL=http://host.docker.internal:11434 noesis-backend
#
# The GPU is used by the model server (Ollama), not by this image.
# =====================================================================

FROM ghcr.io/astral-sh/uv:0.5.11 AS uv

# --- builder: resolve the locked environment into /opt/venv -----------
FROM python:3.12-slim-bookworm AS builder
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /src
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-install-project --no-editable
COPY noesis ./noesis
# --reinstall-package: never reuse a cached wheel of the project itself.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-editable --reinstall-package noesis

# --- runtime -----------------------------------------------------------
FROM python:3.12-slim-bookworm AS runtime

LABEL org.opencontainers.image.title="Noesis backend" \
      org.opencontainers.image.description="Noesis agent kernel, API and knowledge base" \
      org.opencontainers.image.licenses="MIT"

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl git tini \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 noesis \
    && useradd --system --uid 10001 --gid noesis --home-dir /app --shell /usr/sbin/nologin noesis

ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    APP_ENV=production \
    DATABASE_URL=sqlite+aiosqlite:////app/data/noesis.db \
    WORKSPACE_ROOT=/app/workspace \
    EVAL_ROOT=/app/eval

WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
COPY alembic.ini ./alembic.ini
COPY alembic ./alembic
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
# Functional-correctness evaluator (docs/eval/README.md): run it inside the container
# so generated code never executes on the host.
COPY scripts/eval_codegen.py scripts/eval_compare.py ./scripts/
RUN chmod +x /usr/local/bin/docker-entrypoint.sh \
    && mkdir -p /app/data /app/workspace /app/eval \
    && chown -R noesis:noesis /app

USER noesis
VOLUME ["/app/data", "/app/workspace"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/health/livez || exit 1

ENTRYPOINT ["/usr/bin/tini", "--", "docker-entrypoint.sh"]
# One worker on purpose: run state and live progress streams live in-process.
CMD ["uvicorn", "noesis.api.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--proxy-headers", "--forwarded-allow-ips", "*"]
