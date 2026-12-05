"""submission evaluator hash

Revision ID: 20261205_01
Revises: 20261204_01
Create Date: 2026-12-05 00:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261205_01"
down_revision: str | Sequence[str] | None = "20261204_01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Record which custom evaluator scored a run."""
    with op.batch_alter_table("submissions") as batch_op:
        batch_op.add_column(sa.Column("evaluator_sha256", sa.String(64), nullable=True))


def downgrade() -> None:
    """Drop the evaluator hash."""
    with op.batch_alter_table("submissions") as batch_op:
        batch_op.drop_column("evaluator_sha256")
