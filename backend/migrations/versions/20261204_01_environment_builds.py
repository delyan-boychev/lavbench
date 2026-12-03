"""custom environment builds per competition and stage

Revision ID: 20261204_01
Revises: 20261119_02
Create Date: 2026-12-04 00:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from models.base import GUID

revision: str = "20261204_01"
down_revision: str | Sequence[str] | None = "20261119_02"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the environment_builds table."""
    op.create_table(
        "environment_builds",
        sa.Column("id", GUID(), nullable=False),
        sa.Column("challenge_id", GUID(), nullable=False),
        sa.Column("stage_id", GUID(), nullable=True),
        sa.Column("scope", sa.String(length=40), nullable=False),
        sa.Column("base_image_id", sa.String(length=63), nullable=False),
        sa.Column("packages", sa.JSON(), nullable=False),
        sa.Column("apt_packages", sa.JSON(), nullable=False),
        sa.Column("image_id", sa.String(length=63), nullable=False),
        sa.Column("accelerator", sa.String(length=8), nullable=False),
        sa.Column("build_state", sa.String(length=16), nullable=False),
        sa.Column("digest", sa.String(length=500), nullable=True),
        sa.Column("resolved_packages", sa.JSON(), nullable=False),
        sa.Column("error_code", sa.String(length=40), nullable=True),
        sa.Column("error_message", sa.String(length=1000), nullable=True),
        sa.Column("updated_by", GUID(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["challenge_id"], ["challenges.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["stage_id"], ["stages.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("challenge_id", "scope", name="uq_environment_build_scope"),
    )
    with op.batch_alter_table("environment_builds") as batch_op:
        batch_op.create_index(
            batch_op.f("ix_environment_builds_challenge_id"), ["challenge_id"], unique=False
        )


def downgrade() -> None:
    """Drop the environment_builds table."""
    with op.batch_alter_table("environment_builds") as batch_op:
        batch_op.drop_index(batch_op.f("ix_environment_builds_challenge_id"))
    op.drop_table("environment_builds")
