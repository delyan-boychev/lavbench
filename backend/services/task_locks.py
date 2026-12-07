"""Whether a task's mode, scoring and published files can still change: one rule each."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, cast

from flask import Response
from sqlalchemy import Exists

from models import Submission, Task, User, db
from models.task import STAFF_ROLES
from services.environment_service import owner_published, published_owners
from utils.error_utils import err


def competitor_submitted(task_ids: Iterable[Any]) -> set[str]:
    """Ids of the tasks that have a competitor's submission, in one query."""
    ids = list(task_ids)
    if not ids:
        return set()
    rows = (
        db.session.query(Submission.task_id)
        .join(User, Submission.user_id == User.id)
        .filter(
            Submission.task_id.in_(ids),
            Submission.is_baseline.is_(False),
            User.role == "competitor",
        )
        .distinct()
        .all()
    )
    return {str(task_id) for (task_id,) in rows}


def mode_lock_probe(task: Task) -> Exists:
    """Whether a competitor has submitted to the task, as an EXISTS another query can select."""
    # EXISTS stops at the first row, so the cost does not grow with the submissions
    probe = (
        db.session.query(Submission.id)
        .join(User, Submission.user_id == User.id)
        .filter(
            Submission.task_id == task.id,
            Submission.is_baseline.is_(False),
            User.role == "competitor",
        )
        .exists()
    )
    # Never correlated, so it reads every run even when selected by a query over submissions
    return cast(Exists, probe.correlate(None))


def mode_locked(task: Task) -> bool:
    """The evaluation mode is fixed once a competitor has submitted to the task."""
    return bool(db.session.query(mode_lock_probe(task)).scalar())


def scoring_refusal(task: Task, field: str) -> tuple[Response, int] | None:
    """Refuse a scoring change once a competitor has submitted, so scored runs keep one rule."""
    if not mode_locked(task):
        return None
    return err("ERR_TASK_SCORING_LOCKED", 409, field=field, reason="rescore_required")


# Only staff edit tasks; competitor views skip the scan over every submission
UNLOCKED = {"mode_locked": False, "files_locked": False, "scoring_locked": False}


def task_locks(tasks: list[Task], view_role: str = "admin") -> dict[str, dict[str, bool]]:
    """``mode_locked``, ``scoring_locked`` and ``files_locked`` for every task, in few queries."""
    if view_role not in STAFF_ROLES:
        return {str(task.id): dict(UNLOCKED) for task in tasks}
    submitted = competitor_submitted(task.id for task in tasks)
    published: dict[Any, set[str | None]] = {}
    locks = {}
    for task in tasks:
        if task.challenge_id not in published:
            published[task.challenge_id] = published_owners(task.challenge_id)
        locks[str(task.id)] = {
            "mode_locked": str(task.id) in submitted,
            # The same rule as the mode: a competitor's submission fixes how runs are scored
            "scoring_locked": str(task.id) in submitted,
            "files_locked": owner_published(published[task.challenge_id], task.stage_id),
        }
    return locks
