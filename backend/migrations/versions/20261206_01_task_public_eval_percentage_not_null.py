"""task public eval percentage not null

Revision ID: 20261206_01
Revises: 20261205_01
Create Date: 2026-12-06 00:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261206_01"
down_revision: str | Sequence[str] | None = "20261205_01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Store every task's public split, so scoring never resolves it from a setting."""
    with op.batch_alter_table("tasks") as batch_op:
        batch_op.alter_column("public_eval_percentage", existing_type=sa.Integer(), nullable=False)


def downgrade() -> None:
    """Allow a task without a public split again."""
    with op.batch_alter_table("tasks") as batch_op:
        batch_op.alter_column("public_eval_percentage", existing_type=sa.Integer(), nullable=True)
