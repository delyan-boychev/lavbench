"""Service-layer functions for submission creation, validation, and status management."""

from __future__ import annotations

import ast
import contextlib
import json
import logging
import math
from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from flask import Response
from sqlalchemy import and_, case, func, or_, text
from sqlalchemy.exc import IntegrityError

from config import Config
from models import Challenge, Environment, Stage, Submission, Task, User, db
from models.base import new_id
from models.submission import (
    ORIGIN_EMERGENCY_UPLOAD,
    ORIGIN_UPLOAD,
    ORIGINS,
    remove_stored_files,
)
from services.contest_rules import CLOSED, FROZEN, NOT_STARTED, is_selectable, window_state
from services.execution import notebook_runner
from services.notebook_mode import (
    ExecutionEnvironment,
    execution_environment,
    notebook_mode_available,
    notebook_mode_unavailable,
)
from services.scoring import new_attempt_id, send_score_job
from services.submission_status import (
    ACTIVE_STATUSES,
    ALREADY_SUBMITTED,
    DUPLICATE,
    FAILED,
    INFRA_FAILURE,
    KILLED,
    QUEUED,
    RECEIVED,
    REFUSED,
    UNCOUNTED_DETAILS,
    WITHDRAWN,
    transition,
)
from services.task_data import problem_fields, readiness_by_task, readiness_problems
from utils.access import ensure_registered
from utils.cache_utils import SCORE_QUEUE
from utils.dates import iso_z, local_day_start_utc, next_local_midnight_utc, utcnow
from utils.error_utils import (
    DEFAULT_ERROR_MESSAGES,
    SERVICE_BUSY_RETRY_SECONDS,
    err,
    service_busy,
    with_retry_after,
)
from utils.json_utils import compact_json, safe_json_loads
from utils.request_helpers import after_response
from utils.task_visibility import competitor_task_access

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from services.file_submission import Pending, SubmissionFiles


def validate_submission_allowed(
    user_id: str, user_role: str, task: Task, challenge: Challenge, at: datetime | None = None
) -> tuple[Response, int] | None:
    """Gate every submission before registration-independent work starts.

    Enforces, in order: active, not archived, not frozen, not finalized
    (competitors), stage/challenge deadlines with grace period, and task
    readiness (no recorded problem codes). The window is read at ``at``, the submission's
    receipt (now by default). Returns an ``err()`` response when blocked, otherwise
    ``None``. ``accept_submission`` adds the registration check, the AST rules and the
    quotas around it.
    """
    if not challenge.is_active:
        return err("ERR_CHALLENGE_INACTIVE", 400)
    if challenge.is_archived:
        return err("ERR_CHALLENGE_ARCHIVED", 400)
    stage = db.session.get(Stage, task.stage_id) if task and task.stage_id else None
    window = window_state(challenge, stage, at)
    if window.state == FROZEN:
        return err("ERR_COMPETITION_FROZEN", 403)

    if user_role == "competitor":
        if challenge.scores_finalized:
            return err("ERR_COMPETITION_FINALIZED", 403)
        if stage is not None:
            if window.state == NOT_STARTED:
                return err(
                    "ERR_STAGE_NOT_STARTED",
                    400,
                    message=f"The stage '{stage.title}' has not started yet.",
                )
            if window.state == CLOSED:
                return err(
                    "ERR_STAGE_DEADLINE_PASSED",
                    400,
                    message=f"The deadline for the stage '{stage.title}' has passed.",
                )
        else:
            if window.state == NOT_STARTED:
                return err("ERR_COMPETITION_NOT_STARTED", 400)
            if window.state == CLOSED:
                return err("ERR_COMPETITION_ENDED", 400)

    if task and not task.is_file_mode and not notebook_mode_available():
        return notebook_mode_unavailable()

    codes = readiness_problems(task) if task else []
    if codes:
        # Strict readiness gate: any build, labels, data or baseline problem blocks
        # submissions and reports every root cause (translated client-side)
        fields = problem_fields(task, codes)
        problems = [_problem_entry(code, fields.get(code, {})) for code in codes]
        return err("ERR_TASK_NOT_READY", 403, problems=problems)

    return None


def _problem_entry(code: str, fields: dict[str, Any]) -> dict[str, Any]:
    message = DEFAULT_ERROR_MESSAGES.get(code, "Task unavailable.")
    if fields:
        with contextlib.suppress(KeyError, IndexError, ValueError):
            message = message.format(**fields)
    return {**fields, "code": code, "message": message}


def submission_gate(
    task: Task, challenge: Challenge, user_id: Any, user_role: str, at: datetime | None = None
) -> tuple[Response, int] | None:
    """Registration, window (at ``at``) and readiness: the gates every submission passes."""
    if user_role == "competitor" and ensure_registered(user_id, challenge.id) is None:
        return err("ERR_NOT_REGISTERED", 403)
    blocked = validate_submission_allowed(user_id, user_role, task, challenge, at)
    if blocked is None and user_role == "competitor" and not competitor_task_access(user_id, task):
        return err("ERR_NOT_AVAILABLE", 403)
    return blocked


def quota_counted(query: Any) -> Any:
    """Restrict a Submission query to rows that count toward a quota.

    Baselines are system runs, infrastructure failures are the platform's fault and a refused
    file was never scored, so none uses a competitor's daily or per-task allowance (Q22).
    """
    return query.filter(
        Submission.is_baseline.is_(False),
        or_(
            Submission.detailed_status.is_(None),
            Submission.detailed_status.not_in(UNCOUNTED_DETAILS),
        ),
    )


# Lower runs first: staff and baselines, then competitors by runs used today (0, 1-2, 3-5, 6+)
STAFF_PRIORITY = 0
_RUNS_TODAY_GROUP_STARTS = (1, 3, 6)


def submission_priority(user_role: str, runs_today: int) -> int:
    """Return the broker priority of a staff or competitor run (baselines use STAFF_PRIORITY)."""
    if user_role in ("admin", "jury"):
        return STAFF_PRIORITY
    return 1 + bisect_right(_RUNS_TODAY_GROUP_STARTS, runs_today)


def runs_today(
    user_id: Any, challenge: Challenge, task_ids: list[Any], now: datetime | None = None
) -> dict[str, int]:
    """Runs counting toward the daily limit sent today (the challenge's local day), by task id."""
    if not task_ids:
        return {}
    rows = quota_counted(
        db.session.query(Submission.task_id, func.count(Submission.id)).filter(
            Submission.user_id == user_id,
            Submission.challenge_id == challenge.id,
            Submission.task_id.in_(task_ids),
            Submission.created_at >= local_day_start_utc(challenge.timezone, now),
        )
    ).group_by(Submission.task_id)
    counts = {str(task_id): int(count) for task_id, count in rows}
    return {str(task_id): counts.get(str(task_id), 0) for task_id in task_ids}


@dataclass(frozen=True)
class SentToday:
    """A sender's runs to one task today: those that count, and refused ones that age priority."""

    counted: int
    refused: int


def sent_today(user_id: Any, challenge: Challenge, task_id: Any, now: datetime) -> SentToday:
    """Count a task's runs sent today in one query; a run sent again or withdrawn ages nothing."""
    counted = or_(
        Submission.detailed_status.is_(None),
        Submission.detailed_status.not_in(UNCOUNTED_DETAILS),
    )
    aging_refusal = and_(
        Submission.detailed_status == REFUSED,
        or_(
            Submission.failure_code.is_(None),
            Submission.failure_code.not_in((DUPLICATE, ALREADY_SUBMITTED, WITHDRAWN)),
        ),
    )
    row = (
        db.session.query(
            func.coalesce(func.sum(case((counted, 1), else_=0)), 0),
            func.coalesce(func.sum(case((aging_refusal, 1), else_=0)), 0),
        )
        .filter(
            Submission.user_id == user_id,
            Submission.challenge_id == challenge.id,
            Submission.task_id == task_id,
            Submission.is_baseline.is_(False),
            Submission.created_at >= local_day_start_utc(challenge.timezone, now),
        )
        .one()
    )
    return SentToday(counted=int(row[0]), refused=int(row[1]))


@dataclass(frozen=True)
class PeriodUse:
    """A competitor's use of a task's rolling quota: runs in the window and when one frees."""

    used: int
    resets_at: datetime | None


def period_uses(user_id: Any, tasks: list[Task], now: datetime) -> dict[str, PeriodUse]:
    """Each task's rolling quota in use, by task id, in one query; tasks without one are absent."""
    periods = {
        str(task.id): timedelta(hours=task.submission_period_hours)
        for task in tasks
        if task.max_submissions_per_period and task.submission_period_hours
    }
    if not periods:
        return {}
    in_window = or_(
        *(
            and_(Submission.task_id == task_id, Submission.created_at >= now - period)
            for task_id, period in periods.items()
        )
    )
    rows = quota_counted(
        db.session.query(
            Submission.task_id, func.count(Submission.id), func.min(Submission.created_at)
        ).filter(Submission.user_id == user_id, in_window)
    ).group_by(Submission.task_id)
    found = {str(task_id): (int(used), oldest) for task_id, used, oldest in rows}
    uses = {}
    for task_id, period in periods.items():
        used, oldest = found.get(task_id, (0, None))
        uses[task_id] = PeriodUse(used, oldest + period if oldest is not None else None)
    return uses


def _killed_runs_still_running(user_id: Any) -> int:
    """Killed runs whose sandbox has not been removed yet still hold an active-run slot."""
    from utils.cache_utils import get_coordination_client, sandbox_live_key

    attempts = [
        attempt
        for (attempt,) in db.session.query(Submission.celery_task_id).filter(
            Submission.user_id == user_id,
            Submission.is_baseline.is_(False),
            Submission.detailed_status == KILLED,
            Submission.celery_task_id.isnot(None),
            Submission.created_at >= utcnow() - timedelta(days=1),
        )
    ]
    r = get_coordination_client()
    if not attempts or r is None:
        return 0
    try:
        pipe = r.pipeline(transaction=False)
        for attempt in attempts:
            pipe.exists(sandbox_live_key(attempt))
        return sum(1 for hit in pipe.execute() if hit)
    except Exception as e:
        logger.warning("Could not read live sandboxes of user %s: %s", user_id, e)
        return 0


def active_runs(user_id: Any) -> int:
    """Notebook runs of a competitor holding an active-run slot, in every competition.

    The limit protects the execution workers, so file submissions, which only wait for a
    fetch or a score, never take a slot.
    """
    queued_or_running: int = (
        Submission.query.join(Task, Task.id == Submission.task_id)
        .filter(
            Submission.user_id == user_id,
            Submission.is_baseline.is_(False),
            Submission.status.in_(ACTIVE_STATUSES),
            Task.evaluation_mode != "file",
        )
        .count()
    )
    return queued_or_running + _killed_runs_still_running(user_id)


@dataclass(frozen=True)
class RunsLeft:
    """How many more runs a competitor may send to a task now, under the tighter limit."""

    left: int
    limit: int
    resets_at: datetime | None


def remaining_runs(
    task: Task, challenge: Challenge, used: int, period: PeriodUse | None, now: datetime
) -> RunsLeft:
    """The daily limit's runs left, or the task's rolling quota's when fewer remain."""
    limit = challenge.max_eval_requests
    left = RunsLeft(max(0, limit - used), limit, next_local_midnight_utc(challenge.timezone, now))
    if period is not None and task.max_submissions_per_period - period.used < left.left:
        quota = task.max_submissions_per_period
        left = RunsLeft(max(0, quota - period.used), quota, period.resets_at)
    return left


def runs_left(user_id: Any, task: Task, challenge: Challenge, now: datetime) -> RunsLeft:
    """A competitor's runs left on a task now, read from the database."""
    used = runs_today(user_id, challenge, [task.id], now)[str(task.id)]
    period = period_uses(user_id, [task], now).get(str(task.id))
    return remaining_runs(task, challenge, used, period, now)


@dataclass(frozen=True)
class QuotaBlock:
    """Why a competitor's next run on a task would be refused, and when that changes."""

    code: str
    limit: int
    resets_at: datetime | None

    def to_dict(self) -> dict[str, Any]:
        resets_at = iso_z(self.resets_at) if self.resets_at else None
        return {"code": self.code, "limit": self.limit, "resets_at": resets_at}


def quota_block(
    task: Task,
    challenge: Challenge,
    used_today: int,
    period: PeriodUse | None,
    active: int | None,
    now: datetime,
) -> QuotaBlock | None:
    """The first limit a new run would exceed: the daily limit, the task's rolling quota, then
    the competitor's active runs (``active`` is None for staff, who have no such limit)."""
    if used_today >= challenge.max_eval_requests:
        return QuotaBlock(
            "ERR_DAILY_LIMIT_REACHED",
            challenge.max_eval_requests,
            next_local_midnight_utc(challenge.timezone, now),
        )
    if period is not None and period.used >= task.max_submissions_per_period:
        return QuotaBlock(
            "ERR_TASK_LIMIT_REACHED", task.max_submissions_per_period, period.resets_at or now
        )
    if active is not None and active >= Config.MAX_ACTIVE_RUNS_PER_USER:
        return QuotaBlock("ERR_TOO_MANY_ACTIVE_RUNS", Config.MAX_ACTIVE_RUNS_PER_USER, None)
    return None


def _seconds_until(moment: datetime, now: datetime) -> int:
    return max(1, math.ceil((moment - now).total_seconds()))


def _check_quotas(
    user_id: Any,
    user_role: str,
    task: Task,
    challenge: Challenge,
    used_today: int,
    period: PeriodUse | None,
) -> tuple[Response, int] | None:
    """Refuse a run over a quota: 429, with Retry-After when the quota frees at a known time."""
    now = utcnow()
    active = active_runs(user_id) if user_role == "competitor" and not task.is_file_mode else None
    block = quota_block(task, challenge, used_today, period, active, now)
    if block is None:
        return None
    if block.code == "ERR_TOO_MANY_ACTIVE_RUNS":
        return err(
            "ERR_TOO_MANY_ACTIVE_RUNS",
            429,
            message=f"You already have {block.limit} runs waiting or running. "
            "Submit again when one of them finishes.",
            limit=block.limit,
        )
    resets_at = block.resets_at or now
    if block.code == "ERR_DAILY_LIMIT_REACHED":
        refused = err(
            "ERR_DAILY_LIMIT_REACHED",
            429,
            message=f"Daily limit for this task reached. Max {block.limit} runs per task per day.",
            limit=block.limit,
            resets_at=iso_z(resets_at),
        )
    else:
        refused = err(
            "ERR_TASK_LIMIT_REACHED",
            429,
            message=f"Task limit reached. Max {block.limit} submissions per "
            f"{task.submission_period_hours} hours.",
            limit=block.limit,
            resets_at=iso_z(resets_at),
        )
    return with_retry_after(refused, _seconds_until(resets_at, now))


@dataclass(frozen=True)
class Accepted:
    """A stored submission, and whether it was an earlier one for the same run (a replay)."""

    submission: Submission
    replayed: bool = False
    # A competitor's runs left after a new run, taken before its commit, so the answer of a
    # committed run reads nothing more and never fails on a busy database
    runs_left: RunsLeft | None = None


def _commit_keeping_loaded() -> None:
    """Commit without expiring what the request loaded, so its answer reads no row again."""
    session = db.session()
    session.expire_on_commit = False
    try:
        session.commit()
    finally:
        session.expire_on_commit = True


def lock_user(user_id: Any) -> None:
    """Serialise one student's submits until the transaction ends."""
    # FOR NO KEY UPDATE serialises one student's submits without blocking the foreign-key
    # checks of other rows that reference the user; SQLite ignores it and serialises writers
    db.session.query(User.id).filter(User.id == user_id).with_for_update(key_share=True).first()


def bound_statements(deadline: datetime) -> None:
    """Bound each later statement of this transaction by the time left; SQLite, used by the
    tests, has no timeouts."""
    if db.session.get_bind().dialect.name != "postgresql":
        return
    left_ms = max(1, int((deadline - utcnow()).total_seconds() * 1000))
    # SET takes no bind parameters; the value is an int
    db.session.execute(text(f"SET LOCAL statement_timeout = {left_ms}"))


def _with_new_run(period: PeriodUse | None, task: Task, at: datetime) -> PeriodUse | None:
    """A rolling quota's use once a run made ``at`` is stored."""
    if period is None:
        return None
    resets_at = period.resets_at or at + timedelta(hours=task.submission_period_hours)
    return PeriodUse(period.used + 1, resets_at)


def _past_deadline(deadline: datetime | None, received_at: datetime, step: str) -> bool:
    """Whether an accept ran out of time; then it rolls back and creates no row."""
    if deadline is None or utcnow() < deadline:
        return False
    db.session.rollback()
    logger.warning(
        "Submit received at %s gave up %s: past its deadline %s",
        iso_z(received_at),
        step,
        iso_z(deadline),
    )
    return True


def run_submission(user_id: Any, task: Task, run_id: str) -> Submission | None:
    """The submission a run made, unless the platform failed it."""
    row: Submission | None = Submission.query.filter(
        Submission.user_id == user_id,
        Submission.task_id == task.id,
        Submission.workspace_run_id == run_id,
        Submission.detailed_status != INFRA_FAILURE,
    ).first()
    return row


def _quota_refusal(
    task: Task,
    challenge: Challenge,
    user_id: Any,
    user_role: str,
    parquet_sha256: str | None,
    queue_name: str,
    used_today: int,
    period: PeriodUse | None,
) -> tuple[Response, int] | None:
    """Duplicate and quota checks, under the user's row lock; the active-run limit and the
    broker's ceiling protect the execution workers, so they apply to notebook runs only."""
    from utils.cache_utils import get_queue_depth

    if parquet_sha256 is not None:
        from services.file_submission import is_duplicate

        if is_duplicate(user_id, task, parquet_sha256):
            return err("ERR_SUBMISSION_DUPLICATE", 409)
    limited = _check_quotas(user_id, user_role, task, challenge, used_today, period)
    if limited:
        return limited
    if not task.is_file_mode and get_queue_depth(queue_name) >= Config.EVALUATION_QUEUE_CEILING:
        return with_retry_after(err("ERR_QUEUE_FULL", 503), SERVICE_BUSY_RETRY_SECONDS)
    return None


def _committed_sha256(files: SubmissionFiles | Pending | None) -> str | None:
    from services.file_submission import Pending

    if isinstance(files, Pending):
        return files.commitment.parquet_sha256 if files.commitment else None
    return files.artifact_sha256 if files is not None else None


def accept_submission(
    task: Task,
    challenge: Challenge,
    user_id: Any,
    user_role: str,
    cells: list[dict[str, Any]],
    *,
    origin: str,
    is_baseline: bool = False,
    infra_retry_count: int = 0,
    files: SubmissionFiles | Pending | None = None,
    run_id: str | None = None,
    received_at: datetime | None = None,
    deadline: datetime | None = None,
) -> Accepted | tuple[Response, int]:
    """Create and dispatch a submission; the single creation path for every route.

    ``received_at``, the moment LavBench held the whole request, is the postmark: the window
    is read at it and it becomes ``created_at``. Competitor submissions pass registration,
    the window and readiness gates, the AST rules and the quotas in one transaction under a
    lock on the user's row; a refusal creates no row and uses no quota (Q21). A run already
    stored (``run_id``) is answered as a replay. Baselines skip those checks: they are the
    system's own run that settles the task's readiness. ``infra_retry_count`` numbers a
    baseline rerun after a platform failure.

    A notebook task takes its code cells, and the AST rules apply to them. A file task takes
    ``files``: the uploaded pair (``SubmissionFiles``), which goes to the score queue, or a
    workspace run (``Pending``), which is ``received`` until the fetch collects its files. A
    Parquet the user already submitted to the task is refused. ``origin`` (one of
    ``models.submission.ORIGINS``) records which route sent it, and ``run_id`` the Run and
    submit staging a workspace submission came from. After the commit the job is sent; a
    failed send of a score or notebook job ends the row as ``failed_infra`` (503). A received
    row's fetch is sent after the answer, and the watchdog sends it again when that fails.

    With a ``deadline`` (nanoColab's call, which stops waiting) the statements after the row
    lock's and the insert's checkpoints are bounded by the time left there, and an accept still
    short of the user's row lock or of its commit at the deadline answers ``ERR_SERVICE_BUSY``
    and stores nothing.
    """
    if origin not in ORIGINS:
        raise ValueError(f"Unknown submission origin {origin!r}")
    from services.file_submission import Pending
    from services.submission_fetch import send_fetch_job
    from utils.cache_utils import FETCH_QUEUE
    from utils.metadata import build_submission_metadata
    from utils.sse_utils import publish_queue_update

    received_at = received_at or utcnow()
    if task.is_file_mode != (files is not None):
        return err("ERR_TASK_MODE_MISMATCH", 409)
    # A notebook run executes only its cells; a file task's cells come from its notebook,
    # which the score step reads
    if files is None and not cells:
        return err("ERR_NO_CODE_CELLS", 400)
    if not is_baseline:
        blocked = submission_gate(task, challenge, user_id, user_role, received_at)
        if blocked:
            return blocked
        if files is None:
            passed, rule_error = check_execution_rules(task, cells)
            if not passed and rule_error is not None:
                return err(
                    "ERR_AST_RULE_FAILED",
                    400,
                    message=str(rule_error),
                    reason=rule_error.reason,
                    detail=rule_error.detail,
                )

    runner = None if task.is_file_mode else notebook_runner()
    if not task.is_file_mode and runner is None:
        return notebook_mode_unavailable()
    execution: ExecutionEnvironment | None = None
    pending = isinstance(files, Pending)
    # A workspace file waits for its fetch, an upload goes to the score service, and a
    # notebook first to its runner
    queue_name = FETCH_QUEUE if pending else SCORE_QUEUE
    if runner is not None:
        resolved = execution_environment(task)
        if isinstance(resolved, tuple):
            return resolved
        execution = resolved
        queue_name = runner.queue_for(execution.gpu_type is not None)
    priority = STAFF_PRIORITY
    locks_mode = False
    left: RunsLeft | None = None
    if not is_baseline:
        if _past_deadline(deadline, received_at, "before the row lock"):
            return service_busy()
        if deadline is not None:
            bound_statements(deadline)
        lock_user(user_id)
        sent = sent_today(user_id, challenge, task.id, received_at)
        used_today = sent.counted
        period = period_uses(user_id, [task], utcnow()).get(str(task.id))
        refused = _quota_refusal(
            task,
            challenge,
            user_id,
            user_role,
            _committed_sha256(files),
            queue_name,
            used_today,
            period,
        )
        if refused:
            # A resend that waited on the lock finds its run stored: a replay, not a refusal
            stored = run_submission(user_id, task, run_id) if run_id is not None else None
            db.session.rollback()
            return Accepted(stored, replayed=True) if stored is not None else refused
        if user_role == "competitor":
            after = _with_new_run(period, task, received_at)
            left = remaining_runs(task, challenge, used_today + 1, after, received_at)
        # A student sending bad files all day does not keep the first place in the queue
        priority = submission_priority(user_role, used_today + sent.refused)
        from services.task_locks import mode_locked

        # The first competitor submission locks the mode, so cached task views go stale;
        # a run already sent today means the mode is locked
        locks_mode = (
            user_role == "competitor" and used_today + sent.refused == 0 and not mode_locked(task)
        )

    status = RECEIVED if pending else QUEUED
    submission_id = new_id()
    attempt_id = new_attempt_id("fetch" if pending else "submission", submission_id)
    submission = Submission(
        id=submission_id,
        origin=origin,
        workspace_run_id=run_id,
        user_id=user_id,
        challenge_id=challenge.id,
        task_id=task.id,
        status=status,
        detailed_status=status,
        is_baseline=is_baseline,
        infra_retry_count=infra_retry_count,
        created_at=received_at,
        celery_task_id=attempt_id,
        queue_name=queue_name,
        queue_priority=priority,
    )
    try:
        if files is not None:
            if isinstance(files, Pending):
                files.record(submission)
            else:
                files.attach(submission)
        if cells:
            submission.code_cells = compact_json(cells)
        db.session.add(submission)
        if deadline is not None:
            bound_statements(deadline)
        db.session.flush()
        if _past_deadline(deadline, received_at, "before the commit"):
            remove_stored_files(submission)
            return service_busy()
        _commit_keeping_loaded()
    except IntegrityError:
        db.session.rollback()
        remove_stored_files(submission)
        # The same run committed by a concurrent request: answer it as a replay
        stored = run_submission(user_id, task, run_id) if run_id is not None else None
        if stored is None:
            raise
        db.session.commit()
        return Accepted(stored, replayed=True)
    except BaseException:
        # A row that was never written leaves no files behind; a gevent timeout included
        db.session.rollback()
        remove_stored_files(submission)
        raise
    if locks_mode:
        from utils.cache_utils import invalidate_challenge_cache

        invalidate_challenge_cache(challenge.id)
    # A queued submission cannot change the leaderboard, which counts completed
    # submissions only; the results path invalidates it when the score arrives
    after_response(publish_queue_update)

    if pending:
        # Sent after the answer, so a hung broker never delays it; a failed send leaves the
        # row received, and the watchdog sends its fetch again
        after_response(lambda: send_fetch_job(submission))
        return Accepted(submission, runs_left=left)
    try:
        if runner is None:
            problem = send_score_job(submission)
            if problem is not None:
                raise RuntimeError(problem)
        else:
            metadata = build_submission_metadata(
                task,
                challenge,
                submission,
                task_files_list=safe_json_loads(task.files, []),
                execution=execution,
            )
            # The dispatch-time limit and HF ZIP are read back by the watchdog and the routes
            db.session.commit()
            runner.dispatch(submission, metadata, priority)
    except Exception as e:
        # No message was sent, so the row keeps no attempt id
        if transition(
            submission.id,
            FAILED,
            from_statuses=(QUEUED,),
            detailed_status=INFRA_FAILURE,
            attempt_id=attempt_id,
            fields={"celery_task_id": None},
        ):
            submission.logs = f"{submission.logs or ''}\nSubmission queue unavailable: {e}".strip()
        db.session.commit()
        publish_queue_update()
        return err("ERR_QUEUE_UNAVAILABLE", 503, submission_id=submission.id)
    return Accepted(submission, runs_left=left)


def create_submission(
    task: Task,
    challenge: Challenge,
    user_id: Any,
    user_role: str,
    cells: list[dict[str, Any]],
    **options: Any,
) -> Submission | tuple[Response, int]:
    """``accept_submission`` for callers that name no run: the stored submission or a refusal."""
    result = accept_submission(task, challenge, user_id, user_role, cells, **options)
    return result if isinstance(result, tuple) else result.submission


# ── Submit paths ──
WORKSPACE_PATH = "workspace"
UPLOAD_PATH = "upload"


def submit_paths(task: Task, env: Environment | None, role: str) -> list[str]:
    """How the viewer may submit to the task, whose owner's environment is ``env``: from the
    workspace, by upload, or both.

    Without workspaces everyone uploads. In a workspace round a competitor submits from the
    workspace, and uploads only while the organisers allow the emergency upload.
    """
    from services.environment_service import workspaces_on

    if not workspaces_on(env):
        return [UPLOAD_PATH]
    if role in ("admin", "jury") or task.emergency_upload_enabled:
        return [WORKSPACE_PATH, UPLOAD_PATH]
    return [WORKSPACE_PATH]


def upload_origin(env: Environment | None, role: str) -> str:
    """The origin of an upload: a competitor's in a workspace round is the emergency path."""
    from services.environment_service import workspaces_on

    in_workspace = role == "competitor" and workspaces_on(env)
    return ORIGIN_EMERGENCY_UPLOAD if in_workspace else ORIGIN_UPLOAD


def clear_emergency_upload_without_workspaces(task: Task, actor_id: Any, reason: str) -> None:
    """Turn off, audited, the task's emergency upload when its owner has no workspaces; the
    caller commits."""
    from services.environment_service import environment_for_task, workspaces_on

    if task.emergency_upload_enabled and not workspaces_on(environment_for_task(task)):
        clear_emergency_uploads(task.challenge, {task.stage_id}, actor_id, reason)


def clear_emergency_uploads(
    challenge: Challenge, stage_ids: set[Any], actor_id: Any, reason: str
) -> None:
    """Turn off, audited, the emergency upload of the competition's tasks in the given stages
    (None: the competition without stages), whose environments have no workspaces.

    A switch left on would reopen uploads in a later workspace round with no fresh reason.
    The caller commits.
    """
    from services.audit_service import log_action

    if not stage_ids:
        return
    tasks = Task.query.filter_by(challenge_id=challenge.id, emergency_upload_enabled=True).all()
    for task in tasks:
        if task.stage_id not in stage_ids:
            continue
        task.emergency_upload_enabled = False
        log_action(
            admin_id=actor_id,
            action_type="emergency_upload",
            target_type="task",
            target_id=task.id,
            details={"enabled": False, "challenge_id": str(challenge.id)},
            reason=reason,
        )


# ── Queue positions ──
QUEUE_POSITIONS_KEY = "queue_positions"
QUEUE_POSITIONS_SECONDS = 5


def queue_positions() -> dict[str, int]:
    """Every queued run's place in its queue (1 = next), by submission id.

    One query, cached for a few seconds and computed by one process at a time; it is
    approximate, since staff runs and prefetching workers can move ahead.
    """
    from utils.cache_utils import cache_lock, get_cached, set_cached

    cached = get_cached(QUEUE_POSITIONS_KEY)
    if isinstance(cached, dict):
        return cached
    with cache_lock(f"lock:{QUEUE_POSITIONS_KEY}", ttl=10) as got:
        if not got:
            # Another process is counting; a missing position only shows as unknown
            return {}
        position = func.row_number().over(
            partition_by=Submission.queue_name,
            order_by=(Submission.queue_priority, Submission.created_at, Submission.id),
        )
        rows = db.session.query(Submission.id, position).filter(
            Submission.status == QUEUED, Submission.queue_name.isnot(None)
        )
        positions = {str(submission_id): int(place) for submission_id, place in rows}
        set_cached(QUEUE_POSITIONS_KEY, positions, timeout=QUEUE_POSITIONS_SECONDS)
        return positions


def own_run_fields(
    submission: Submission, task: Task, challenge: Challenge, positions: dict[str, int]
) -> dict[str, Any]:
    """What a competitor's own run adds to its payload: selectable and the queue position."""
    return {
        "selectable": is_selectable(submission, task, challenge),
        "queue_position": positions.get(str(submission.id)),
    }


def my_status(user_id: Any, challenge: Challenge, now: datetime | None = None) -> dict[str, Any]:
    """A competitor's runs left, active runs and queue places, from the same rules as the gate."""
    from services.contest_rules import FINAL_SELECTION_WINDOW, grace_period, scored_runs
    from services.environment_service import task_environments
    from utils.task_visibility import competitor_visible_tasks

    now = now or utcnow()
    tasks = competitor_visible_tasks(challenge, now)
    used = runs_today(user_id, challenge, [task.id for task in tasks], now)
    periods = period_uses(user_id, tasks, now)
    active = active_runs(user_id)
    scored = scored_runs(user_id, tasks, challenge)
    resets_at = iso_z(next_local_midnight_utc(challenge.timezone, now))
    limit = challenge.max_eval_requests
    environments = task_environments(tasks)
    readiness = readiness_by_task(tasks, environments)
    rows = []
    for task in tasks:
        period = periods.get(str(task.id))
        used_today = used[str(task.id)]
        notebook_active = None if task.is_file_mode else active
        block = quota_block(task, challenge, used_today, period, notebook_active, now)
        rows.append(
            {
                "task_id": task.id,
                "runs_used_today": used_today,
                "daily_limit": limit,
                "runs_left_today": max(0, limit - used_today),
                "resets_at": resets_at,
                "period_limit": task.max_submissions_per_period if period else None,
                "period_used": period.used if period else None,
                "period_resets_at": iso_z(period.resets_at) if period else None,
                "can_submit": block is None,
                "blocked": block.to_dict() if block else None,
                "scored_runs": scored[str(task.id)],
                "submit_paths": submit_paths(task, environments[str(task.id)], "competitor"),
                # The readiness gate refuses every submission, so the card says so first
                "ready": not readiness[str(task.id)],
            }
        )
    queued = (
        db.session.query(Submission.id, Submission.task_id)
        .filter(
            Submission.user_id == user_id,
            Submission.challenge_id == challenge.id,
            Submission.status == QUEUED,
            Submission.is_baseline.is_(False),
        )
        .order_by(Submission.created_at)
        .all()
    )
    positions = queue_positions() if queued else {}
    return {
        "server_time": iso_z(now),
        "active_runs": active,
        "max_active_runs": Config.MAX_ACTIVE_RUNS_PER_USER,
        "final_selection_window_seconds": int(FINAL_SELECTION_WINDOW.total_seconds()),
        "grace_seconds": int(grace_period().total_seconds()),
        "tasks": rows,
        "queued": [
            {
                "submission_id": submission_id,
                "task_id": task_id,
                "queue_position": positions.get(str(submission_id)),
            }
            for submission_id, task_id in queued
        ],
    }


def extract_code_from_cells(cells_list: list[Any]) -> list[str]:
    """Extract source code strings from a list of cell dicts (from notebook JSON)."""
    if not cells_list:
        return []
    extracted = []
    for cell in cells_list:
        if isinstance(cell, dict):
            source = cell.get("source", "")
            if isinstance(source, list):
                extracted.append("".join(source))
            else:
                extracted.append(str(source))
        elif isinstance(cell, str):
            extracted.append(cell)
        else:
            extracted.append(str(cell))
    return extracted


def extract_code_from_notebook(filepath: str) -> list[str]:
    """Open a .ipynb file and return all code cell sources as a list of strings."""
    try:
        with open(filepath) as f:
            data = json.load(f)
        code_cells = []
        for cell in data.get("cells", []):
            if cell.get("cell_type") == "code":
                source = cell.get("source", [])
                if isinstance(source, list):
                    code_cells.append("".join(source))
                else:
                    code_cells.append(str(source))
        return code_cells
    except Exception:
        return []


def run_cells(submission: Any) -> list[str]:
    """The cells a notebook run executes, in order: the ticked cells and nothing else."""
    return extract_code_from_cells(safe_json_loads(submission.code_cells or "[]", []))


class RuleViolation(str):
    """A rule refusal: the English message, with a machine ``reason`` and the offending name."""

    reason: str
    detail: str

    def __new__(cls, message: str, reason: str, detail: str) -> RuleViolation:
        violation = super().__new__(cls, message)
        violation.reason = reason
        violation.detail = detail
        return violation


def check_execution_rules(
    task: Task, cells_list: list[dict[str, Any]]
) -> tuple[bool, RuleViolation | None]:
    (
        """Validate competitor code against task rules: """
        """banned magic commands, banned/whitelisted imports."""
    )
    extracted_cells = extract_code_from_cells(cells_list)
    combined_code = "\n".join(extracted_cells)

    # Always-banned dynamic execution bypasses (unconditional — cannot be opted out)
    banned_names = {
        "exec",
        "eval",
        "compile",
        "__import__",
        "importlib",
        "__builtins__",
        "builtins",
    }
    banned_attributes = {
        "exec",
        "__import__",
        "importlib",
        "__builtins__",
        "__globals__",
        "__subclasses__",
        "__code__",
    }
    banned_constants = {
        "exec",
        "eval",
        "compile",
        "__import__",
        "importlib",
        "__builtins__",
        "builtins",
        "__globals__",
        "__subclasses__",
        "__code__",
    }

    def get_violation_message(name: str) -> RuleViolation:
        if name in ("__globals__", "__subclasses__", "__code__"):
            return RuleViolation(
                f"Rule Violation: Access to meta-programming attribute '{name}' is banned.",
                "forbidden_attribute",
                name,
            )
        if name == "__import__":
            message = "Rule Violation: Dynamic imports via __import__() are not allowed."
        elif name in ("exec", "eval", "compile"):
            message = f"Rule Violation: {name}() is not allowed."
        else:
            message = f"Rule Violation: Dynamic execution or import via '{name}' is not allowed."
        return RuleViolation(message, "forbidden_call", name)

    try:
        tree = ast.parse(combined_code)
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id in banned_names:
                return False, get_violation_message(node.id)
            elif isinstance(node, ast.Attribute) and node.attr in banned_attributes:
                return False, get_violation_message(node.attr)
            elif (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and node.value in banned_constants
            ):
                return False, get_violation_message(node.value)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    root_import = alias.name.split(".")[0]
                    if root_import in banned_names:
                        return False, get_violation_message(root_import)
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    root_import = node.module.split(".")[0]
                    if root_import in banned_names:
                        return False, get_violation_message(root_import)
                for alias in node.names:
                    if alias.name in banned_names:
                        return False, get_violation_message(alias.name)
    except SyntaxError:
        # Fallback for code with syntax errors: check if any of
        # the banned names appear as whole words not preceded by a dot

        import re

        for name in banned_names:
            pattern = re.compile(rf"(?<!\.)\b{name}\b")
            if pattern.search(combined_code):
                return False, get_violation_message(name)

    if task.ban_magic_commands:
        import re

        # Remove triple-quoted strings first
        cleaned = re.sub(r'""".*?"""', "", combined_code, flags=re.DOTALL)
        cleaned = re.sub(r"'''.*?'''", "", cleaned, flags=re.DOTALL)
        # Remove single-line strings
        cleaned = re.sub(r'".*?"', "", cleaned)
        cleaned = re.sub(r"'.*?'", "", cleaned)
        # Remove comments
        cleaned = re.sub(r"#.*", "", cleaned)
        for line in cleaned.splitlines():
            stripped = line.strip()
            if stripped.startswith("!") or stripped.startswith("%"):
                return False, RuleViolation(
                    "Rule Violation: Jupyter magic commands ('!' or '%') are banned.",
                    "magic_command",
                    stripped.split()[0],
                )

    if task.banned_imports:
        banned = [lib.strip().lower() for lib in task.banned_imports.split(",") if lib.strip()]
        if banned:
            try:
                tree = ast.parse(combined_code)
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for imp in node.names:
                            root_import = imp.name.split(".")[0].lower()
                            if root_import in banned:
                                return False, RuleViolation(
                                    f"Rule Violation: Import of library '{imp.name}' is banned.",
                                    "banned_import",
                                    imp.name,
                                )
                    elif isinstance(node, ast.ImportFrom) and node.module:
                        root_import = node.module.split(".")[0].lower()
                        if root_import in banned:
                            return False, RuleViolation(
                                f"Rule Violation: Import from library '{node.module}' is banned.",
                                "banned_import",
                                node.module,
                            )
            except SyntaxError as e:
                return False, RuleViolation(
                    "Rule Violation: Code contains syntax errors "
                    "and could not be validated for banned imports.",
                    "syntax_error",
                    f"line {e.lineno}",
                )

    if task.whitelisted_imports:
        whitelisted = [
            lib.strip().lower() for lib in task.whitelisted_imports.split(",") if lib.strip()
        ]
        if whitelisted:
            try:
                tree = ast.parse(combined_code)
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for imp in node.names:
                            root_import = imp.name.split(".")[0].lower()
                            if root_import not in whitelisted:
                                return False, RuleViolation(
                                    f"Rule Violation: Import of library "
                                    f"'{imp.name}' is not allowed by whitelist.",
                                    "import_not_allowed",
                                    imp.name,
                                )
                    elif isinstance(node, ast.ImportFrom) and node.module:
                        root_import = node.module.split(".")[0].lower()
                        if root_import not in whitelisted:
                            return False, RuleViolation(
                                f"Rule Violation: Import from library "
                                f"'{node.module}' is not allowed by whitelist.",
                                "import_not_allowed",
                                node.module,
                            )
            except SyntaxError as e:
                return False, RuleViolation(
                    "Rule Violation: Code contains syntax errors "
                    "and could not be validated for whitelisted imports.",
                    "syntax_error",
                    f"line {e.lineno}",
                )

    return True, None
