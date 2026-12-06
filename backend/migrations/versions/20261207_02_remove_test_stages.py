"""no test stages and no idle shutdown

Revision ID: 20261207_02
Revises: 20261206_02
Create Date: 2026-12-07 00:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261207_02"
down_revision: str | Sequence[str] | None = "20261206_02"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Drop the test stage flag and the idle shutdown only test stages used."""
    with op.batch_alter_table("stages") as batch_op:
        batch_op.drop_column("is_test")
    with op.batch_alter_table("environments") as batch_op:
        batch_op.drop_column("idle_shutdown_seconds")


def downgrade() -> None:
    """Restore both columns; every stage comes back as a contest stage."""
    with op.batch_alter_table("environments") as batch_op:
        batch_op.add_column(sa.Column("idle_shutdown_seconds", sa.Integer(), nullable=True))
    with op.batch_alter_table("stages") as batch_op:
        batch_op.add_column(
            sa.Column("is_test", sa.Boolean(), nullable=False, server_default=sa.false())
        )
