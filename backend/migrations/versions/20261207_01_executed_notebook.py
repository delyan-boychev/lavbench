"""submission executed notebook

Revision ID: 20261207_01
Revises: 20261206_02
Create Date: 2026-12-07 00:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261207_01"
down_revision: str | Sequence[str] | None = "20261206_02"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Keep the executed notebook of a notebook run for staff."""
    with op.batch_alter_table("submissions") as batch_op:
        batch_op.add_column(sa.Column("executed_notebook_path", sa.String(512), nullable=True))


def downgrade() -> None:
    """Drop the executed notebook path."""
    with op.batch_alter_table("submissions") as batch_op:
        batch_op.drop_column("executed_notebook_path")
