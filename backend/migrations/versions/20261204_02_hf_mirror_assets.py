"""hugging face mirror assets per environment build

Revision ID: 20261204_02
Revises: 20261204_01
Create Date: 2026-12-04 12:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261204_02"
down_revision: str | Sequence[str] | None = "20261204_01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TASK_COLUMNS = (
    "hf_zip_not_imported",
    "hf_skipped_count",
    "hf_folders",
    "hf_file_count",
    "hf_unpacked_bytes",
    "hf_zip_size",
    "hf_zip_sha256",
)


def upgrade() -> None:
    """Pinned models and datasets move from one ZIP per task to the environment build."""
    with op.batch_alter_table("environment_builds") as batch_op:
        batch_op.add_column(sa.Column("hf_assets", sa.JSON(), nullable=False, server_default="[]"))
        batch_op.add_column(sa.Column("hf_set_id", sa.String(length=80), nullable=True))
        batch_op.add_column(sa.Column("hf_endpoint", sa.String(length=300), nullable=True))
    with op.batch_alter_table("submissions") as batch_op:
        batch_op.drop_column("hf_zip_sha256")
    with op.batch_alter_table("tasks") as batch_op:
        for column in TASK_COLUMNS:
            batch_op.drop_column(column)


def downgrade() -> None:
    """Restore the ZIP columns, empty; the stored ZIPs are not brought back."""
    with op.batch_alter_table("tasks") as batch_op:
        batch_op.add_column(sa.Column("hf_zip_sha256", sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column("hf_zip_size", sa.BigInteger(), nullable=True))
        batch_op.add_column(sa.Column("hf_unpacked_bytes", sa.BigInteger(), nullable=True))
        batch_op.add_column(sa.Column("hf_file_count", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("hf_folders", sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column("hf_skipped_count", sa.Integer(), nullable=True))
        batch_op.add_column(
            sa.Column(
                "hf_zip_not_imported", sa.Boolean(), nullable=False, server_default=sa.false()
            )
        )
    with op.batch_alter_table("submissions") as batch_op:
        batch_op.add_column(sa.Column("hf_zip_sha256", sa.String(length=64), nullable=True))
    with op.batch_alter_table("environment_builds") as batch_op:
        batch_op.drop_column("hf_endpoint")
        batch_op.drop_column("hf_set_id")
        batch_op.drop_column("hf_assets")
