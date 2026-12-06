"""Task model."""

import json
import logging
import os
from typing import Any

from sqlalchemy.orm import Session

from models.base import GUID, db, new_id
from utils.files import task_file_visibility
from utils.metadata import resolved_time_limit
from utils.text import task_folder_name

logger = logging.getLogger(__name__)

STAFF_ROLES = frozenset({"admin", "jury"})
EVALUATION_MODES = ("notebook", "file")
# Share of the labels scored publicly when a task is created or imported without one
DEFAULT_PUBLIC_EVAL_PERCENTAGE = 30


class Task(db.Model):  # type: ignore[misc, name-defined]
    __tablename__ = "tasks"

    id = db.Column(GUID, primary_key=True, default=new_id)
    challenge_id = db.Column(
        GUID, db.ForeignKey("challenges.id", ondelete="CASCADE"), nullable=False, index=True
    )
    stage_id = db.Column(
        GUID, db.ForeignKey("stages.id", ondelete="SET NULL"), nullable=True, index=True
    )
    title = db.Column(db.String(255), nullable=False)
    # Every task has a valid folder, unique in its stage; see _assign_folders
    folder_name = db.Column(db.String(40), nullable=False)
    folder_name_custom = db.Column(db.Boolean, nullable=False, default=False)
    description = db.Column(db.Text, nullable=True)
    # "notebook" runs the selected cells in the sandbox; "file" scores a submitted Parquet
    evaluation_mode = db.Column(
        db.String(16), nullable=False, default="notebook", server_default="notebook"
    )
    # Admin switch for a nanoColab outage: file tasks then accept a direct upload
    emergency_upload_enabled = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )

    files = db.Column(db.Text, default="[]")
    custom_eval_code = db.Column(db.Text, nullable=True)
    evaluator_metric_name = db.Column(db.String(128), nullable=True)
    evaluator_options_schema = db.Column(db.Text, nullable=True)

    time_limit_sec = db.Column(db.Integer, nullable=True)

    problem_codes = db.Column(db.JSON, nullable=True)
    # Message fields of some stored codes, by code (e.g. a baseline mismatch's id counts)
    problem_fields = db.Column(db.JSON, nullable=True)

    ban_magic_commands = db.Column(db.Boolean, default=False)
    banned_imports = db.Column(db.String(512), nullable=True)
    whitelisted_imports = db.Column(db.String(512), nullable=True)

    metrics_config = db.Column(db.JSON, nullable=True)
    # One Hugging Face ZIP per task, stored once per hash at UPLOAD_FOLDER/hf/<sha256>.zip
    hf_zip_sha256 = db.Column(db.String(64), nullable=True)
    hf_zip_size = db.Column(db.BigInteger, nullable=True)
    hf_unpacked_bytes = db.Column(db.BigInteger, nullable=True)
    hf_file_count = db.Column(db.Integer, nullable=True)
    hf_folders = db.Column(db.JSON, nullable=True)
    hf_skipped_count = db.Column(db.Integer, nullable=True)
    # An imported task whose export had HF data; cleared by an upload or a removal
    hf_zip_not_imported = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )

    evaluator_script_path = db.Column(db.String(512), nullable=True)
    baseline_notebook_path = db.Column(db.String(512), nullable=True)
    solution_notebook_path = db.Column(db.String(512), nullable=True)
    baseline_notebook_size = db.Column(db.Integer, nullable=True)
    solution_notebook_size = db.Column(db.Integer, nullable=True)

    public_eval_percentage = db.Column(
        db.Integer, nullable=False, default=DEFAULT_PUBLIC_EVAL_PERCENTAGE
    )
    max_submissions_per_period = db.Column(db.Integer, nullable=True)
    submission_period_hours = db.Column(db.Integer, nullable=True)

    submissions = db.relationship(
        "Submission", backref="task", lazy=True, cascade="all, delete-orphan"
    )

    @property
    def is_file_mode(self) -> bool:
        return bool(self.evaluation_mode == "file")

    def _window(self, view_role: str) -> dict[str, Any] | None:
        from services.contest_rules import task_window

        challenge = self.challenge
        return task_window(self, challenge).to_dict(view_role) if challenge is not None else None

    def to_dict(
        self,
        view_role: str = "competitor",
        locks: dict[str, bool] | None = None,
        problems: list[str] | None = None,
        environments: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Serialize the task; when listing many, pass ``locks`` from ``task_locks``, staff
        ``problems`` from ``problem_codes_by_task`` and ``environments`` from
        ``task_environments``."""
        from services.environment_service import task_environments, workspaces_on
        from services.submission_service import submit_paths
        from services.task_data import problem_codes_by_task, problem_fields

        if environments is None:
            environments = task_environments([self])
        env = environments[str(self.id)]
        if locks is None:
            from services.task_locks import task_locks

            locks = task_locks([self], view_role)[str(self.id)]
        show_internal = view_role in STAFF_ROLES
        codes = fields = None
        if show_internal:
            codes = (
                problems if problems is not None else problem_codes_by_task([self])[str(self.id)]
            )
            fields = problem_fields(self, codes)
        try:
            files_list = json.loads(self.files)
        except Exception as e:
            logger.warning("Failed to parse files for task %s: %s", self.id, e)
            files_list = []
        files_list = [
            {**entry, "visibility": task_file_visibility(entry)}
            for entry in files_list
            if isinstance(entry, dict)
            and (show_internal or task_file_visibility(entry) == "public")
        ]

        if self.baseline_notebook_path and os.path.exists(self.baseline_notebook_path):
            baseline_filename = os.path.basename(self.baseline_notebook_path)
            if not any(f.get("filename") == baseline_filename for f in files_list):
                files_list.append(
                    {
                        "filename": baseline_filename,
                        "saved_name": baseline_filename,
                        "size_bytes": (
                            self.baseline_notebook_size
                            or os.path.getsize(self.baseline_notebook_path)
                        ),
                        "type": "baseline",
                    }
                )

        # The reference solution is staff-only, like the hidden files above
        if (
            show_internal
            and self.solution_notebook_path
            and os.path.exists(self.solution_notebook_path)
        ):
            solution_filename = os.path.basename(self.solution_notebook_path)
            if not any(f.get("filename") == solution_filename for f in files_list):
                files_list.append(
                    {
                        "filename": solution_filename,
                        "saved_name": solution_filename,
                        "size_bytes": (
                            self.solution_notebook_size
                            or os.path.getsize(self.solution_notebook_path)
                        ),
                        "type": "solution",
                    }
                )

        window = self._window(view_role)
        metrics_cfg_val = None
        if self.metrics_config:
            try:
                metrics_cfg_val = (
                    json.loads(self.metrics_config)
                    if isinstance(self.metrics_config, str)
                    else self.metrics_config
                )
            except Exception as e:
                logger.warning("Failed to parse metrics_config for task %s: %s", self.id, e)
                metrics_cfg_val = {}

        return {
            "id": self.id,
            "challenge_id": self.challenge_id,
            "title": self.title,
            "folder_name": self.folder_name,
            "evaluation_mode": self.evaluation_mode,
            "emergency_upload_enabled": bool(self.emergency_upload_enabled),
            "mode_locked": locks["mode_locked"],
            "scoring_locked": locks["scoring_locked"],
            "files_locked": locks["files_locked"],
            "description": self.description,
            "files": files_list,
            "time_limit_sec": self.time_limit_sec,
            # The limit a notebook run gets; a file task runs nothing
            "effective_time_limit_sec": (
                resolved_time_limit(self, self.challenge)
                if self.challenge is not None and not self.is_file_mode
                else None
            ),
            "ban_magic_commands": self.ban_magic_commands,
            "banned_imports": self.banned_imports,
            "whitelisted_imports": self.whitelisted_imports,
            "metrics_config": metrics_cfg_val,
            "evaluator_script_path": self.evaluator_script_path if show_internal else None,
            "evaluator_metric_name": self.evaluator_metric_name,
            "evaluator_options_schema": self.evaluator_options_schema,
            "baseline_notebook_path": self.baseline_notebook_path if show_internal else None,
            "solution_notebook_path": self.solution_notebook_path if show_internal else None,
            "hf_folders": list(self.hf_folders or []),
            # HF data reaches a notebook run's sandbox, and a file task only through workspaces
            "hf_applies": not self.is_file_mode or workspaces_on(env),
            "hf_unpacked_bytes": self.hf_unpacked_bytes,
            "hf_file_count": self.hf_file_count,
            "hf_zip_sha256": self.hf_zip_sha256 if show_internal else None,
            "hf_zip_size": self.hf_zip_size if show_internal else None,
            "hf_skipped_count": self.hf_skipped_count if show_internal else None,
            "hf_zip_not_imported": bool(show_internal and self.hf_zip_not_imported),
            "public_eval_percentage": self.public_eval_percentage,
            "max_submissions_per_period": self.max_submissions_per_period,
            "submission_period_hours": self.submission_period_hours,
            "problem_codes": codes,
            "problem_fields": fields,
            "stage_id": self.stage_id,
            "submission_deadline": window["closes_at"] if window else None,
            "window": window,
            "submit_paths": submit_paths(self, env, view_role),
        }


@db.event.listens_for(Session, "before_flush")  # type: ignore[untyped-decorator]
def _assign_folders(session: Session, _context: Any, _instances: Any) -> None:
    """A new task without a chosen folder gets the first free one from its title, so the
    tasks created in one flush never share a folder either."""
    new = [obj for obj in session.new if isinstance(obj, Task)]
    unnamed = [task for task in new if not task.folder_name]
    if not unnamed:
        return
    from services.environment_service import unique_folder_name

    claimed: dict[tuple[str, str], set[str]] = {}
    for task in new:
        if task.folder_name:
            claimed.setdefault(_owner_key(task), set()).add(task.folder_name)
    with session.no_autoflush:
        for task in unnamed:
            reserved = claimed.setdefault(_owner_key(task), set())
            task.folder_name = unique_folder_name(
                task.challenge_id, task.stage_id, task_folder_name(task.title or ""), reserved
            )
            reserved.add(task.folder_name)


def _owner_key(task: Task) -> tuple[str, str]:
    return str(task.challenge_id), str(task.stage_id or "")
