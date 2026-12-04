"""submission queue fields and failure code

Revision ID: 20261203_01
Revises: 20261119_02
Create Date: 2026-12-03 00:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261203_01"
down_revision: str | Sequence[str] | None = "20261119_02"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Store the queue and priority a run was sent with, and why a failed run failed."""
    with op.batch_alter_table("submissions") as batch_op:
        batch_op.add_column(sa.Column("queue_name", sa.String(16), nullable=True))
        batch_op.add_column(sa.Column("queue_priority", sa.SmallInteger(), nullable=True))
        batch_op.add_column(sa.Column("failure_code", sa.String(32), nullable=True))
        batch_op.create_index(
            "ix_submissions_queue_order",
            ["status", "queue_name", "queue_priority", "created_at"],
        )


def downgrade() -> None:
    """Drop the queue fields and the failure code."""
    with op.batch_alter_table("submissions") as batch_op:
        batch_op.drop_index("ix_submissions_queue_order")
        batch_op.drop_column("failure_code")
        batch_op.drop_column("queue_priority")
        batch_op.drop_column("queue_name")
