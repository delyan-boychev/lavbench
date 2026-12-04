"""Which tasks of a competition a competitor may see: the one rule every competitor view uses."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from utils.dates import utcnow
from utils.files import task_file_visibility


def _visible_stage_ids(challenge: Any, now: datetime) -> set[Any] | None:
    """The stages whose tasks a competitor sees now; None when every task is shown.

    Before the start only a running test stage's tasks are shown. After it, a competition
    with regular stages shows the tasks of the stages that have started; one without
    stages shows every task.
    """
    stages = list(challenge.stages)
    if challenge.start_time and now < challenge.start_time:
        return {s.id for s in stages if s.is_test and s.start_time <= now <= s.end_time}
    regular = [s for s in stages if not s.is_test]
    if not regular:
        return None
    return {s.id for s in regular if s.start_time and s.start_time <= now}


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
        # Before the start only the stages whose tasks are shown, the running test stage
        shown = {str(t.get("stage_id")) for t in tasks}
        challenge_dict["stages"] = [s for s in challenge_dict["stages"] if str(s["id"]) in shown]
    return challenge_dict
