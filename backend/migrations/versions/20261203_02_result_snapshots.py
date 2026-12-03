"""result snapshots

Revision ID: 20261203_02
Revises: 20261203_01
Create Date: 2026-12-03 00:00:01
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from models.base import GUID

revision: str = "20261203_02"
down_revision: str | Sequence[str] | None = "20261203_01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Store the official ranking at each finalise and each later points change."""
    op.create_table(
        "result_snapshots",
        sa.Column("id", GUID(), primary_key=True),
        sa.Column(
            "challenge_id",
            GUID(),
            sa.ForeignKey("challenges.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("stage_id", GUID(), sa.ForeignKey("stages.id", ondelete="CASCADE")),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("created_by", GUID(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("ranked_by", sa.String(16), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.UniqueConstraint("challenge_id", "stage_id", "created_at", name="uq_result_snapshot"),
    )
    op.create_index("ix_result_snapshots_challenge_id", "result_snapshots", ["challenge_id"])


def downgrade() -> None:
    """Drop the snapshots."""
    op.drop_index("ix_result_snapshots_challenge_id", table_name="result_snapshots")
    op.drop_table("result_snapshots")
