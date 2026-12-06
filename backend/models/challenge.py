"""Challenge model."""

from typing import Any

from models.base import GUID, db, new_id
from utils.dates import to_tz_iso, utcnow


class Challenge(db.Model):  # type: ignore[misc, name-defined]
    __tablename__ = "challenges"

    id = db.Column(GUID, primary_key=True, default=new_id)
    title = db.Column(db.String(255), nullable=False)
    description = db.Column(db.Text, nullable=True)

    max_eval_requests = db.Column(db.Integer, default=10)
    time_limit_sec = db.Column(db.Integer, default=300)
    is_active = db.Column(db.Boolean, default=True, index=True)
    is_archived = db.Column(db.Boolean, default=False, index=True)
    scores_finalized = db.Column(db.Boolean, default=False)
    start_time = db.Column(db.DateTime, nullable=False)
    end_time = db.Column(db.DateTime, nullable=False)
    is_frozen = db.Column(db.Boolean, default=False, nullable=False)
    double_blind = db.Column(db.Boolean, default=True, nullable=False)
    reveal_results = db.Column(db.Boolean, default=True, nullable=False)
    timezone = db.Column(db.String(50), nullable=False, default="UTC")

    # Creation order (UUIDv7 ids), as on the leaderboard, so every view numbers tasks alike
    tasks = db.relationship(
        "Task",
        backref="challenge",
        lazy=True,
        cascade="all, delete-orphan",
        order_by="Task.id",
    )
    submissions = db.relationship(
        "Submission", backref="challenge", lazy=True, cascade="all, delete-orphan"
    )
    stages = db.relationship(
        "Stage",
        backref="challenge",
        lazy=True,
        cascade="all, delete-orphan",
        order_by="Stage.stage_number",
    )

    @property
    def is_started(self) -> bool:
        if not self.start_time:
            return False
        return bool(utcnow() >= self.start_time)

    def __init__(self, **kwargs: Any) -> None:
        from models.environment import WorkspaceSetting

        # Every competition has its setting from the start, in the same transaction
        kwargs.setdefault("workspace_setting", WorkspaceSetting())
        super().__init__(**kwargs)

    def task_dicts(self, view_role: str) -> list[dict[str, Any]]:
        from models.task import STAFF_ROLES
        from services.environment_service import task_environments
        from services.task_data import problem_codes_by_task
        from services.task_locks import task_locks

        tasks = list(self.tasks)
        locks = task_locks(tasks, view_role)
        environments = task_environments(tasks)
        problems = problem_codes_by_task(tasks, environments) if view_role in STAFF_ROLES else {}
        return [
            t.to_dict(
                view_role=view_role,
                locks=locks[str(t.id)],
                problems=problems.get(str(t.id)),
                environments=environments,
            )
            for t in tasks
        ]

    def to_dict(self, view_role: str = "competitor") -> dict[str, Any]:
        from config import Config
        from models.task import DEFAULT_PUBLIC_EVAL_PERCENTAGE
        from services.contest_rules import attach_windows
        from services.notebook_mode import notebook_mode_available

        grace_period = Config.DEADLINE_GRACE_PERIOD_SECONDS

        payload = {
            "id": self.id,
            "title": self.title,
            "description": self.description,
            "max_eval_requests": self.max_eval_requests,
            "time_limit_sec": self.time_limit_sec,
            "is_active": self.is_active,
            "is_archived": self.is_archived,
            "scores_finalized": self.scores_finalized,
            "reveal_results": self.reveal_results,
            "start_time": to_tz_iso(self.start_time, self.timezone or "UTC")
            if self.start_time
            else None,
            "end_time": to_tz_iso(self.end_time, self.timezone or "UTC") if self.end_time else None,
            "is_frozen": self.is_frozen,
            "double_blind": self.double_blind,
            "timezone": self.timezone,
            "tasks": self.task_dicts(view_role),
            "stages": [s.to_dict(timezone=self.timezone or "UTC") for s in self.stages],  # type: ignore[attr-defined]
            "num_tasks": len(self.tasks),
            "deadline_grace_period_seconds": grace_period,
            "workspace": self.workspace_dict() if view_role in ("admin", "jury") else None,
            # The new-task form starts from the server's default, never a client copy
            "default_public_eval_percentage": DEFAULT_PUBLIC_EVAL_PERCENTAGE
            if view_role in ("admin", "jury")
            else None,
            # False without evaluation workers or nanoColab: notebook tasks cannot run
            "notebook_runs_available": notebook_mode_available(),
        }
        attach_windows(payload, self, view_role)
        if view_role in ("admin", "jury"):
            from services.environment_service import attach_time_locks

            attach_time_locks(payload, self)
        return payload

    def workspace_dict(self) -> dict[str, Any]:
        """The competition's environment, compute and workspaces."""
        from services.environment_service import differences_from_test_stage

        setting = self.workspace_setting
        archive_until = setting.archive_until
        return {
            "enabled": setting.enabled,
            "auto_publish": setting.auto_publish,
            "python_version": setting.python_version,
            "requirements": setting.requirements,
            "profile_id": setting.profile_id,
            "cpu_cores": setting.cpu_cores,
            "memory_gib": setting.memory_gib,
            "gpu_type": setting.gpu_type,
            "test_stage_differences": differences_from_test_stage(self),
            "workspace_gib": setting.workspace_gib,
            "archive_until": to_tz_iso(archive_until, self.timezone or "UTC")
            if archive_until
            else None,
        }
