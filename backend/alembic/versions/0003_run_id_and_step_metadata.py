"""task_executions.run_id/metadata_json + conversations.metadata_json

Revision ID: 0003_run_id_and_step_metadata
Revises: 0002_milestone5_mvp
Create Date: 2026-11-29 00:00:00.000000

The runtime records every executed plan step.  Until now the table had no
run identifier (listing a run's steps matched on ``conversation_id``) and
dropped each step's structured report; conversations had nowhere to store
status / tags / preview.  All columns are nullable so existing rows stay valid.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

if TYPE_CHECKING:
    from collections.abc import Sequence

revision: str = "0003_run_id_and_step_metadata"
down_revision: str | None = "0002_milestone5_mvp"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("task_executions") as batch:
        batch.add_column(sa.Column("run_id", sa.Uuid(), nullable=True))
        batch.add_column(sa.Column("metadata_json", postgresql.JSONB().with_variant(sa.Text(), "sqlite"), nullable=True))
        batch.create_index("ix_task_executions_run_id", ["run_id"], unique=False)
    with op.batch_alter_table("conversations") as batch:
        batch.add_column(sa.Column("metadata_json", postgresql.JSONB().with_variant(sa.Text(), "sqlite"), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("conversations") as batch:
        batch.drop_column("metadata_json")
    with op.batch_alter_table("task_executions") as batch:
        batch.drop_index("ix_task_executions_run_id")
        batch.drop_column("metadata_json")
        batch.drop_column("run_id")
