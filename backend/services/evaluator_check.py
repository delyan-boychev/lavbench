"""The upload self-test of a custom evaluator: load it, then score a sample of the task."""

from __future__ import annotations

import json
import logging
import os
from typing import TYPE_CHECKING, Any

from config import Config
from models import Submission, Task, db
from services.file_submission import parquet_read_limits, task_file_path
from utils.error_utils import err
from utils.files import BASELINE_SUBMISSION_FILE, LABELS_FILE
from utils.threadpool import run_blocking

# The web process imports this module, so pandas and the evaluation engine load on first use
if TYPE_CHECKING:
    import pandas as pd  # type: ignore[import-untyped]

logger = logging.getLogger(__name__)

# Why a self-test failed, for the translated message (api_reasons.evaluator_*)
_REASONS = {
    "EVALUATOR_INVALID_SCRIPT": "evaluator_invalid_script",
    "EVALUATOR_EXECUTION_FAILED": "evaluator_crashed",
    "EVALUATOR_PROCESS_CRASHED": "evaluator_crashed",
    "EVALUATOR_TIMEOUT": "evaluator_timeout",
    "EVALUATOR_INVALID_OUTPUT": "evaluator_invalid_output",
    "EVALUATOR_METRIC_MISSING": "evaluator_metric_missing",
    "EVALUATOR_PARTICIPANT_ERROR": "evaluator_rejected_sample",
    "EVALUATOR_SANDBOX_UNAVAILABLE": "evaluator_sandbox_unavailable",
    "EVALUATOR_ENV_MISSING": "evaluator_env_missing",
}


def custom_option_sets(metrics_cfg: Any) -> dict[str, list[str]]:
    """The custom metrics of a configuration, grouped by their options (one run each)."""
    from services.evaluation import AVAILABLE_METRICS

    groups: dict[str, list[str]] = {}
    if not isinstance(metrics_cfg, dict):
        return groups
    for name, cfg in metrics_cfg.items():
        clean = name.lower().strip()
        if name.startswith("_") or clean in AVAILABLE_METRICS:
            continue
        options = cfg.get("options", {}) if isinstance(cfg, dict) else {}
        groups.setdefault(json.dumps(options, sort_keys=True, default=str), []).append(clean)
    return groups


def _sample_path(task: Task) -> str | None:
    """A Parquet the evaluator must score: the file baseline, or the last notebook baseline's."""
    if task.is_file_mode:
        return task_file_path(task, BASELINE_SUBMISSION_FILE)
    run = (
        Submission.query.filter(
            Submission.task_id == task.id,
            Submission.is_baseline.is_(True),
            Submission.artifact_path.isnot(None),
        )
        .order_by(Submission.id.desc())
        .first()
    )
    path = run.artifact_path if run is not None else None
    return path if path and os.path.isfile(path) else None


def sample_paths(task: Task | None) -> tuple[str, str] | None:
    """The task's labels and a Parquet to score against them, when it has both."""
    if task is None:
        return None
    labels_path = task_file_path(task, LABELS_FILE)
    sample_path = _sample_path(task)
    if labels_path is None or sample_path is None:
        return None
    return labels_path, sample_path


def read_sample(paths: tuple[str, str] | None) -> tuple[pd.DataFrame, pd.DataFrame] | None:
    """Up to EVALUATOR_SELF_TEST_ROWS labels and their predictions."""
    from services.evaluation import read_parquet_bounded, validate_evaluation_frames

    if paths is None:
        return None
    labels_path, sample_path = paths
    limits = parquet_read_limits()
    try:
        df_sub, df_labels = validate_evaluation_frames(
            read_parquet_bounded(sample_path, **limits), read_parquet_bounded(labels_path, **limits)
        )
    except Exception as exc:
        # The baseline's own check reports a broken sample; the load test still runs
        logger.info("No self-test sample in %s: %s", sample_path, exc)
        return None
    column = "query_id" if "query_id" in df_labels.columns else "id"
    keep = df_labels[column].drop_duplicates().head(Config.EVALUATOR_SELF_TEST_ROWS)
    return (
        df_sub[df_sub[column].isin(keep)].reset_index(drop=True),
        df_labels[df_labels[column].isin(keep)].reset_index(drop=True),
    )


def self_test_problem(
    code: str, sample: tuple[pd.DataFrame, pd.DataFrame] | None, metrics_cfg: Any
) -> tuple[str, str, str] | None:
    """Why the evaluator fails its self-test, as (reason, English message, cause), or None.

    It always loads the evaluator in the scoring sandbox; given a sample (read_sample) it
    also scores it with every option set of the configured custom metrics.
    """
    from services.evaluation import EvaluationError
    from services.evaluation.custom_evaluator import run_custom_evaluator_splits

    limit = Config.EVALUATOR_SELF_TEST_TIME_LIMIT_SECONDS
    try:
        run_custom_evaluator_splits(code, [], {}, time_limit=limit)
        if sample is None:
            return None
        groups = custom_option_sets(metrics_cfg) or {"{}": []}
        for options, names in groups.items():
            result = run_custom_evaluator_splits(
                code, [sample], json.loads(options), time_limit=limit
            )[0]
            missing = ", ".join(sorted(name for name in names if name not in result))
            if missing:
                raise EvaluationError(
                    "EVALUATOR_METRIC_MISSING", f"The evaluator did not return {missing}.", missing
                )
    except EvaluationError as exc:
        return _REASONS.get(exc.code, "evaluator_crashed"), str(exc), exc.detail
    return None


def self_test_refusal(code: str, task: Task | None, metrics_cfg: Any) -> Any:
    """The 422 that refuses an evaluator failing its self-test; call with no transaction open."""
    paths = sample_paths(task)
    # The self-test may take a minute; no transaction stays open meanwhile
    db.session.commit()
    sample = run_blocking(read_sample, paths)
    # Not in the threadpool: gevent waits for a child process only on the hub's thread
    problem = self_test_problem(code, sample, metrics_cfg)
    if problem is None:
        return None
    reason, message, cause = problem
    return err(
        "ERR_EVALUATOR_SELF_TEST_FAILED",
        422,
        message=f"The evaluator failed its self-test: {message}",
        reason=reason,
        detail=cause or message,
        limit=Config.EVALUATOR_SELF_TEST_TIME_LIMIT_SECONDS,
        field="evaluator_script",
    )
