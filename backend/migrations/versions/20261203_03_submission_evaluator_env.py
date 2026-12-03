"""submission evaluator environment hash

Revision ID: 20261203_03
Revises: 20261203_02
Create Date: 2026-12-03 00:00:02
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261203_03"
down_revision: str | Sequence[str] | None = "20261203_02"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Record which fixed environment a custom evaluator scored a run with."""
    with op.batch_alter_table("submissions") as batch_op:
        batch_op.add_column(sa.Column("evaluator_env_sha256", sa.String(64), nullable=True))


def downgrade() -> None:
    """Drop the evaluator environment hash."""
    with op.batch_alter_table("submissions") as batch_op:
        batch_op.drop_column("evaluator_env_sha256")
