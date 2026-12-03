"""Custom environments: a nanoColab base plus extra libraries, per competition or per stage."""

from typing import Any

from models.base import GUID, db, uuid7
from utils.dates import to_tz_iso, utcnow

COMPETITION_SCOPE = "competition"


class EnvironmentBuild(db.Model):  # type: ignore[misc, name-defined]
    """The libraries notebooks and grading run with; a stage's row overrides the competition's."""

    __tablename__ = "environment_builds"
    __table_args__ = (
        db.UniqueConstraint("challenge_id", "scope", name="uq_environment_build_scope"),
    )

    id = db.Column(GUID, primary_key=True, default=uuid7)
    challenge_id = db.Column(
        GUID, db.ForeignKey("challenges.id", ondelete="CASCADE"), nullable=False, index=True
    )
    stage_id = db.Column(GUID, db.ForeignKey("stages.id", ondelete="CASCADE"), nullable=True)
    # "competition" or the stage id, so one unique constraint covers both levels
    scope = db.Column(db.String(40), nullable=False)
    base_image_id = db.Column(db.String(63), nullable=False)
    packages = db.Column(db.JSON, nullable=False, default=list)
    apt_packages = db.Column(db.JSON, nullable=False, default=list)
    image_id = db.Column(db.String(63), nullable=False)
    accelerator = db.Column(db.String(8), nullable=False, default="cpu")
    build_state = db.Column(db.String(16), nullable=False)
    digest = db.Column(db.String(500), nullable=True)
    resolved_packages = db.Column(db.JSON, nullable=False, default=list)
    error_code = db.Column(db.String(40), nullable=True)
    error_message = db.Column(db.String(1000), nullable=True)
    updated_by = db.Column(GUID, nullable=True)
    updated_at = db.Column(
        db.DateTime, nullable=False, default=lambda: utcnow(), onupdate=lambda: utcnow()
    )

    @property
    def ready(self) -> bool:
        return bool(self.build_state == "READY")

    def to_dict(self, timezone: str = "UTC") -> dict[str, Any]:
        return {
            "id": self.id,
            "scope": self.scope,
            "stage_id": self.stage_id,
            "base_image_id": self.base_image_id,
            "packages": self.packages or [],
            "apt_packages": self.apt_packages or [],
            "image_id": self.image_id,
            "accelerator": self.accelerator,
            "build_state": self.build_state,
            "digest": self.digest,
            "resolved_packages": self.resolved_packages or [],
            "error_code": self.error_code,
            "error_message": self.error_message,
            "updated_at": to_tz_iso(self.updated_at, timezone),
        }
