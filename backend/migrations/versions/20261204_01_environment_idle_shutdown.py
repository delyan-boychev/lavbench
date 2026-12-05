"""environment idle shutdown, no stored disk size

Revision ID: 20261204_01
Revises: 20261203_03
Create Date: 2026-12-04 00:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261204_01"
down_revision: str | Sequence[str] | None = "20261203_03"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the test-stage idle shutdown and drop disk_gib, which nanoColab now sizes itself."""
    with op.batch_alter_table("environments") as batch_op:
        batch_op.add_column(sa.Column("idle_shutdown_seconds", sa.Integer(), nullable=True))
        batch_op.drop_column("disk_gib")


def downgrade() -> None:
    """Restore disk_gib as the work space and drop the idle shutdown."""
    with op.batch_alter_table("environments") as batch_op:
        batch_op.add_column(
            sa.Column("disk_gib", sa.Integer(), nullable=False, server_default="10")
        )
        batch_op.drop_column("idle_shutdown_seconds")
