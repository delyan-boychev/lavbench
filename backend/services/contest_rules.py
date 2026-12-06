"""Rules that decide results: windows, deadlines, the counted run, ranking and finalising.

Every route, query and service that needs one of these rules calls this module; score
visibility stays in ``utils.score_visibility``.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, true

from config import Config
from models import Challenge, Stage, Submission, Task, User, db
from services.submission_status import ACTIVE_STATUSES, COMPLETED
from utils.dates import iso_z, utcnow
from utils.score_visibility import private_scores_revealed, scores_final

# A competitor may change the final selection until this long after the deadline, or after
# their last run sent before it finished (when its result was first shown), whichever is later
FINAL_SELECTION_WINDOW = timedelta(seconds=300)


def grace_period() -> timedelta:
    return timedelta(seconds=int(Config.DEADLINE_GRACE_PERIOD_SECONDS))


def _task_stage(task: Task) -> Stage | None:
    stage: Stage | None = getattr(task, "stage", None) if task.stage_id else None
    if stage is None and task.stage_id:
        stage = db.session.get(Stage, task.stage_id)
    return stage


# ── The submission window ──
NOT_STARTED = "not_started"
OPEN = "open"
GRACE = "grace"
FROZEN = "frozen"
CLOSED = "closed"
RESULTS_PENDING = "pending"
RESULTS_FINAL = "final"
RESULTS_PUBLISHED = "published"


@dataclass(frozen=True)
class WindowState:
    """Where a competition or stage stands for submissions, and when that next changes."""

    state: str
    opens_at: datetime | None
    # The published end; submissions are accepted until ``closes_at`` (end plus grace)
    ends_at: datetime | None
    closes_at: datetime | None
    grace_seconds: int
    results: str
    changes_at: datetime | None

    def to_dict(self, view_role: str) -> dict[str, Any]:
        # Finalised but not revealed is staff information
        results = self.results
        if view_role == "competitor" and results == RESULTS_FINAL:
            results = RESULTS_PENDING
        return {
            "state": self.state,
            "opens_at": iso_z(self.opens_at),
            "ends_at": iso_z(self.ends_at),
            "closes_at": iso_z(self.closes_at),
            "grace_seconds": self.grace_seconds,
            "results": results,
            "changes_at": iso_z(self.changes_at),
        }


def _results(challenge: Challenge, stage: Stage | None) -> str:
    if not scores_final(challenge, stage):
        return RESULTS_PENDING
    return RESULTS_PUBLISHED if private_scores_revealed(challenge, stage) else RESULTS_FINAL


def window_state(
    challenge: Challenge, stage: Stage | None = None, now: datetime | None = None
) -> WindowState:
    """The one window rule: closed, frozen or final first, then the stage's own times."""
    now = now or utcnow()
    grace = grace_period()
    opens_at = stage.start_time if stage is not None else challenge.start_time
    ends_at = stage.end_time if stage is not None else challenge.end_time
    closes_at = ends_at + grace if ends_at is not None else None
    changes_at: datetime | None = None
    if not challenge.is_active or challenge.is_archived:
        state = CLOSED
    elif challenge.is_frozen:
        state = FROZEN
    elif scores_final(challenge, stage):
        state = CLOSED
    elif opens_at is not None and now < opens_at:
        state, changes_at = NOT_STARTED, opens_at
    elif ends_at is None or now <= ends_at:
        state, changes_at = OPEN, ends_at
    elif closes_at is not None and now <= closes_at:
        state, changes_at = GRACE, closes_at
    else:
        state = CLOSED
    return WindowState(
        state=state,
        opens_at=opens_at,
        ends_at=ends_at,
        closes_at=closes_at,
        grace_seconds=int(grace.total_seconds()),
        results=_results(challenge, stage),
        changes_at=changes_at,
    )


def task_window(task: Task, challenge: Challenge, now: datetime | None = None) -> WindowState:
    """The window of the task's stage, else of the competition."""
    return window_state(challenge, _task_stage(task), now)


def competitor_window_stage(challenge: Challenge, now: datetime | None = None) -> Stage | None:
    """The stage a competitor's countdown follows: the current, else the next, else the last
    regular stage; None when the competition has no regular stage."""
    now = now or utcnow()
    stages: list[Stage] = list(challenge.stages)
    regular = sorted((s for s in stages if not s.is_test), key=lambda s: s.start_time)
    if not regular:
        return None
    grace = grace_period()
    for stage in regular:
        if stage.start_time <= now <= stage.end_time + grace:
            return stage
    upcoming = [s for s in regular if s.start_time > now]
    return upcoming[0] if upcoming else regular[-1]


def attach_windows(
    payload: dict[str, Any], challenge: Challenge, view_role: str, now: datetime | None = None
) -> dict[str, Any]:
    """Set ``window`` on a challenge payload, its stages and its tasks, all at one ``now``."""
    now = now or utcnow()
    stages: list[Stage] = list(challenge.stages)
    stage_windows = {str(s.id): window_state(challenge, s, now).to_dict(view_role) for s in stages}
    own = window_state(challenge, None, now).to_dict(view_role)
    if view_role == "competitor":
        followed = competitor_window_stage(challenge, now)
        payload["window"] = stage_windows[str(followed.id)] if followed is not None else own
    else:
        payload["window"] = own
    for stage in payload.get("stages") or []:
        stage["window"] = stage_windows.get(str(stage["id"]), own)
    for task in payload.get("tasks") or []:
        stage_id = task.get("stage_id")
        task["window"] = stage_windows.get(str(stage_id), own) if stage_id else own
    return payload


def submission_deadline(task: Task, challenge: Challenge) -> datetime | None:
    """The last moment a submission to the task is accepted: its end time plus the grace.

    The stage's end when the task has a stage with one, else the competition's end.
    Competitors are shown the end time itself; the grace only absorbs delays.
    """
    stage = _task_stage(task)
    base = stage.end_time if stage is not None and stage.end_time is not None else None
    base = base or challenge.end_time
    if base is None:
        return None
    deadline: datetime = base + grace_period()
    return deadline


def is_submission_eligible(submission: Submission, task: Task, challenge: Challenge) -> bool:
    """Whether a submission was sent within the task's deadline (grace included)."""
    deadline = submission_deadline(task, challenge)
    return deadline is None or (
        submission.created_at is not None and submission.created_at <= deadline
    )


# ── The counted run ──
# One ordering, read in SQL and in Python: the selected final submission, then the best
# public score, then the faster run, then the earlier submission, then the id. Private
# scores never decide which run counts, before or after they are revealed


def counted_run_order() -> tuple[Any, ...]:
    """The ORDER BY of the counted run, best first; NULLs sort last on every engine."""
    return (
        Submission.is_final_selection.desc().nulls_last(),
        Submission.public_score.desc().nulls_last(),
        Submission.execution_time_ms.asc().nulls_last(),
        Submission.created_at.asc().nulls_last(),
        Submission.id.asc(),
    )


def counted_run_key(submission: Submission) -> tuple[Any, ...]:
    """The same ordering as ``counted_run_order`` as an ascending Python sort key."""
    final = submission.is_final_selection
    public = submission.public_score
    runtime = submission.execution_time_ms
    created = submission.created_at
    return (
        final is None,
        not final,
        public is None,
        -(public or 0.0),
        runtime is None,
        runtime or 0,
        created is None,
        created or datetime.min,
        str(submission.id),
    )


def counted_run(
    task: Task, user_subs: Iterable[Submission], challenge: Challenge
) -> Submission | None:
    """The run that counts among one competitor's completed runs on a task."""
    eligible = [s for s in user_subs if is_submission_eligible(s, task, challenge)]
    return min(eligible, key=counted_run_key) if eligible else None


# ── Ranking ──
# Ties share a rank and list by the shown name; runtime and submission time never order rows


def ranked_by_points(view_role: str, challenge: Challenge, stage: Stage | None = None) -> bool:
    """Whether a tab ranks by points: once final, and for competitors once revealed."""
    if view_role in ("admin", "jury"):
        return scores_final(challenge, stage)
    return private_scores_revealed(challenge, stage)


def points_editable(challenge: Challenge, stage: Stage | None) -> bool:
    """Whether staff may still change a task's manual points: not once its results are public."""
    if challenge.scores_finalized and challenge.reveal_results:
        return False
    return not (stage is not None and stage.is_finalized and stage.reveal_results)


def points_reason_required(challenge: Challenge) -> bool:
    """Whether a change of manual points needs a reason: after the competition is finalised."""
    return bool(challenge.scores_finalized)


def holds_rank(entry: dict[str, Any], has_score: bool, points: float = 0) -> bool:
    """Return whether a row takes a rank: a scored run, or points on a tab ranked by points."""
    return not entry.get("is_baseline_entry") and (has_score or points > 0)


def ranking_key(entry: dict[str, Any], by_points: bool, display_name: str) -> tuple[Any, ...]:
    """The ascending sort key of a leaderboard row: by points once ranked by points, else by
    public score; unscored rows last; ties by the shown name, then the user id."""
    value = (entry.get("total_points") or 0) if by_points else entry.get("public_score")
    user = entry.get("user") or {}
    return (
        value is None,
        -(value or 0),
        not entry.get("has_submitted"),
        display_name.casefold(),
        str(user.get("id") or user.get("alias_id") or entry.get("label") or ""),
    )


def assign_overall_ranks(entries: list[dict[str, Any]], by_points: bool) -> None:
    """Rank entries already sorted by ``ranking_key``; equal values share a rank."""
    key = "total_points" if by_points else "public_score"
    position = 0
    rank: int | None = None
    previous: Any = None
    for entry in entries:
        points = (entry.get("total_points") or 0) if by_points else 0
        if not holds_rank(entry, bool(entry.get("has_submitted")), points):
            entry["rank"] = None
            continue
        position += 1
        value = entry.get(key)
        if position == 1 or value != previous:
            rank = position
        entry["rank"] = rank
        previous = value


# ── Final selection ──


@dataclass(frozen=True)
class SelectionWindow:
    """Whether a competitor may still choose the final submission of a task, and until when."""

    open: bool
    # None while a run sent before the deadline is still waiting or running
    closes_at: datetime | None


def is_selectable(submission: Submission, task: Task, challenge: Challenge) -> bool:
    """A scored, completed, own run sent within the deadline: one the switch can choose."""
    return (
        submission.status == COMPLETED
        and not submission.is_baseline
        and submission.public_score is not None
        and is_submission_eligible(submission, task, challenge)
    )


def scored_runs(user_id: Any, tasks: list[Task], challenge: Challenge) -> dict[str, int]:
    """How many selectable runs a competitor has on each task, in one query."""
    if not tasks:
        return {}
    per_task = []
    for task in tasks:
        deadline = submission_deadline(task, challenge)
        on_time = Submission.created_at <= deadline if deadline is not None else true()
        per_task.append(and_(Submission.task_id == task.id, on_time))
    rows = (
        db.session.query(Submission.task_id, func.count(Submission.id))
        .filter(
            Submission.user_id == user_id,
            Submission.status == COMPLETED,
            Submission.is_baseline.is_(False),
            Submission.public_score.isnot(None),
            or_(*per_task),
        )
        .group_by(Submission.task_id)
    )
    counts = {str(task_id): int(count) for task_id, count in rows}
    return {str(task.id): counts.get(str(task.id), 0) for task in tasks}


def _window_close(deadline: datetime, last_finished: datetime | None) -> datetime:
    start = max(deadline, last_finished) if last_finished else deadline
    return start + FINAL_SELECTION_WINDOW


def selection_window(
    user_id: Any, task: Task, challenge: Challenge, now: datetime | None = None
) -> SelectionWindow:
    """The final-selection window of one competitor on one task."""
    deadline = submission_deadline(task, challenge)
    if deadline is None:
        return SelectionWindow(open=True, closes_at=None)
    base = Submission.query.filter(
        Submission.user_id == user_id,
        Submission.task_id == task.id,
        Submission.is_baseline.is_(False),
        Submission.created_at <= deadline,
    )
    if base.filter(Submission.status.in_(ACTIVE_STATUSES)).first() is not None:
        return SelectionWindow(open=True, closes_at=None)
    last_finished = base.with_entities(func.max(Submission.finished_at)).scalar()
    closes_at = _window_close(deadline, last_finished)
    return SelectionWindow(open=(now or utcnow()) <= closes_at, closes_at=closes_at)


def _competitor_runs(task_ids: list[Any]) -> Any:
    return (
        Submission.query.join(User, Submission.user_id == User.id)
        .filter(
            Submission.task_id.in_(task_ids),
            Submission.is_baseline.is_(False),
            User.role == "competitor",
        )
        .with_entities(Submission)
    )


def latest_selection_close(tasks: list[Task], challenge: Challenge) -> datetime | None:
    """When the last competitor's final-selection window closes on any of the tasks."""
    latest: datetime | None = None
    by_deadline: dict[datetime, list[Any]] = {}
    for task in tasks:
        deadline = submission_deadline(task, challenge)
        if deadline is not None:
            by_deadline.setdefault(deadline, []).append(task.id)
    for deadline, task_ids in by_deadline.items():
        last_finished = (
            _competitor_runs(task_ids)
            .filter(Submission.created_at <= deadline)
            .with_entities(func.max(Submission.finished_at))
            .scalar()
        )
        closes = _window_close(deadline, last_finished)
        latest = closes if latest is None or closes > latest else latest
    return latest


def pending_competitor_runs(tasks: list[Task]) -> int:
    """Competitor runs on the tasks that are still waiting or running."""
    task_ids = [task.id for task in tasks]
    if not task_ids:
        return 0
    count: int = _competitor_runs(task_ids).filter(Submission.status.in_(ACTIVE_STATUSES)).count()
    return count


# ── Finalising ──
FINALIZE_NOT_ENDED = "not_ended"
FINALIZE_RUNS_PENDING = "runs_pending"
FINALIZE_SELECTION_OPEN = "selection_open"


@dataclass(frozen=True)
class FinalizeReadiness:
    """Whether a stage or competition may be finalised; if not, why and from when."""

    ready: bool
    reason: str | None = None
    available_at: datetime | None = None
    pending_runs: int = 0


def finalize_readiness(
    challenge: Challenge, stage: Stage | None = None, now: datetime | None = None
) -> FinalizeReadiness:
    """Finalising needs the deadline and grace over, no competitor run left and every
    competitor's final-selection window closed; the competition skips its test stages."""
    now = now or utcnow()
    end = stage.end_time if stage is not None else challenge.end_time
    if end is not None and now <= end + grace_period():
        return FinalizeReadiness(False, FINALIZE_NOT_ENDED, end + grace_period())
    if stage is not None:
        tasks = Task.query.filter_by(stage_id=stage.id).all()
    else:
        test_stage_ids = {
            s.id for s in Stage.query.filter_by(challenge_id=challenge.id) if s.is_test
        }
        tasks = [
            t
            for t in Task.query.filter_by(challenge_id=challenge.id).all()
            if t.stage_id not in test_stage_ids
        ]
    pending = pending_competitor_runs(tasks)
    if pending:
        return FinalizeReadiness(False, FINALIZE_RUNS_PENDING, None, pending)
    closes = latest_selection_close(tasks, challenge)
    if closes is not None and now <= closes:
        return FinalizeReadiness(False, FINALIZE_SELECTION_OPEN, closes)
    return FinalizeReadiness(True)
