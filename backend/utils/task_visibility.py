"""Which tasks of a competition a competitor may see: the one rule every competitor view uses."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from utils.dates import utcnow
from utils.files import task_file_visibility


def _visible_stage_ids(challenge: Any, now: datetime) -> set[Any] | None:
    """The stages whose tasks a competitor sees now; None when every task is shown.

    Before the start no task is shown. After it, a competition with stages shows the tasks
    of the stages that have started; one without stages shows every task.
    """
    if challenge.start_time and now < challenge.start_time:
        return set()
    stages = list(challenge.stages)
    if not stages:
        return None
    return {s.id for s in stages if s.start_time and s.start_time <= now}


def competitor_visible_tasks(challenge: Any, now: datetime | None = None) -> list[Any]:
    """The tasks a registered competitor may see now, in the competition's task order."""
    visible = _visible_stage_ids(challenge, now or utcnow())
    if visible is None:
        return list(challenge.tasks)
    return [t for t in challenge.tasks if t.stage_id in visible]


def competitor_task_access(user_id: Any, task: Any, now: datetime | None = None) -> bool:
    """The one rule for a competitor's access to a task: registered, and the task is visible."""
    from utils.access import ensure_registered

    challenge = task.challenge
    if challenge is None or ensure_registered(user_id, challenge.id) is None:
        return False
    visible = _visible_stage_ids(challenge, now or utcnow())
    return visible is None or task.stage_id in visible


def filter_challenge_for_competitor(challenge: Any) -> dict[str, Any]:
    """The competition as a competitor sees it: visible tasks only, public files only."""
    now = utcnow()
    challenge_dict: dict[str, Any] = challenge.to_dict()
    visible = {str(t.id) for t in competitor_visible_tasks(challenge, now)}
    tasks = []
    for t in challenge_dict.get("tasks", []):
        if str(t.get("id")) not in visible:
            continue
        # Hidden files never reach competitors
        if t.get("files"):
            t["files"] = [f for f in t["files"] if task_file_visibility(f) == "public"]
        tasks.append(t)
    challenge_dict["tasks"] = tasks
    if challenge.start_time and now < challenge.start_time:
        challenge_dict["stages"] = []
    return challenge_dict
