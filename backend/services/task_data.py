"""Task data on the web host: streamed data files."""

from __future__ import annotations

import contextlib
import logging
import os
import time
from typing import Any

from models import Task, db
from utils.files import BASELINE_SUBMISSION_FILE, LABELS_FILE, upload_root
from utils.json_utils import safe_json_loads
from utils.uploads import INCOMING_MAX_AGE_SECONDS

logger = logging.getLogger(__name__)


def owner_lock(task: Task, stage_id: Any = None) -> str:
    """One lock per environment owner (stage, or the competition without stages): file
    installs of its tasks run one at a time, so their package projections cannot race.

    ``stage_id`` names the owner a task moves to instead of its current one.
    """
    stage = stage_id if stage_id is not None else task.stage_id
    return f"owner:{task.challenge_id}:{stage or '-'}"


def _entries(task: Task) -> list[dict[str, Any]]:
    return [entry for entry in safe_json_loads(task.files, []) if isinstance(entry, dict)]


def _task_dir(task: Task) -> str:
    return os.path.join(upload_root(), f"task_{task.id}")


def export_files(task: Task) -> list[tuple[str, str]]:
    """``(path, path inside the task folder)`` of every file the task's row points at."""
    task_dir = _task_dir(task)
    found: dict[str, str] = {}
    for entry in _entries(task):
        saved = os.path.basename(str(entry.get("saved_name") or ""))
        if saved:
            found[os.path.join(task_dir, saved)] = saved
    for path in (
        task.evaluator_script_path,
        task.baseline_notebook_path,
        task.solution_notebook_path,
    ):
        relative = os.path.relpath(path, task_dir) if path else ".."
        if not relative.startswith(".."):
            found[str(path)] = relative.replace(os.sep, "/")
    return [
        (path, relative)
        for path, relative in found.items()
        if os.path.isfile(path) and not os.path.islink(path)
    ]


def sweep_task_dirs(now: float | None = None) -> int:
    """Delete top-level files a crash left between their rename and the commit listing them."""
    cutoff = (now or time.time()) - INCOMING_MAX_AGE_SECONDS
    removed = 0
    for task in Task.query.all():
        task_dir = _task_dir(task)
        if not os.path.isdir(task_dir):
            continue
        keep = {relative.split("/")[0] for _, relative in export_files(task)}
        for entry in os.scandir(task_dir):
            with contextlib.suppress(OSError):
                if (
                    entry.name not in keep
                    and entry.is_file(follow_symlinks=False)
                    and entry.stat().st_mtime < cutoff
                ):
                    os.remove(entry.path)
                    removed += 1
    return removed


def readiness_problems(task: Task) -> list[str]:
    """Codes that refuse submissions: the stored ones, and the scoring files a task lacks
    (labels.parquet, and a file task's baseline_submission.parquet), never stored."""
    codes = {c for c in task.problem_codes or [] if isinstance(c, str)}
    names = {entry.get("filename") for entry in _entries(task)}
    if LABELS_FILE not in names:
        codes.add("ERR_TASK_LABELS_MISSING")
    if task.is_file_mode and BASELINE_SUBMISSION_FILE not in names:
        codes.add("ERR_BASELINE_SUBMISSION_MISSING")
    return sorted(codes)


def problem_codes(task: Task) -> list[str]:
    """The problems staff see on the task; today exactly its readiness problems."""
    return readiness_problems(task)


def problem_fields(task: Task, codes: list[str]) -> dict[str, dict[str, Any]]:
    """The message fields stored with some of *codes* (e.g. the ids a baseline mismatch has)."""
    stored = task.problem_fields if isinstance(task.problem_fields, dict) else {}
    return {code: dict(stored[code]) for code in codes if isinstance(stored.get(code), dict)}


def sweep_upload_store() -> dict[str, int]:
    """The daily sweep: dead upload temps and unlisted task files."""
    from utils.uploads import sweep_incoming

    result = {
        "incoming": sweep_incoming(),
        "task_files": sweep_task_dirs(),
    }
    db.session.remove()
    return result
