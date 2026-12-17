"""The score step of every submission: built-in metrics and the custom evaluator, on the server.

File submissions come here straight from the upload, and their content is checked here first;
notebook submissions come here once their run's Parquet is stored with the submission. Labels
never leave the server.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import math
import os
import re
import shutil
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from typing import IO, TYPE_CHECKING, Any

from celery.exceptions import SoftTimeLimitExceeded  # type: ignore[import-untyped]
from redis.exceptions import RedisError
from sqlalchemy.exc import OperationalError

from config import Config
from models import Submission, Task, db, metric_direction_from_config
from models.submission import ORIGIN_WORKSPACE, submission_files_dir
from services.environment_package import SUBMISSION_PARQUET
from services.file_submission import (
    CheckFailedError,
    check_parquet,
    incoming_dir,
    labels_sha256,
    parquet_read_limits,
    parquet_rules,
    prepared_record,
    read_notebook,
    split_ranks_path,
    task_file_path,
)
from services.submission_status import (
    ACTIVE_STATUSES,
    COMPLETED,
    EVALUATING,
    EVALUATOR_ERROR,
    FAILED,
    INFRA_FAILURE,
    INVALID_FILE,
    NOT_PREPARED,
    QUEUED,
    REFUSED,
    RUNNING,
    SCORING_ERROR,
    transition,
)
from utils.cache_utils import (
    SCORE_QUEUE,
    LockUnavailableError,
    count_score_resend,
    mark_attempt_ended,
    mark_leaderboard_dirty,
    record_attempt_claimed,
    score_resends,
)
from utils.dates import utcnow
from utils.error_utils import format_size
from utils.files import LABELS_FILE, copy_with_digest, file_sha256
from utils.ipynb import preview_cells
from utils.json_utils import compact_json, safe_json_loads
from utils.metadata import scoring_time_budget
from utils.split_key import derive_task_split_key
from utils.sse_utils import clear_submission_logs, publish_queue_update, publish_submission_status

if TYPE_CHECKING:
    import pandas as pd  # type: ignore[import-untyped]

    from services.evaluation.split import PreparedLabels

logger = logging.getLogger(__name__)

_ATTEMPT_RE = re.compile(r"^[a-z]+_(\d{16})_")
# Re-sends of a lost score job before the run fails as a platform failure
MAX_SCORE_RESENDS = 2
# Prepared labels kept per scoring process, keyed by their sha256 and the task's split key, so a
# burst re-reads none. Six processes share SCORE_WORKER_MEMORY (6g); each needs about 240 MiB for
# its imports and 350 MiB to score a 1M-row file, which leaves this much for the labels
_LABELS_CACHE_BYTES = 256 * 2**20

# Evaluator failures that are the evaluator's fault, never the student's
_EVALUATOR_FAULTS = frozenset(
    {
        "EVALUATOR_TIMEOUT",
        "EVALUATOR_INVALID_SCRIPT",
        "EVALUATOR_INVALID_OUTPUT",
        "EVALUATOR_EXECUTION_FAILED",
        "EVALUATOR_PROCESS_CRASHED",
        "EVALUATOR_METRIC_MISSING",
    }
)
# Failures of the platform itself: the environment or the sandbox is missing
_PLATFORM_FAULTS = frozenset({"EVALUATOR_ENV_MISSING", "EVALUATOR_SANDBOX_UNAVAILABLE"})


def new_attempt_id(kind: str, submission_id: Any) -> str:
    """A unique attempt id that also records when it was sent."""
    return f"{kind}_{int(utcnow().timestamp() * 1000):016d}_{submission_id}"


def attempt_sent_at(attempt_id: str | None) -> datetime | None:
    """When an attempt was sent, as the naive UTC time ``new_attempt_id`` read."""
    match = _ATTEMPT_RE.match(attempt_id or "")
    # The inverse of utcnow().timestamp(), so the round trip keeps the naive UTC time
    return datetime.fromtimestamp(int(match.group(1)) / 1000) if match else None


def score_time_limits(task: Task | None) -> tuple[int, int]:
    """The Celery soft and hard limits of one score job of *task*."""
    budget = scoring_time_budget(task) if task is not None else 0
    soft = max(Config.SCORE_SOFT_TIME_LIMIT, budget)
    return soft, soft + max(60, Config.SCORE_TIME_LIMIT - Config.SCORE_SOFT_TIME_LIMIT)


def send_score_job(submission: Submission) -> str | None:
    """Queue the score job of a submission whose attempt id is set; returns why it failed."""
    from tasks import score_submission

    attempt_id = submission.celery_task_id
    soft, hard = score_time_limits(submission.task)
    try:
        score_submission.apply_async(
            args=[str(submission.id)],
            queue=SCORE_QUEUE,
            priority=submission.queue_priority or 0,
            task_id=attempt_id,
            soft_time_limit=soft,
            time_limit=hard,
        )
    except Exception as e:
        logger.exception("Could not queue the score job of submission %s", submission.id)
        return str(e)
    return None


def resend_score_job(submission_id: Any, attempt_id: str | None, status: str, why: str) -> bool:
    """Send a lost score job again under a new attempt, MAX_SCORE_RESENDS times.

    Scoring is deterministic and the file stays on the server, so the run is scored again
    instead of failing. False when it has no stored file, used its re-sends, moved on or
    Redis cannot count them; the caller then ends the run.
    """
    submission = db.session.get(Submission, submission_id)
    path = submission.artifact_path if submission is not None else None
    if not path or not os.path.isfile(path):
        return False
    try:
        if score_resends(submission_id) >= MAX_SCORE_RESENDS:
            return False
    except (LockUnavailableError, RedisError) as e:
        logger.warning("Could not read the re-sends of submission %s: %s", submission_id, e)
        return False
    new_attempt = new_attempt_id("score", submission_id)
    if not transition(
        submission_id,
        status,
        from_statuses=(status,),
        attempt_id=attempt_id,
        fields={"celery_task_id": new_attempt},
    ):
        db.session.rollback()
        return False
    submission = _row(submission_id)
    submission.logs = _with_line(submission.logs, f"[WATCHDOG] Scoring sent again: {why}.")
    db.session.commit()
    count_score_resend(submission_id)
    mark_attempt_ended(attempt_id)
    problem = send_score_job(submission)
    if problem is not None:
        end_as_platform_failure(
            submission_id, new_attempt, f"The scoring queue is unavailable: {problem}"
        )
    return True


def accept_executed_output(
    submission_id: Any,
    attempt_id: str | None,
    path: str,
    sha256: str,
    size: int,
) -> bool:
    """Keep the Parquet a notebook run produced and queue its score job.

    *path* must be on the upload volume; it is moved, never copied. Returns False when
    the run is no longer this attempt's (any attempt when None), and then removes the file.
    """
    target_dir = submission_files_dir(submission_id)
    os.makedirs(target_dir, exist_ok=True)
    target = os.path.join(target_dir, SUBMISSION_PARQUET)
    score_attempt = new_attempt_id("score", submission_id)
    fields: dict[str, Any] = {
        "artifact_path": target,
        "artifact_sha256": sha256,
        "artifact_size": size,
        "celery_task_id": score_attempt,
        "queue_name": SCORE_QUEUE,
    }
    if not transition(
        submission_id,
        RUNNING,
        from_statuses=(RUNNING,),
        detailed_status=EVALUATING,
        attempt_id=attempt_id,
        fields=fields,
    ):
        db.session.rollback()
        with contextlib.suppress(OSError):
            os.remove(path)
        return False
    os.replace(path, target)
    submission = _row(submission_id)
    db.session.commit()
    # The execute attempt is over; its worker's leases and sandbox go with it
    mark_attempt_ended(attempt_id)
    problem = send_score_job(submission)
    if problem is not None:
        end_as_platform_failure(
            submission_id, score_attempt, f"The scoring queue is unavailable: {problem}"
        )
    _publish(submission)
    return True


def receive_output(
    submission_id: Any,
    attempt_id: str | None,
    source: IO[bytes],
    expected: tuple[int, str],
) -> bool | None:
    """Copy a run's Parquet onto the upload volume and accept it (accept_executed_output).

    None when the copy exceeded MAX_PARQUET_FILE_BYTES or does not match *expected*
    (size, sha256); otherwise whether this attempt still owned the run. Raises OSError when
    the upload volume cannot take the file.
    """
    directory = incoming_dir()
    try:
        path = os.path.join(directory, SUBMISSION_PARQUET)
        try:
            with open(path, "wb") as target:
                size, sha256 = copy_with_digest(source, target, Config.MAX_PARQUET_FILE_BYTES)
        except ValueError:
            logger.warning("The output of submission %s exceeds the Parquet limit", submission_id)
            return None
        if expected != (size, sha256):
            return None
        return accept_executed_output(submission_id, attempt_id, path, sha256, size)
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def end_as_platform_failure(submission_id: Any, attempt_id: str | None, message: str) -> bool:
    """End an active run as ``failed_infra``, which never counts toward a quota."""
    if not transition(
        submission_id,
        FAILED,
        from_statuses=ACTIVE_STATUSES,
        detailed_status=INFRA_FAILURE,
        attempt_id=attempt_id,
    ):
        db.session.rollback()
        return False
    submission = _row(submission_id)
    submission.logs = _with_line(submission.logs, message)
    db.session.commit()
    settle_ended(submission)
    return True


def end_as_too_large(submission_id: Any, attempt_id: str | None) -> bool:
    """End a run whose produced Parquet exceeds MAX_PARQUET_FILE_BYTES; it counts."""
    if not transition(
        submission_id,
        FAILED,
        from_statuses=(RUNNING,),
        detailed_status=FAILED,
        attempt_id=attempt_id,
        fields={"failure_code": "invalid_output"},
    ):
        db.session.rollback()
        return False
    submission = _row(submission_id)
    limit = format_size(Config.MAX_PARQUET_FILE_BYTES)
    submission.logs = _with_line(
        submission.logs, f"Error: The produced submission.parquet is larger than {limit}."
    )
    db.session.commit()
    settle_ended(submission)
    return True


# ── The score step ──
@dataclass
class ScoreOutcome:
    """What one score step ended with, written in one transition."""

    status: str
    detailed_status: str
    lines: list[str] = field(default_factory=list)
    fields: dict[str, Any] = field(default_factory=dict)
    # A refusal's machine reason and the values its translated text fills in
    refusal: dict[str, Any] | None = None


class _InvalidSubmissionError(Exception):
    """The submitted Parquet cannot be scored; the student's run counts."""

    def __init__(self, message: str, code: str = "invalid_output") -> None:
        super().__init__(message)
        self.code = code


class _PlatformFailureError(Exception):
    """Scoring could not run on the server; the run does not count."""


class _RefusedError(Exception):
    """A file task's files failed a content check before scoring; the run does not count."""

    def __init__(self, message: str, code: str, fields: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.fields = fields or {}


# The web process imports this module too, so pandas loads only when a score step runs
_labels_cache: OrderedDict[tuple[str, str], tuple[PreparedLabels, int]] = OrderedDict()


def _prepared_labels(path: str, sha256: str | None, split_key: str) -> PreparedLabels:
    from services.evaluation import prepare_labels, read_parquet_bounded

    key = (sha256 or f"{path}:{os.path.getmtime(path)}", split_key)
    cached = _labels_cache.get(key)
    if cached is not None:
        _labels_cache.move_to_end(key)
        return cached[0]
    frame = read_parquet_bounded(path, **parquet_read_limits())
    ranks_path = split_ranks_path(sha256 or file_sha256(path), split_key)
    labels = prepare_labels(frame, split_key, ranks_path)
    _labels_cache[key] = (labels, labels.nbytes())
    # The newest entry stays even when it alone is over the budget
    while len(_labels_cache) > 1 and (
        sum(size for _, size in _labels_cache.values()) > _LABELS_CACHE_BYTES
    ):
        _labels_cache.popitem(last=False)
    return labels


def _metrics_config(task: Task) -> dict[str, Any] | None:
    metrics = task.metrics_config
    if isinstance(metrics, str):
        metrics = safe_json_loads(metrics, None)
    if not isinstance(metrics, dict):
        return None
    # Keys such as _columns describe the task; they are not metrics
    return {name: cfg for name, cfg in metrics.items() if not name.startswith("_")}


def evaluator_sha256(code: str | None) -> str | None:
    """The sha256 of a custom evaluator's source, recorded on every score it produced."""
    return hashlib.sha256(code.encode("utf-8")).hexdigest() if code else None


def _check_executed_output(task: Task, path: str) -> None:
    """A notebook's Parquet gets the check file submissions get; its failure counts."""
    try:
        problem = check_parquet(path, parquet_rules(task))
    except CheckFailedError as exc:
        raise _PlatformFailureError("The produced file could not be checked.") from exc
    if problem is not None:
        detail = problem[0]
        raise _InvalidSubmissionError(f"The produced submission.parquet cannot be scored: {detail}")


def _checked_cells(submission: Submission, task: Task) -> list[dict[str, Any]]:
    """Check a file task's notebook, its Run and submit record and its Parquet; returns the
    notebook's code cells. A failure is the student's file, refused without using a run."""
    notebook_path = submission.notebook_path
    if not notebook_path or not os.path.isfile(notebook_path):
        raise _PlatformFailureError("The submitted notebook is missing on the server.")
    problem, notebook = read_notebook(notebook_path)
    if notebook is None:
        reason = {"reason": "invalid_notebook"}
        raise _RefusedError(f"The notebook cannot be read: {problem}", INVALID_FILE, reason)
    cells = preview_cells(notebook)
    if not cells:
        reason = {"reason": "no_code_cells"}
        raise _RefusedError("The notebook has no code cells.", INVALID_FILE, reason)
    if submission.origin == ORIGIN_WORKSPACE:
        prepared = prepared_record(notebook)
        if prepared is None or (prepared.run_id, prepared.parquet_sha256) != (
            submission.workspace_run_id,
            submission.artifact_sha256,
        ):
            raise _RefusedError(
                "The notebook does not record Run and submit preparing this file.", NOT_PREPARED
            )
    try:
        checked = check_parquet(str(submission.artifact_path), parquet_rules(task))
    except CheckFailedError as exc:
        raise _PlatformFailureError("The submitted file could not be checked.") from exc
    if checked is not None:
        detail, fields = checked
        raise _RefusedError(f"The submission file cannot be scored: {detail}", INVALID_FILE, fields)
    return cells


def score_frames(
    task: Task, df_sub: pd.DataFrame, labels: PreparedLabels
) -> tuple[dict[str, Any], dict[str, Any], float | None, float | None, bool]:
    """Split, score both halves and weigh them: (public, private, scores, evaluator ran)."""
    from services.evaluation import evaluate_splits, split_evaluation_frames

    metrics_cfg = _metrics_config(task)
    sub_pub, labels_pub, sub_priv, labels_priv = split_evaluation_frames(
        df_sub, labels, task.public_eval_percentage
    )
    splits = [(sub_pub, labels_pub), (sub_priv, labels_priv)]
    scored = [index for index, split in enumerate(splits) if len(split[1]) > 0]
    results, custom_ran = evaluate_splits(
        [splits[index] for index in scored], metrics_cfg, task.custom_eval_code or None
    )
    by_split = dict(zip(scored, results, strict=True))
    m_pub, m_priv = by_split.get(0, {}), by_split.get(1, {})
    public = calculate_weighted_score(m_pub, metrics_cfg) if len(labels_pub) else None
    private = calculate_weighted_score(m_priv, metrics_cfg) if len(labels_priv) else None
    return m_pub, m_priv, public, private, custom_ran


def _score(submission: Submission, task: Task) -> ScoreOutcome:
    from services.evaluation import evaluator_env_sha256, read_parquet_bounded
    from services.evaluation.validation import validate_parquet_schema

    path = submission.artifact_path
    if not path or not os.path.isfile(path):
        raise _PlatformFailureError("The submitted file is missing on the server.")
    labels_path = task_file_path(task, LABELS_FILE)
    if labels_path is None:
        raise _PlatformFailureError("The task's labels.parquet is missing on the server.")
    if not task.is_file_mode:
        _check_executed_output(task, path)
    elif not submission.is_baseline:
        # Kept for the jury and the receipt; the hidden baseline has no notebook
        submission.code_cells = compact_json(_checked_cells(submission, task))
        db.session.commit()
    started = time.monotonic()
    df_sub = read_parquet_bounded(path, **parquet_read_limits())
    valid, problem = validate_parquet_schema(df_sub, is_submission=True)
    if not valid:
        raise _InvalidSubmissionError(f"Submission schema validation failed: {problem}")
    split_key = derive_task_split_key(Config.EVALUATION_SPLIT_SECRET, task.id)
    try:
        labels = _prepared_labels(labels_path, labels_sha256(task.files), split_key)
    except Exception as exc:
        logger.exception("Labels of task %s could not be read", task.id)
        raise _PlatformFailureError("The task's labels.parquet could not be read.") from exc
    m_pub, m_priv, public, private, custom_ran = score_frames(task, df_sub, labels)
    fields: dict[str, Any] = {
        "public_score": public,
        "final_weighted_score_public": public,
        "private_score": private,
        "final_weighted_score_private": private,
        "metrics_payload_public": m_pub,
        "metrics_payload_private": m_priv,
        "evaluation_time_ms": int((time.monotonic() - started) * 1000),
    }
    if custom_ran:
        # Which evaluator and which fixed environment produced this score
        fields["evaluator_sha256"] = evaluator_sha256(task.custom_eval_code)
        fields["evaluator_env_sha256"] = evaluator_env_sha256()
    return ScoreOutcome(COMPLETED, COMPLETED, ["Evaluation completed successfully."], fields)


def classify(exc: Exception) -> ScoreOutcome:
    """Who a scoring failure belongs to: the submission, the evaluator or the platform."""
    from services.evaluation import EvaluationError

    if isinstance(exc, _InvalidSubmissionError):
        return ScoreOutcome(FAILED, FAILED, [f"Error: {exc}"], {"failure_code": exc.code})
    if isinstance(exc, _RefusedError):
        return ScoreOutcome(
            FAILED,
            REFUSED,
            [
                f"Error: {exc}",
                "The file was refused before scoring and does not count toward your "
                "submission limit.",
            ],
            {"failure_code": exc.code},
            refusal=exc.fields or None,
        )
    if isinstance(exc, _PlatformFailureError):
        return _platform_outcome(str(exc))
    if isinstance(exc, EvaluationError):
        if exc.code in _PLATFORM_FAULTS:
            logger.error("Scoring environment problem (%s): %s", exc.code, exc)
            return _platform_outcome("The scoring environment is not available.")
        if exc.code in _EVALUATOR_FAULTS:
            # Its output may quote labels, so only ParticipantVisibleError text reaches students
            logger.warning("Custom evaluator failed (%s): %s", exc.code, exc)
            return ScoreOutcome(
                FAILED,
                INFRA_FAILURE,
                [
                    f"Error: The task's evaluator failed ({exc.code}).",
                    "This is not a problem with your submission and it does not count "
                    "toward your submission limit.",
                ],
                {"failure_code": EVALUATOR_ERROR},
            )
        code = "metric_missing" if exc.code == "EVALUATION_METRIC_FAILED" else "invalid_output"
        return ScoreOutcome(
            FAILED, FAILED, [f"Evaluation failed ({exc.code}): {exc}"], {"failure_code": code}
        )
    # The check already passed the file, so any other error is the platform's
    return _platform_outcome("The platform could not score this submission.", SCORING_ERROR)


def _platform_outcome(message: str, code: str | None = None) -> ScoreOutcome:
    return ScoreOutcome(
        FAILED,
        INFRA_FAILURE,
        [
            f"Error: {message}",
            "This run was not scored. This is a platform problem and does not count "
            "toward your submission limit.",
        ],
        {"failure_code": code},
    )


def run_score_step(submission_id: Any, attempt_id: str) -> str:
    """Score one submission for its current attempt; a stale or ended attempt changes nothing."""
    if not transition(
        submission_id,
        RUNNING,
        from_statuses=(QUEUED, RUNNING),
        detailed_status=EVALUATING,
        attempt_id=attempt_id,
    ):
        db.session.rollback()
        return "stale"
    db.session.commit()
    record_attempt_claimed(attempt_id)
    submission = _row(submission_id)
    _publish(submission)
    task = db.session.get(Task, submission.task_id) if submission.task_id else None
    lines = [f"--- Scoring on the server at {utcnow()} ---"]
    try:
        if task is None:
            raise _PlatformFailureError("The task of this submission no longer exists.")
        outcome = _score(submission, task)
    except (SoftTimeLimitExceeded, OperationalError):
        # The score task ends a timeout and retries a database outage; neither is a verdict
        raise
    except Exception as exc:
        from services.evaluation import EvaluationError

        expected = (_InvalidSubmissionError, _PlatformFailureError, _RefusedError, EvaluationError)
        if not isinstance(exc, expected):
            logger.exception("Scoring of submission %s failed", submission_id)
        db.session.rollback()
        outcome = classify(exc)
    fields = outcome.fields
    if outcome.refusal is not None:
        fields = {
            **fields,
            "workspace_meta": {**(submission.workspace_meta or {}), "refusal": outcome.refusal},
        }
    applied = transition(
        submission_id,
        outcome.status,
        from_statuses=(RUNNING,),
        detailed_status=outcome.detailed_status,
        attempt_id=attempt_id,
        fields=fields,
    )
    if not applied:
        db.session.rollback()
        return "stale"
    submission = _row(submission_id)
    submission.logs = _with_line(submission.logs, "\n".join([*lines, *outcome.lines]))
    db.session.commit()
    settle_ended(submission)
    return outcome.status


def _row(submission_id: Any) -> Submission:
    """The row a transition just changed, which therefore exists."""
    submission = db.session.get(Submission, submission_id)
    if submission is None:
        raise LookupError(f"Submission {submission_id} no longer exists")
    return submission


def _with_line(logs: str | None, line: str) -> str:
    return f"{logs}\n{line}" if logs else line


def _publish(submission: Submission) -> None:
    try:
        publish_queue_update()
    except Exception:
        logger.warning("Could not publish the queue update of %s", submission.id)


def settle_ended(submission: Submission) -> None:
    """Signal an ended run: its baseline outcome, the leaderboard and the live views."""
    from services.baseline_service import apply_baseline_outcome

    mark_attempt_ended(submission.celery_task_id)
    try:
        apply_baseline_outcome(submission)
    except Exception:
        db.session.rollback()
        logger.exception("Could not settle baseline %s", submission.id)
    try:
        mark_leaderboard_dirty(submission.challenge_id)
        publish_submission_status(submission.id, submission.status)
        clear_submission_logs(submission.id)
    except Exception:
        logger.warning("Could not signal the end of submission %s", submission.id)
    _publish(submission)


def calculate_weighted_score(metrics_payload: dict[str, Any], metrics_cfg: Any) -> float:
    """Normalise each configured metric so higher is better and take their weighted mean."""
    from services.evaluation import EvaluationError

    if not metrics_cfg:
        if metrics_payload:
            m_name = next(iter(metrics_payload.keys()))
            val = metrics_payload[m_name]
            if val is None:
                raise EvaluationError(
                    "EVALUATION_METRIC_FAILED",
                    f"Metric {m_name!r} did not produce a score.",
                )
            if math.isnan(val) or math.isinf(val):
                raise EvaluationError(
                    "EVALUATION_METRIC_FAILED",
                    f"Metric {m_name!r} produced a non-finite score.",
                )
            if metric_direction_from_config(m_name, None):
                if m_name.lower().strip() == "brier_score":
                    return float(1.0 - val)
                return 1.0 / (1.0 + val) if val != -1.0 else 0.0
            return float(val)
        return 0.0

    configured = list(metrics_cfg.items())
    missing = [name for name, _cfg in configured if metrics_payload.get(name) is None]
    if missing:
        raise EvaluationError(
            "EVALUATION_METRIC_FAILED",
            "Required metric(s) did not produce scores: " + ", ".join(sorted(missing)),
        )

    total_weight = sum(float(cfg.get("weight", 1.0)) for _, cfg in configured)
    if total_weight == 0:
        return 0.0

    weighted_sum = 0.0
    for m_name, cfg in configured:
        val = metrics_payload[m_name]
        if math.isnan(val) or math.isinf(val):
            raise EvaluationError(
                "EVALUATION_METRIC_FAILED",
                f"Metric {m_name!r} produced a non-finite score.",
            )
        if metric_direction_from_config(m_name, cfg):
            if m_name.lower().strip() == "brier_score":
                norm_val = 1.0 - val
            else:
                norm_val = 1.0 / (1.0 + val) if val != -1.0 else 0.0
        else:
            norm_val = val
        if math.isnan(norm_val) or math.isinf(norm_val):
            raise EvaluationError(
                "EVALUATION_METRIC_FAILED",
                f"Metric {m_name!r} could not be normalized safely.",
            )
        weight = float(cfg.get("weight", 1.0))
        weighted_sum += norm_val * weight
    return weighted_sum / total_weight
