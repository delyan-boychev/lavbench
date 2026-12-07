"""the Run and submit run a workspace submission came from

Revision ID: 20261207_03
Revises: 20261207_02
Create Date: 2026-12-07 00:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261207_03"
down_revision: str | Sequence[str] | None = "20261207_02"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Store each workspace submission's run_id, unique per user and task."""
    with op.batch_alter_table("submissions") as batch_op:
        batch_op.add_column(sa.Column("workspace_run_id", sa.String(length=32), nullable=True))
        batch_op.create_unique_constraint(
            "uq_submission_workspace_run", ["user_id", "task_id", "workspace_run_id"]
        )


def downgrade() -> None:
    """Drop the run key."""
    with op.batch_alter_table("submissions") as batch_op:
        batch_op.drop_constraint("uq_submission_workspace_run", type_="unique")
        batch_op.drop_column("workspace_run_id")
