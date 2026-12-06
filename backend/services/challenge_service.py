"""Service-layer functions for challenge CRUD, archiving, and export."""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import shutil
import zipfile
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any
from zoneinfo import ZoneInfo

from config import Config
from models import Challenge, Stage, Task, User, db, decrypt_field
from models.task import DEFAULT_PUBLIC_EVAL_PERCENTAGE, EVALUATION_MODES
from schemas.environment import EnvironmentChoiceSchema
from schemas.exceptions import SchemaError
from services.environment_service import unique_folder_name
from services.file_validation import check_dangerous_extension
from utils.dates import is_valid_timezone, utcnow
from utils.files import copy_with_digest
from utils.text import is_valid_folder_name

logger = logging.getLogger(__name__)

# The environment an export carries; workspaces start off in the imported competition
IMPORTED_CHOICE = ("python_version", "requirements", "profile_id", "gpu_type")


def generate_scores_csv(challenge: Challenge) -> str:
    """The official results as CSV: the latest snapshot, ranked by points, joined with names."""
    from services.leaderboard_service import build_official_ranking, latest_result_snapshot

    snapshot = latest_result_snapshot(challenge)
    rows: list[dict[str, Any]] = (
        snapshot.payload if snapshot is not None else build_official_ranking(challenge)
    )
    tasks = sorted(challenge.tasks, key=lambda task: str(task.id))
    users = {
        str(user.id): user
        for user in User.query.filter(User.id.in_([row["user_id"] for row in rows])).all()
    }

    output = io.StringIO()
    writer = csv.writer(output)
    header = ["Rank", "Alias ID", "Name", "Surname", "Username", "Email", "School", "City", "Grade"]
    for task in tasks:
        header.extend([f"Points: {task.title}", f"Score: {task.title}"])
    header.extend(["Total Points", "Total Score"])
    writer.writerow(header)

    def number(value: Any) -> str:
        return "" if value is None else f"{float(value):.4f}"

    for row in rows:
        user = users.get(row["user_id"])
        if user is None:
            continue
        line: list[Any] = [
            row["rank"] or "",
            user.alias_id,
            decrypt_field(user.name) or "",
            decrypt_field(user.surname) or "",
            user.username,
            user.email or "",
            decrypt_field(user.school) or "",
            decrypt_field(user.city) or "",
            decrypt_field(user.grade) or "",
        ]
        for task in tasks:
            values = row["tasks"].get(str(task.id), {})
            score = values.get("private_score")
            score = values.get("public_score") if score is None else score
            line.extend([number(values.get("points")), number(score)])
        line.extend([number(row["total_points"]), number(row["private_score"])])
        writer.writerow(line)
    return output.getvalue()


def imported_mode(t_data: dict[str, Any]) -> str:
    """An exported task's mode; exports from before file tasks hold notebook tasks."""
    mode = t_data.get("evaluation_mode")
    return mode if mode in EVALUATION_MODES else "notebook"


def imports_notebook_tasks(data: dict[str, Any]) -> bool:
    tasks = data.get("tasks")
    return isinstance(tasks, list) and any(
        isinstance(t, dict) and imported_mode(t) == "notebook" for t in tasks
    )


def import_challenge_from_dict(
    data: dict[str, Any], zip_ref: zipfile.ZipFile | None = None
) -> Challenge:
    """Create a challenge (with stages and tasks) from an exported dict.
    Returns the created Challenge object. Raises ValueError on invalid data."""
    from flask import current_app
    from werkzeug.utils import secure_filename

    title = data.get("title")
    if not title:
        raise ValueError("Challenge title is required.")

    timezone_name = data.get("timezone", "UTC")
    if not isinstance(timezone_name, str) or not is_valid_timezone(timezone_name):
        raise SchemaError("ERR_INVALID_TIMEZONE")

    def _parse_dt(val: Any, field: str) -> datetime | None:
        if not val:
            return None
        try:
            if isinstance(val, str):
                parsed = datetime.fromisoformat(val.replace("Z", "+00:00"))
                if parsed.tzinfo is not None:
                    return parsed.astimezone(UTC).replace(tzinfo=None)
                return (
                    parsed.replace(tzinfo=ZoneInfo(timezone_name))
                    .astimezone(UTC)
                    .replace(tzinfo=None)
                )
            if isinstance(val, datetime):
                if val.tzinfo is not None:
                    return val.astimezone(UTC).replace(tzinfo=None)
                return (
                    val.replace(tzinfo=ZoneInfo(timezone_name)).astimezone(UTC).replace(tzinfo=None)
                )
            raise ValueError
        except Exception:
            raise ValueError(f"Invalid {field} in import: {val!r}") from None

    start_time = _parse_dt(data.get("start_time"), "start_time") or utcnow()
    end_time = _parse_dt(data.get("end_time"), "end_time") or utcnow()
    if end_time <= start_time:
        raise ValueError("end_time must be after start_time in imported challenge data.")

    parsed_stages: list[tuple[dict[str, Any], datetime, datetime]] = []
    for s_data in data.get("stages", []):
        stage_start = _parse_dt(s_data.get("start_time"), "stage start_time")
        stage_end = _parse_dt(s_data.get("end_time"), "stage end_time")
        if stage_start is None or stage_end is None:
            raise ValueError("Imported stages require start_time and end_time.")
        if stage_end <= stage_start:
            raise ValueError("Stage end_time must be after start_time in imported data.")
        if stage_start < start_time or stage_end > end_time:
            raise ValueError("Imported stage dates must be within the challenge timeframe.")
        parsed_stages.append((s_data, stage_start, stage_end))

    workspace = data.get("workspace")
    if not isinstance(workspace, dict) or any(key not in workspace for key in IMPORTED_CHOICE):
        raise ValueError("The import has no workspace environment.")
    choice = EnvironmentChoiceSchema.model_validate(
        {key: workspace[key] for key in IMPORTED_CHOICE}
    )

    stage_ids = {s_data.get("id") for s_data, _, _ in parsed_stages} - {None}
    for t_data in data.get("tasks", []):
        if not t_data.get("title"):
            continue
        folder = t_data.get("folder_name")
        if not (isinstance(folder, str) and is_valid_folder_name(folder)):
            raise ValueError(f"Invalid folder_name in import: {folder!r}")
        # The rule of stages_of: once there are stages, every task belongs to one
        if parsed_stages and t_data.get("stage_id") not in stage_ids:
            raise ValueError("Every imported task needs one of the imported stages.")

    challenge = Challenge(
        title=title,
        description=data.get("description"),
        max_eval_requests=int(data.get("max_eval_requests", 10)),
        time_limit_sec=int(data.get("time_limit_sec", 300)),
        is_active=bool(data.get("is_active", True)),
        is_archived=False,
        scores_finalized=False,
        start_time=start_time,
        end_time=end_time,
        is_frozen=bool(data.get("is_frozen", False)),
        double_blind=bool(data.get("double_blind", True)),
        reveal_results=bool(data.get("reveal_results", True)),
        timezone=timezone_name,
    )
    # Unchecked until the import route asks nanoColab, like a new competition's default
    for key in IMPORTED_CHOICE:
        setattr(challenge.workspace_setting, key, getattr(choice, key))
    db.session.add(challenge)
    db.session.flush()

    old_to_new_stage = {}

    for s_data, stage_start, stage_end in parsed_stages:
        stage = Stage(
            challenge_id=challenge.id,
            stage_number=int(s_data.get("stage_number", 1)),
            title=s_data.get("title", "Stage"),
            start_time=stage_start,
            end_time=stage_end,
            is_finalized=False,
            reveal_results=bool(s_data.get("reveal_results", False)),
        )
        db.session.add(stage)
        db.session.flush()
        if s_data.get("id"):
            old_to_new_stage[s_data["id"]] = stage.id

    def restored_path(
        stored_path: str,
        old_task_id: str,
        extracted_paths: dict[str, str],
        role: str | None = None,
    ) -> str | None:
        """Resolve a stored path only within its expected archive area."""
        path_parts = str(stored_path).replace("\\", "/").split("/")
        old_dir = f"task_{old_task_id}"
        relative_parts = (
            path_parts[path_parts.index(old_dir) + 1 :]
            if old_dir in path_parts
            else path_parts[-1:]
        )
        if len(relative_parts) == 2:
            if role is None or not relative_parts[0].startswith(f"{role}-"):
                return None
        elif len(relative_parts) != 1:
            return None
        safe_parts = [secure_filename(part) for part in relative_parts]
        if not all(safe_parts):
            return None
        return extracted_paths.get("/".join(safe_parts))

    created_task_dirs: list[str] = []
    for t_data in data.get("tasks", []):
        if not t_data.get("title"):
            continue
        files_data = t_data.get("files", [])
        if isinstance(files_data, list):
            files_str = json.dumps(
                [
                    entry
                    for entry in files_data
                    if isinstance(entry, dict) and entry.get("type") not in ("baseline", "solution")
                ]
            )
        elif isinstance(files_data, str):
            try:
                parsed = json.loads(files_data)
                files_str = (
                    json.dumps(
                        [
                            entry
                            for entry in parsed
                            if isinstance(entry, dict)
                            and entry.get("type") not in ("baseline", "solution")
                        ]
                    )
                    if isinstance(parsed, list)
                    else json.dumps([])
                )
            except Exception:
                files_str = json.dumps([])
        else:
            files_str = json.dumps([])

        stage_id = old_to_new_stage.get(t_data.get("stage_id"))
        folder_name = t_data["folder_name"]
        task = Task(
            challenge_id=challenge.id,
            stage_id=stage_id,
            title=t_data["title"],
            evaluation_mode=imported_mode(t_data),
            folder_name=unique_folder_name(challenge.id, stage_id, folder_name),
            folder_name_custom=bool(t_data.get("folder_name_custom")),
            description=t_data.get("description"),
            files=files_str,
            time_limit_sec=t_data.get("time_limit_sec"),
            ban_magic_commands=bool(t_data.get("ban_magic_commands", False)),
            banned_imports=t_data.get("banned_imports"),
            whitelisted_imports=t_data.get("whitelisted_imports"),
            metrics_config=t_data.get("metrics_config"),
            # The export leaves the HF ZIP out; the form asks for it again
            hf_zip_not_imported=bool(t_data.get("hf_zip_sha256")),
            public_eval_percentage=int(
                t_data.get("public_eval_percentage", DEFAULT_PUBLIC_EVAL_PERCENTAGE)
            ),
            max_submissions_per_period=t_data.get("max_submissions_per_period"),
            submission_period_hours=t_data.get("submission_period_hours"),
        )

        db.session.add(task)
        db.session.flush()

        old_task_id = t_data.get("id")
        digests: dict[str, tuple[int, str]] = {}
        if zip_ref and old_task_id:
            prefix = f"tasks/{old_task_id}/"
            upload_folder = current_app.config.get("UPLOAD_FOLDER")
            if upload_folder:
                task_dir = os.path.join(upload_folder, f"task_{task.id}")
                os.makedirs(task_dir, exist_ok=True)
                created_task_dirs.append(task_dir)
                extracted_paths: dict[str, str] = {}

                for member in zip_ref.namelist():
                    if member.startswith(prefix):
                        relative_parts = PurePosixPath(member[len(prefix) :]).parts
                        if not relative_parts or member.endswith("/"):
                            continue
                        if len(relative_parts) not in (1, 2) or any(
                            part in ("", ".", "..") for part in relative_parts
                        ):
                            continue
                        safe_parts = tuple(secure_filename(part) for part in relative_parts)
                        if not all(safe_parts):
                            continue
                        relative_name = "/".join(safe_parts)
                        if relative_name in extracted_paths:
                            raise ValueError(f"Duplicate archive target: {relative_name}")
                        basename = safe_parts[-1]
                        target_path = os.path.join(task_dir, *safe_parts)
                        try:
                            info = zip_ref.getinfo(member)
                            if info.file_size > Config.CHALLENGE_ARCHIVE_MAX_MEMBER_BYTES:
                                raise ValueError(
                                    f"File {basename} in ZIP exceeds "
                                    "the configured per-file size limit."
                                )

                            if check_dangerous_extension(basename):
                                raise ValueError(f"Dangerous file extension: {basename}")

                            os.makedirs(os.path.dirname(target_path), exist_ok=True)
                            with (
                                zip_ref.open(member) as source,
                                open(target_path, "wb") as target,
                            ):
                                digests[relative_name] = copy_with_digest(
                                    source, target, Config.CHALLENGE_ARCHIVE_MAX_MEMBER_BYTES
                                )
                            extracted_paths[relative_name] = target_path
                        except Exception as e:
                            db.session.rollback()
                            for created_dir in created_task_dirs:
                                shutil.rmtree(created_dir, ignore_errors=True)
                            raise ValueError(f"Failed to extract {basename} from ZIP") from e

                if t_data.get("evaluator_script_path"):
                    eval_path = restored_path(
                        t_data["evaluator_script_path"], str(old_task_id), extracted_paths
                    )
                    if eval_path and os.path.isfile(eval_path):
                        task.evaluator_script_path = eval_path
                        try:
                            with open(eval_path, encoding="utf-8") as ef:
                                code = ef.read()
                            task.custom_eval_code = code
                            from services.evaluator_script import parse_evaluator_script

                            eval_result, eval_err = parse_evaluator_script(code)
                            if eval_result:
                                task.evaluator_metric_name = eval_result["metric_name"]
                            else:
                                logger.warning(
                                    "Evaluator script in import failed validation: %s", eval_err
                                )
                        except Exception:
                            logger.exception("Failed to read evaluator script during import")
                            pass

                if t_data.get("baseline_notebook_path"):
                    base_path = restored_path(
                        t_data["baseline_notebook_path"],
                        str(old_task_id),
                        extracted_paths,
                        role="baseline",
                    )
                    if base_path and os.path.isfile(base_path):
                        task.baseline_notebook_path = base_path
                        task.baseline_notebook_size = os.path.getsize(base_path)

                if t_data.get("solution_notebook_path"):
                    sol_path = restored_path(
                        t_data["solution_notebook_path"],
                        str(old_task_id),
                        extracted_paths,
                        role="solution",
                    )
                    if sol_path and os.path.isfile(sol_path):
                        task.solution_notebook_path = sol_path
                        task.solution_notebook_size = os.path.getsize(sol_path)

        # Size and sha256 come from the extracted bytes, never from the archive JSON
        file_entries = json.loads(task.files)
        for entry in file_entries:
            entry.pop("size_bytes", None)
            entry.pop("sha256", None)
            digest = digests.get(secure_filename(str(entry.get("saved_name", ""))))
            if digest:
                entry["size_bytes"], entry["sha256"] = digest
        task.files = json.dumps(file_entries)

    db.session.commit()
    return challenge
