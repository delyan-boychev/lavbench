"""Once a competition has any stage, test stage included, every task belongs to one of them."""

from __future__ import annotations

from typing import Any

from flask import Response

from models import Stage, Task, db
from utils.error_utils import err

ErrorResult = tuple[Response, int]


def stages_of(challenge_id: Any) -> list[Stage]:
    """The competition's stages in time order; when there are any, they own all its tasks."""
    return list(
        Stage.query.filter_by(challenge_id=challenge_id)
        .order_by(Stage.start_time, Stage.stage_number)
        .all()
    )


def task_stage_refusal(challenge_id: Any, stage_id: Any) -> ErrorResult | None:
    """A task's stage must be one of the competition's, and is required once it has any."""
    if stage_id:
        if Stage.query.filter_by(id=stage_id, challenge_id=challenge_id).first() is None:
            return err("ERR_INVALID_STAGE_ID", 400, field="stage_id")
        return None
    if stages_of(challenge_id):
        return err("ERR_STAGE_REQUIRED", 400, field="stage_id")
    return None


def stageless_task_ids(challenge_id: Any) -> list[Any]:
    rows = db.session.query(Task.id).filter(
        Task.challenge_id == challenge_id, Task.stage_id.is_(None)
    )
    return [task_id for (task_id,) in rows.order_by(Task.id)]


def take_stageless_tasks(stage: Stage) -> list[str]:
    """Move the competition's tasks without a stage into its new first stage; the caller
    commits with the stage and audits the returned ids."""
    task_ids = stageless_task_ids(stage.challenge_id)
    if task_ids:
        Task.query.filter(Task.id.in_(task_ids)).update(
            {Task.stage_id: stage.id}, synchronize_session=False
        )
    return [str(task_id) for task_id in task_ids]


def test_stage_refusal(challenge_id: Any) -> ErrorResult | None:
    """A first stage takes the tasks without a stage, which a test stage cannot hold."""
    count = len(stageless_task_ids(challenge_id))
    if count:
        return err("ERR_TASKS_NEED_STAGE", 409, field="test_stage_start_time", count=count)
    return None


def delete_refusal(stage: Stage) -> ErrorResult | None:
    """A stage keeps its tasks, so it is deleted only once they are moved or deleted."""
    count = int(Task.query.filter_by(stage_id=stage.id).count())
    if count:
        return err("ERR_STAGE_HAS_TASKS", 409, count=count)
    return None
