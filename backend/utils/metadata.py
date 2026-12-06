"""Submission metadata builders."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from config import Config
from utils.files import task_file_visibility

if TYPE_CHECKING:
    from services.notebook_mode import ExecutionEnvironment

# Reading the predictions and the labels and the built-in metrics, in either mode
SCORING_BASE_SECONDS = 120
# Collecting a notebook run's Parquet and handing it to the server
HANDOFF_SECONDS = 120
# Fetching and extracting a Hugging Face ZIP: a base plus two passes at a pessimistic rate
HF_PREP_BASE_SECONDS = 60
HF_PREP_BYTES_PER_SECOND = 20 * 1024 * 1024


def hf_prep_seconds(zip_size: int | None) -> int:
    """Extra seconds a run may spend on its HF ZIP: 60 + 2 * size / (20 MiB/s)."""
    if not zip_size:
        return 0
    return HF_PREP_BASE_SECONDS + math.ceil(2 * int(zip_size) / HF_PREP_BYTES_PER_SECOND)


def run_hf_zip(task: Any) -> str | None:
    """The HF ZIP a run of *task* mounts: notebook runs only."""
    if task.is_file_mode:
        return None
    sha256: str | None = task.hf_zip_sha256
    return sha256


def scoring_time_budget(task: Any) -> int:
    """Seconds the score step may take: a base plus one evaluator run per option set."""
    from services.evaluator_check import custom_option_sets
    from utils.json_utils import safe_json_loads

    if not task.custom_eval_code:
        return SCORING_BASE_SECONDS
    metrics = task.metrics_config
    if isinstance(metrics, str):
        metrics = safe_json_loads(metrics, {})
    runs = len(custom_option_sets(metrics))
    return SCORING_BASE_SECONDS + runs * Config.CUSTOM_EVALUATOR_TIME_LIMIT_SECONDS


def resolved_time_limit(task: Any, challenge: Any) -> int:
    """A run's time limit in seconds: the task's, else the competition's, else the default."""
    if task.time_limit_sec is not None:
        return int(task.time_limit_sec)
    if challenge.time_limit_sec is not None:
        return int(challenge.time_limit_sec)
    return Config.DEFAULT_TIME_LIMIT_SEC


def build_submission_metadata(
    task: Any,
    challenge: Any,
    submission: Any,
    task_files_list: list[dict[str, Any]],
    execution: ExecutionEnvironment | None,
    main_server_url: str | None = None,
) -> dict[str, Any]:
    time_limit = resolved_time_limit(task, challenge)
    # The watchdog and the runner read only this snapshot, so a mid-run edit changes neither
    submission.time_limit_snapshot = time_limit
    hf_sha256 = run_hf_zip(task)
    submission.hf_zip_sha256 = hf_sha256
    # The image the run executes in, recorded so a later rebuild never changes what it used
    submission.environment_digest = execution.image if execution else None
    # What a worker needs to run the notebook: never labels, the evaluator or how to score
    return {
        "submission_id": submission.id,
        "attempt_id": submission.celery_task_id,
        "task_id": task.id,
        "challenge_id": challenge.id,
        "evaluation_mode": task.evaluation_mode,
        "time_limit": time_limit,
        **(execution.metadata() if execution else {}),
        # The user's code is not embedded: the worker fetches it with a signed request
        "hf_zip_sha256": hf_sha256,
        "hf_zip_size": task.hf_zip_size if hf_sha256 else None,
        "hf_unpacked_bytes": task.hf_unpacked_bytes if hf_sha256 else None,
        # Hidden files (labels, the baseline submission) never reach a worker
        "task_files": [f for f in task_files_list if task_file_visibility(f) == "public"],
        "main_server_url": (main_server_url or Config.MAIN_SERVER_URL),
    }
