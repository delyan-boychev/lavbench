"""a platform failure gives its run back (partial unique index); fetched rows record queued_at

Revision ID: 20261208_01
Revises: 20261207_03
Create Date: 2026-12-08 00:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261208_01"
down_revision: str | Sequence[str] | None = "20261207_03"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_HELD = sa.text("workspace_run_id IS NOT NULL AND detailed_status <> 'failed_infra'")


def upgrade() -> None:
    """One row per run, except platform failures; when a received row's files arrived."""
    with op.batch_alter_table("submissions") as batch_op:
        batch_op.drop_constraint("uq_submission_workspace_run", type_="unique")
        batch_op.add_column(sa.Column("queued_at", sa.DateTime(), nullable=True))
    op.create_index(
        "uq_submission_workspace_run",
        "submissions",
        ["user_id", "task_id", "workspace_run_id"],
        unique=True,
        postgresql_where=_HELD,
        sqlite_where=_HELD,
    )


def downgrade() -> None:
    """Back to one row per run, whatever its status."""
    op.drop_index("uq_submission_workspace_run", table_name="submissions")
    with op.batch_alter_table("submissions") as batch_op:
        batch_op.drop_column("queued_at")
        batch_op.create_unique_constraint(
            "uq_submission_workspace_run", ["user_id", "task_id", "workspace_run_id"]
        )
