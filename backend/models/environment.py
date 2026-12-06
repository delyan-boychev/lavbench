"""Competition setting, the environment derived for each stage, and workspaces."""

from typing import Any

from models.base import GUID, db, new_id
from utils.dates import utcnow

# A new competition's setting: workspaces off and a choice nanoColab has not checked yet
UNCHECKED_SETTING: dict[str, Any] = {
    "enabled": False,
    "auto_publish": False,
    "python_version": "",
    "requirements": "",
    "lock": None,
    "profile_id": None,
    "cpu_cores": None,
    "memory_gib": None,
    "gpu_type": None,
    "workspace_gib": 10,
    "archive_until": None,
}


class WorkspaceSetting(db.Model):  # type: ignore[misc, name-defined]
    """One per competition, created with it (``Challenge.__init__``); stages start from it."""

    __tablename__ = "workspace_settings"

    challenge_id = db.Column(
        GUID, db.ForeignKey("challenges.id", ondelete="CASCADE"), primary_key=True
    )
    enabled = db.Column(db.Boolean, nullable=False, default=False)
    auto_publish = db.Column(db.Boolean, nullable=False, default=False)
    # The default environment every stage starts from: a Python version and exact pins
    python_version = db.Column(db.String(16), nullable=False, default="")
    requirements = db.Column(db.Text, nullable=False, default="")
    # The hashed lock resolved from them, which nanoColab builds as given; None until
    # nanoColab has checked the choice, so its environments are not ready before that
    lock = db.Column(db.Text, nullable=True)
    # The default compute: nanoColab's CPU profile, plus a GPU type for GPU stages
    profile_id = db.Column(db.String(32), nullable=True)
    # The profile's resources when it was chosen, so stages are derived without asking
    # nanoColab; None until nanoColab has confirmed the profile
    cpu_cores = db.Column(db.Integer, nullable=True)
    memory_gib = db.Column(db.Integer, nullable=True)
    gpu_type = db.Column(db.String(100), nullable=True)
    workspace_gib = db.Column(db.Integer, nullable=False, default=10)
    archive_until = db.Column(db.DateTime, nullable=True)
    updated_at = db.Column(
        db.DateTime, nullable=False, default=lambda: utcnow(), onupdate=lambda: utcnow()
    )

    challenge = db.relationship(
        "Challenge",
        backref=db.backref("workspace_setting", uselist=False, cascade="all, delete-orphan"),
    )

    def __init__(self, **kwargs: Any) -> None:
        # Column defaults apply only at insert, and the setting is read before that
        super().__init__(**{**UNCHECKED_SETTING, **kwargs})


class Environment(db.Model):  # type: ignore[misc, name-defined]
    __tablename__ = "environments"
    __table_args__ = (
        db.CheckConstraint(
            "(stage_id IS NULL) != (challenge_id IS NULL)", name="ck_environment_one_owner"
        ),
    )

    id = db.Column(GUID, primary_key=True, default=new_id)
    stage_id = db.Column(
        GUID, db.ForeignKey("stages.id", ondelete="CASCADE"), nullable=True, unique=True
    )
    challenge_id = db.Column(
        GUID, db.ForeignKey("challenges.id", ondelete="CASCADE"), nullable=True, unique=True
    )
    enabled = db.Column(db.Boolean, nullable=False, default=False)
    auto_publish = db.Column(db.Boolean, nullable=False, default=False)
    published_at = db.Column(db.DateTime, nullable=True)
    # The workspaces' close sent at publish; only Extend moves it, never a later grace change
    closes_at = db.Column(db.DateTime, nullable=True)

    # Workspaces and every notebook run of the owner use this compute; the machine is None
    # until nanoColab has confirmed the profile
    compute_kind = db.Column(db.String(8), nullable=False, default="CPU")
    profile_id = db.Column(db.String(32), nullable=True)
    cpu_cores = db.Column(db.Integer, nullable=True)
    memory_gib = db.Column(db.Integer, nullable=True)
    workspace_gib = db.Column(db.Integer, nullable=False, default=10)
    gpu_type = db.Column(db.String(100), nullable=True)
    # nanoColab's id of the built environment, and its image pinned by digest once READY
    image_id = db.Column(db.String(63), nullable=False, default="")
    image_digest = db.Column(db.String(500), nullable=True)
    python_version = db.Column(db.String(16), nullable=False, default="")
    requirements = db.Column(db.Text, nullable=False, default="")
    lock = db.Column(db.Text, nullable=True)
    # A stage takes the competition's environment and compute until an admin gives it its own
    follows_default = db.Column(db.Boolean, nullable=False, default=True)
    # NONE, WAITING (to be requested), nanoColab's QUEUED, BUILDING, TESTING, READY or FAILED
    build_state = db.Column(db.String(16), nullable=False, default="NONE")
    build_error_code = db.Column(db.String(64), nullable=True)
    build_error = db.Column(db.String(1000), nullable=True)
    # The admin whose change asked for the build; the baselines it reruns run as them
    requested_by = db.Column(GUID, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    archive_until = db.Column(db.DateTime, nullable=True)
    max_attendance = db.Column(db.Integer, nullable=True)
    retention_days = db.Column(db.Integer, nullable=True)
    # Test stages only: NULL is the default, 0 never stops idle servers
    idle_shutdown_seconds = db.Column(db.Integer, nullable=True)

    asset_version = db.Column(db.String(100), nullable=True)
    package_state = db.Column(db.String(16), nullable=False, default="NONE")
    package_progress = db.Column(db.Integer, nullable=False, default=0)
    package_fingerprint = db.Column(db.String(64), nullable=True)
    package_error_code = db.Column(db.String(64), nullable=True)
    package_error = db.Column(db.String(500), nullable=True)
    # The fields an error text interpolates: limit, detail, folder
    package_error_fields = db.Column(db.JSON, nullable=True)

    event_id = db.Column(db.String(64), nullable=True)
    # The digest nanoColab's last event answer says workspaces run; it must match image_digest
    event_digest = db.Column(db.String(500), nullable=True)
    sync_error = db.Column(db.String(500), nullable=True)
    synced_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=lambda: utcnow())
    updated_at = db.Column(
        db.DateTime, nullable=False, default=lambda: utcnow(), onupdate=lambda: utcnow()
    )

    stage = db.relationship(
        "Stage", backref=db.backref("environment", uselist=False, cascade="all, delete-orphan")
    )
    challenge = db.relationship(
        "Challenge",
        backref=db.backref("environment", uselist=False, cascade="all, delete-orphan"),
    )
    workspaces = db.relationship(
        "Workspace", backref="environment", lazy=True, cascade="all, delete-orphan"
    )

    @property
    def is_published(self) -> bool:
        return self.published_at is not None


class Workspace(db.Model):  # type: ignore[misc, name-defined]
    __tablename__ = "workspaces"
    __table_args__ = (
        db.UniqueConstraint("environment_id", "user_id", name="uq_workspace_environment_user"),
    )

    id = db.Column(GUID, primary_key=True, default=new_id)
    environment_id = db.Column(
        GUID, db.ForeignKey("environments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id = db.Column(
        GUID, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    workspace_id = db.Column(db.String(64), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=lambda: utcnow())
    last_launched_at = db.Column(db.DateTime, nullable=True)
