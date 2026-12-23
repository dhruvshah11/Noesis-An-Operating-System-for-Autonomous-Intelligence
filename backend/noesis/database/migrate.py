"""Bring the configured database to the latest schema (container entrypoint).

Handles three starting points:

* empty database            → ``alembic upgrade head``
* Alembic-managed database  → ``alembic upgrade head``
* database created by ``create_all()`` in development (tables exist but no
  ``alembic_version``) → stamp the matching baseline, then upgrade

Usage::

    python -m noesis.database.migrate
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import create_engine, inspect

from noesis.config import get_settings

if TYPE_CHECKING:
    from alembic.config import Config


def _sync_url(url: str) -> str:
    return url.replace("+aiosqlite", "").replace("+asyncpg", "+psycopg").replace("+psycopg_async", "+psycopg")


def _alembic_config() -> Config:
    from alembic.config import Config

    here = Path(__file__).resolve()
    for root in (Path.cwd(), here.parents[2], Path("/app")):
        ini = root / "alembic.ini"
        if ini.is_file():
            cfg = Config(str(ini))
            cfg.set_main_option("script_location", str(root / "alembic"))
            return cfg
    raise SystemExit("alembic.ini not found (looked in cwd, the source tree and /app)")


def main() -> int:
    from alembic import command

    settings = get_settings()
    url = settings.database_url
    if url.startswith("sqlite"):
        path = url.split("///", 1)[-1]
        if path and path != ":memory:":
            Path(path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(_sync_url(url))
    try:
        insp = inspect(engine)
        tables = set(insp.get_table_names())
        te_cols = {c["name"] for c in insp.get_columns("task_executions")} if "task_executions" in tables else set()
    finally:
        engine.dispose()
    cfg = _alembic_config()
    if tables and "alembic_version" not in tables:
        baseline = "0002_milestone5_mvp"
        if "run_id" in te_cols:
            baseline = "0003_run_id_and_step_metadata"
        if "document_chunks" in tables:
            baseline = "0004_document_chunks"
        if "api_keys" in tables:
            baseline = "0005_api_keys"
        if "audit_log" in tables:
            baseline = "0006_key_scopes_audit_log"
        if "runs" in tables:
            baseline = "0007_runs"
        print(f"[migrate] existing schema without version table → stamping {baseline}", flush=True)
        command.stamp(cfg, baseline)
        # Columns added after the baseline may be missing on create_all DBs.
        os.environ.setdefault("NOESIS_MIGRATE_BACKFILL", "1")
    print("[migrate] alembic upgrade head", flush=True)
    command.upgrade(cfg, "head")
    if os.environ.get("NOESIS_MIGRATE_BACKFILL") == "1":
        import asyncio

        from noesis.database.sql import init_database

        asyncio.run(init_database(create_tables=True))
    print("[migrate] schema is current", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
