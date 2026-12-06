"""competition environment and compute built by nanoColab, no task images or resources

Revision ID: 20261206_02
Revises: 20261206_01
Create Date: 2026-12-06 00:00:00
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

from models.base import GUID

revision: str = "20261206_02"
down_revision: str | Sequence[str] | None = "20261206_01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MACHINE: dict[str, sa.types.TypeEngine[Any]] = {
    "profile_id": sa.String(32),
    "cpu_cores": sa.Integer(),
    "memory_gib": sa.Integer(),
}


def upgrade() -> None:
    """Add the Python version, requirements, lock, compute, build and event digest; drop task
    images; every task has a folder; the machine is unknown until nanoColab confirms it."""
    with op.batch_alter_table("workspace_settings") as batch_op:
        batch_op.add_column(
            sa.Column("python_version", sa.String(16), nullable=False, server_default="")
        )
        batch_op.add_column(sa.Column("requirements", sa.Text(), nullable=False, server_default=""))
        batch_op.add_column(sa.Column("lock", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("gpu_type", sa.String(100), nullable=True))
        batch_op.drop_column("image_id")
        # Unknown until nanoColab confirms the profile
        for column in MACHINE:
            batch_op.alter_column(column, existing_type=MACHINE[column], nullable=True)
    with op.batch_alter_table("environments") as batch_op:
        batch_op.add_column(sa.Column("profile_id", sa.String(32), nullable=True))
        for column in ("cpu_cores", "memory_gib"):
            batch_op.alter_column(column, existing_type=MACHINE[column], nullable=True)
        batch_op.add_column(
            sa.Column("python_version", sa.String(16), nullable=False, server_default="")
        )
        batch_op.add_column(sa.Column("requirements", sa.Text(), nullable=False, server_default=""))
        batch_op.add_column(sa.Column("lock", sa.Text(), nullable=True))
        batch_op.add_column(
            sa.Column("follows_default", sa.Boolean(), nullable=False, server_default=sa.true())
        )
        batch_op.add_column(
            sa.Column("build_state", sa.String(16), nullable=False, server_default="NONE")
        )
        batch_op.add_column(sa.Column("build_error_code", sa.String(64), nullable=True))
        batch_op.add_column(sa.Column("build_error", sa.String(1000), nullable=True))
        batch_op.add_column(sa.Column("requested_by", GUID(), nullable=True))
        batch_op.create_foreign_key(
            "fk_environments_requested_by_users",
            "users",
            ["requested_by"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.add_column(sa.Column("event_digest", sa.String(500), nullable=True))
        batch_op.add_column(sa.Column("closes_at", sa.DateTime(), nullable=True))
    with op.batch_alter_table("tasks") as batch_op:
        batch_op.alter_column("folder_name", existing_type=sa.String(40), nullable=False)
        batch_op.drop_column("base_docker_image")
        batch_op.drop_column("apt_packages")
        batch_op.drop_column("pip_requirements")
        batch_op.drop_column("ram_limit_mb")
        batch_op.drop_column("gpu_required")
    with op.batch_alter_table("challenges") as batch_op:
        batch_op.drop_column("ram_limit_mb")
        batch_op.drop_column("gpu_required")
    with op.batch_alter_table("submissions") as batch_op:
        batch_op.add_column(sa.Column("environment_digest", sa.String(500), nullable=True))


def downgrade() -> None:
    """Restore the task image and resource settings and the catalog image choice."""
    with op.batch_alter_table("submissions") as batch_op:
        batch_op.drop_column("environment_digest")
    with op.batch_alter_table("challenges") as batch_op:
        batch_op.add_column(sa.Column("gpu_required", sa.Boolean(), nullable=True))
        batch_op.add_column(sa.Column("ram_limit_mb", sa.Integer(), nullable=True))
    with op.batch_alter_table("tasks") as batch_op:
        batch_op.add_column(sa.Column("gpu_required", sa.Boolean(), nullable=True))
        batch_op.add_column(sa.Column("ram_limit_mb", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("pip_requirements", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("apt_packages", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("base_docker_image", sa.String(255), nullable=True))
        batch_op.alter_column("folder_name", existing_type=sa.String(40), nullable=True)
    with op.batch_alter_table("environments") as batch_op:
        batch_op.drop_column("closes_at")
        batch_op.drop_column("event_digest")
        batch_op.drop_constraint("fk_environments_requested_by_users", type_="foreignkey")
        batch_op.drop_column("requested_by")
        batch_op.drop_column("build_error")
        batch_op.drop_column("build_error_code")
        batch_op.drop_column("build_state")
        batch_op.drop_column("follows_default")
        batch_op.drop_column("gpu_type")
        batch_op.drop_column("lock")
        batch_op.drop_column("requirements")
        batch_op.drop_column("python_version")
        batch_op.drop_column("profile_id")
        for column in ("cpu_cores", "memory_gib"):
            batch_op.alter_column(column, existing_type=MACHINE[column], nullable=False)
    with op.batch_alter_table("workspace_settings") as batch_op:
        for column in MACHINE:
            batch_op.alter_column(column, existing_type=MACHINE[column], nullable=False)
        batch_op.add_column(sa.Column("image_id", sa.String(63), nullable=False, server_default=""))
        batch_op.drop_column("gpu_type")
        batch_op.drop_column("lock")
        batch_op.drop_column("requirements")
        batch_op.drop_column("python_version")
