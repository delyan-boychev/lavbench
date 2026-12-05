"""Celery task for executing competitor submissions in Docker sandboxes."""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from typing import Any

from celery.signals import worker_ready, worker_shutdown

from config import Config
from services.submission_status import (
    ACTIVE_STATUSES,
    BUILDING_ENV,
    COMPLETED,
    EVALUATING,
    FAILED,
    INFRA_FAILURE,
    QUEUED,
    RUNNING,
    RUNNING_INFERENCE,
    TERMINAL_STATUSES,
    predecessors,
    transition,
)
from utils.cache_utils import (
    EVALUATION_PRIORITY_STEPS,
    get_coordination_client,
    redis_time,
    submission_fallback_key,
    worker_problem_key,
    worker_spec_key,
)
from utils.dates import utcnow
from utils.files import task_file_visibility
from utils.metadata import SCORING_BASE_SECONDS
from utils.version import BUILD_VERSION
from utils.worker_auth import (
    WorkerCapabilityClaimError,
    fetch_submission_capabilities,
)
from utils.worker_utils import (
    DOWNLOAD_TEMP_PREFIX,
    HfCacheError,
    MockModel,
    SandboxStartError,
    StreamingLogList,
    ensure_hf_cache,
    hf_sandbox_mounts,
    joined_log,
    report_status_to_server,
    run_sandbox,
    sync_labels_parquet_to_cache,
    sync_task_files_to_assets_cache,
    use_worker_server_url,
)

from .docker_utils import _get_client, check_docker_available
from .image_builder import DEFAULT_BASE_IMAGE

logger = logging.getLogger(__name__)


def snapshot_asset_cache(assets_dir: str, data_dir: str) -> None:
    """Copy the cached task files into a run's data dir, skipping partial downloads."""
    if not os.path.isdir(assets_dir):
        return
    for entry in os.listdir(assets_dir):
        src = os.path.join(assets_dir, entry)
        if os.path.isfile(src) and not entry.startswith(DOWNLOAD_TEMP_PREFIX):
            shutil.copy2(src, os.path.join(data_dir, entry))


# In-memory copy of the worker spec; the heartbeat rewrites the Redis key from it,
# which also recreates the key after a Redis restart without re-running nvidia-smi
_cached_worker_spec: dict[str, Any] | None = None
_cached_worker_name: str | None = None

# Long enough to ride out a Redis hiccup, short enough that a dead worker's entry
# disappears within a day; whether a worker is online is decided by ``last_seen``
WORKER_SPEC_TTL_SECONDS = 86400
_heartbeat_consumer: Any = None
_heartbeat_thread: threading.Thread | None = None
WORKER_PROBLEM_TTL_SECONDS = 3600
# The cause of a platform failure in the run this child process is executing, noted where
# it is known and recorded when the run ends
_pending_problem: str | None = None

_WORKER_HOSTNAME = socket.gethostname()
GPU_LOCK_TTL = 2700  # 45 minutes — longer than max task timeout
# Competitors see this line only; the cause goes to the worker log
HF_FAILED_LINE = (
    "Error: The task's Hugging Face data could not be prepared. This is a platform problem, "
    "so the run does not count."
)
SANDBOX_FAILED_LINE = (
    "Error: The platform could not start the sandbox, so your code did not run. This is a "
    "platform problem, so the run does not count. Submit again."
)


def _report_runtime_sync_failure(
    task_id: int | str, metadata: dict[str, Any] | None, problem_codes: list[str]
) -> None:
    """Arm task problem codes when a runtime asset/labels sync fails (worker mode).

    Mirrors the build-time reporting in ``image_builder`` so a broken task
    becomes "not ready" (403) instead of silently failing every submission.
    No-op in local (non-worker) runs, which have no server to report to.
    """
    _note_problem("sync")
    if not metadata or not metadata.get("main_server_url"):
        return
    from .image_builder import _report_build_error

    _report_build_error(
        str(task_id),
        "Task resource synchronization failed; submissions are blocked until the task is fixed.",
        str(metadata.get("main_server_url", "")),
        metadata,
        problem_codes=problem_codes,
    )


def _write_worker_spec(r: Any, worker_name: str, spec: dict[str, Any]) -> dict[str, Any]:
    """Store a copy of the spec stamped with the broker clock as ``last_seen``; return it.

    Copying (instead of mutating the shared dict) keeps the heartbeat thread and
    the reconnect guard from serializing a dict another thread is changing.
    """
    stamped = {**spec, "last_seen": redis_time(r)}
    r.set(worker_spec_key(worker_name), json.dumps(stamped), ex=WORKER_SPEC_TTL_SECONDS)
    return stamped


def link_public_files(data_dir: str, run_dir: str, reserved: set[str]) -> None:
    """Also place each public file next to the code, as in its workspace task folder;
    ``data/`` stays for notebooks written against it. Hard links cost no copy."""
    if not os.path.isdir(data_dir):
        return
    for name in os.listdir(data_dir):
        source = os.path.join(data_dir, name)
        target = os.path.join(run_dir, name)
        if name in reserved or name == "data" or os.path.lexists(target):
            continue
        if not os.path.isfile(source):
            continue
        try:
            os.link(source, target)
        except OSError:
            shutil.copy2(source, target)


def same_hf_zip(submission: Any) -> bool:
    """Whether the task still holds the HF ZIP the submission recorded at dispatch."""
    task = submission.task
    return bool(
        task is not None
        and submission.hf_zip_sha256
        and task.hf_zip_sha256 == submission.hf_zip_sha256
    )


def _hf_failed(
    exc: HfCacheError,
    task: Any,
    submission_id: Any,
    metadata: dict[str, Any] | None,
    logs: list[str],
) -> None:
    """Log the cause for operators and a generic line for the competitor."""
    _note_problem("hf_cache")
    logger.error("Hugging Face data for submission %s failed: %s", submission_id, exc)
    logs.append(HF_FAILED_LINE)
    if exc.task_problem and task is not None:
        _report_runtime_sync_failure(task.id, metadata, ["ERR_HF_DATA_SYNC_FAILED"])


def _ensure_hf_data(
    task: Any, metadata: dict[str, Any] | None, app: Any, logs: list[str]
) -> str | None:
    """The task's extracted HF cache dir, or None without HF data; raises ``HfCacheError``."""
    sha256 = getattr(task, "hf_zip_sha256", None)
    if not sha256:
        return None
    from services.hf_zip import hf_zip_path

    local_zip = None
    if metadata is None and app is not None:
        with app.app_context():
            local_zip = hf_zip_path(sha256)
    return ensure_hf_cache(
        sha256,
        getattr(task, "hf_zip_size", None),
        getattr(task, "hf_unpacked_bytes", None),
        logs,
        metadata=metadata,
        local_zip=local_zip,
    )


def _fetch_submission_artifact(
    metadata: dict[str, Any] | None, local_path: str | None, dest: str, logs: list[str]
) -> bool:
    """Put the submitted Parquet at *dest*, re-checking its recorded size and sha256."""
    if metadata:
        from utils.worker_utils import fetch_submission_artifact

        return fetch_submission_artifact(metadata, dest, logs)
    if not local_path or not os.path.isfile(local_path):
        logs.append("Error: The submitted file is missing on the server.")
        return False
    shutil.copyfile(local_path, dest)
    return True


def calculate_weighted_score(metrics_payload: dict[str, Any], metrics_cfg: Any) -> float:
    from models import metric_direction_from_config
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
                    return 1.0 - val
                return 1.0 / (1.0 + val) if val != -1.0 else 0.0
            return val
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


def _soft_time_limit(self_task: Any) -> float:
    """The Celery soft limit of this delivery, as dispatched (the HF budget included)."""
    limits = getattr(getattr(self_task, "request", None), "timelimit", None) or (None, None)
    soft = limits[1] if isinstance(limits, (list, tuple)) and len(limits) > 1 else None
    return float(soft or Config.CELERY_TASK_SOFT_TIME_LIMIT)


def build_wait_budget(soft_limit: float, elapsed: float, time_limit: float) -> float:
    """Seconds a run may wait for its image so the run and its scoring still fit the soft limit."""
    room = soft_limit - elapsed - time_limit - SCORING_BASE_SECONDS
    return max(0.0, min(float(Config.IMAGE_BUILD_WAIT_SECONDS), room))


def run_eval_submission(
    self_task: Any,
    submission_id: Any,
    metadata: dict[str, Any] | None,
    app: Any,
    db: Any,
    submission_cls: Any,
    challenge_cls: Any,
) -> str | None:
    running_as_worker = app is None
    run_started = time.monotonic()
    attempt_id = (metadata or {}).get("attempt_id") or getattr(
        getattr(self_task, "request", None), "id", None
    )
    # 1. Setup mock/real models
    if metadata:
        # Submission callbacks (progress report, file, label and HF ZIP fetch)
        # read metadata["main_server_url"], which the server bakes in from ITS OWN
        # MAIN_SERVER_URL. On external workers that value may be a container-internal
        # hostname (e.g. "frontend:80") unreachable from the worker network. If the
        # worker operator explicitly configured MAIN_SERVER_URL (worker.env), prefer
        # it; otherwise keep the server-provided URL
        use_worker_server_url(metadata)
        try:
            fetch_submission_capabilities(metadata)
        except WorkerCapabilityClaimError as exc:
            if self_task is not None and hasattr(self_task, "retry"):
                raise self_task.retry(exc=exc, countdown=exc.retry_after, max_retries=5) from exc
            raise
        # User_code and custom_eval_code are no longer embedded in the
        # Celery message — fetch them from the server on demand
        try:
            from utils.worker_utils import fetch_submission_run_content

            run_user_code, run_eval_code = fetch_submission_run_content(metadata)
            metadata["user_code"] = run_user_code
            metadata["custom_eval_code"] = run_eval_code
        except Exception as e:
            logger.exception("Failed to fetch run content for submission %s", submission_id)
            return f"Failed to fetch submission run content: {e}"
        if metadata.get("user_code") is None and metadata.get("evaluation_mode") != "file":
            return "Submission has no user code to execute."
        task = MockModel(
            id=metadata.get("task_id"),
            time_limit_sec=metadata.get("time_limit"),
            ram_limit_mb=metadata.get("ram_limit"),
            gpu_required=metadata.get("gpu_required"),
            base_docker_image=metadata.get("base_docker_image"),
            apt_packages=metadata.get("apt_packages"),
            pip_requirements=metadata.get("pip_requirements"),
            metrics_config=metadata.get("metrics_config"),
            public_eval_percentage=metadata.get("public_eval_percentage"),
            hf_zip_sha256=metadata.get("hf_zip_sha256"),
            hf_zip_size=metadata.get("hf_zip_size"),
            hf_unpacked_bytes=metadata.get("hf_unpacked_bytes"),
            evaluator_script_path=None,
            custom_eval_code=metadata.get("custom_eval_code"),
            evaluation_mode=metadata.get("evaluation_mode") or "notebook",
        )
        challenge = MockModel(
            id=metadata.get("challenge_id"),
            time_limit_sec=metadata.get("time_limit"),
            ram_limit_mb=metadata.get("ram_limit"),
            gpu_required=metadata.get("gpu_required"),
            metric_name=metadata.get("metric_name", "accuracy"),
        )
        submission = MockModel(
            id=submission_id,
            task_id=task.id,
            challenge_id=challenge.id,
            code_cells=json.dumps([metadata.get("user_code")]),
            status=QUEUED,
            detailed_status=QUEUED,
            logs="",
            gpu_node=None,
        )
    else:
        with app.app_context():
            db_submission = db.session.get(submission_cls, submission_id)
            if not db_submission:
                return f"Submission {submission_id} not found."
            # Idempotency: skip if already in a terminal state
            if not transition(
                submission_id,
                RUNNING,
                from_statuses=ACTIVE_STATUSES,
                detailed_status=RUNNING,
                attempt_id=attempt_id,
            ):
                db.session.rollback()
                return (
                    f"Submission {submission_id} already in terminal state: {db_submission.status}"
                )
            db.session.commit()
            task = MockModel(
                id=db_submission.task.id if db_submission.task else None,
                time_limit_sec=db_submission.task.time_limit_sec if db_submission.task else None,
                ram_limit_mb=db_submission.task.ram_limit_mb if db_submission.task else None,
                gpu_required=db_submission.task.gpu_required if db_submission.task else None,
                base_docker_image=(
                    db_submission.task.base_docker_image if db_submission.task else None
                ),
                apt_packages=db_submission.task.apt_packages if db_submission.task else None,
                pip_requirements=(
                    db_submission.task.pip_requirements if db_submission.task else None
                ),
                metrics_config=db_submission.task.metrics_config if db_submission.task else None,
                public_eval_percentage=(
                    db_submission.task.public_eval_percentage if db_submission.task else None
                ),
                # The ZIP recorded at dispatch; a later replace must not change this run
                hf_zip_sha256=db_submission.hf_zip_sha256,
                hf_zip_size=(
                    db_submission.task.hf_zip_size if same_hf_zip(db_submission) else None
                ),
                hf_unpacked_bytes=(
                    db_submission.task.hf_unpacked_bytes if same_hf_zip(db_submission) else None
                ),
                evaluator_script_path=(
                    db_submission.task.evaluator_script_path if db_submission.task else None
                ),
                files=db_submission.task.files if db_submission.task else None,
                custom_eval_code=(
                    db_submission.task.custom_eval_code
                    if (db_submission.task and hasattr(db_submission.task, "custom_eval_code"))
                    else None
                ),
                evaluation_mode=(
                    db_submission.task.evaluation_mode if db_submission.task else "notebook"
                ),
            )
            challenge = MockModel(
                id=db_submission.challenge.id if db_submission.challenge else None,
                time_limit_sec=(
                    db_submission.challenge.time_limit_sec if db_submission.challenge else None
                ),
                ram_limit_mb=(
                    db_submission.challenge.ram_limit_mb if db_submission.challenge else None
                ),
                gpu_required=(
                    db_submission.challenge.gpu_required if db_submission.challenge else None
                ),
                metric_name="accuracy",
            )
            # Log file sizes before accessing file-backed properties
            for _field, path, label, limit_key in [
                (
                    "code_cells",
                    db_submission.code_storage_path,
                    "code_cells",
                    "MAX_CODE_CELLS_CHARS",
                ),
                ("logs", db_submission.log_storage_path, "logs", "MAX_LOG_CHARS"),
            ]:
                if path and os.path.exists(path):
                    size = os.path.getsize(path)
                    limit = getattr(Config, limit_key, float("inf"))
                    if size > limit:
                        logger.warning(
                            "Submission %s %s file is %d bytes (limit %d) — may cause slow reads",
                            db_submission.id,
                            label,
                            size,
                            limit,
                        )

            submission = MockModel(
                id=db_submission.id,
                task_id=db_submission.task_id,
                challenge_id=db_submission.challenge_id,
                user_id=db_submission.user_id,
                code_cells=db_submission.code_cells,
                status=db_submission.status,
                detailed_status=db_submission.detailed_status,
                logs=db_submission.logs,
                gpu_node=db_submission.gpu_node,
                artifact_path=db_submission.artifact_path,
            )

    # 2. Define status callback helper
    def update_status(
        status_val: str,
        detailed_val: str,
        logs_list: list[str] | None = None,
        pub_score: float | None = None,
        priv_score: float | None = None,
        time_ms: int | None = None,
        m_pub: dict[str, Any] | None = None,
        m_priv: dict[str, Any] | None = None,
        eval_ms: int | None = None,
        hf_ready: bool = False,
        failure: str | None = None,
        evaluator_env: str | None = None,
    ) -> None:
        if status_val in TERMINAL_STATUSES:
            _record_run_outcome(
                getattr(getattr(self_task, "request", None), "hostname", None),
                detailed_val == INFRA_FAILURE,
            )
        if metadata:
            logs_str = None
            if logs_list is not None and any(x is not None for x in logs_list):
                logs_str = joined_log(logs_list)
            success = report_status_to_server(
                metadata=metadata,
                status=status_val,
                detailed_status=detailed_val,
                logs=logs_str,
                public_score=pub_score,
                private_score=priv_score,
                execution_time_ms=time_ms,
                metrics_payload_pub=m_pub,
                metrics_payload_priv=m_priv,
                gpu_node=submission.gpu_node,
                evaluation_time_ms=eval_ms,
                hf_ready=hf_ready,
                failure_code=failure,
                evaluator_env_sha256=evaluator_env,
            )
            if not success:
                if status_val in TERMINAL_STATUSES:
                    # Final status: critical — must persist via Redis fallback
                    fallback = {
                        "submission_id": submission_id,
                        "attempt_id": metadata.get("attempt_id"),
                        "worker_id": Config.WORKER_ID,
                        "status": status_val,
                        "detailed_status": detailed_val,
                        "logs": logs_str or "",
                        "public_score": pub_score,
                        "private_score": priv_score,
                        "execution_time_ms": time_ms,
                        "metrics_payload_pub": m_pub,
                        "metrics_payload_priv": m_priv,
                        "evaluation_time_ms": eval_ms,
                        "failure_code": failure,
                        "evaluator_env_sha256": evaluator_env,
                    }
                    try:
                        r = get_coordination_client()
                        if r is None:
                            raise RuntimeError("Redis coordination is unavailable")
                        r.set(
                            submission_fallback_key(submission_id),
                            json.dumps(fallback, default=str),
                            ex=7200,
                        )
                        logs_list.append(
                            "[WARNING] Could not reach main server. Result saved "
                            "to Redis fallback — server watchdog will recover it."
                        )
                    except Exception as fallback_err:
                        logs_list.append(
                            f"[CRITICAL] Failed to store fallback result: {fallback_err}"
                        )
                        # Local file fallback instead of raising RuntimeError
                        try:
                            fallback_path = os.path.join(
                                tempfile.gettempdir(),
                                f"submission_{submission_id}_result.json",
                            )
                            with open(fallback_path, "w") as ff:
                                json.dump(fallback, ff, default=str)
                            logs_list.append(
                                f"[CRITICAL] Result saved to local file: {fallback_path}"
                            )
                        except Exception as e:
                            logger.warning(
                                ("Failed to write local fallback file for submission %s: %s"),
                                submission_id,
                                e,
                            )
                else:
                    # Intermediate status: best-effort —
                    # already logged to Redis via StreamingLogList

                    pass
        else:
            with app.app_context():
                from utils.sse_utils import publish_queue_update

                db.session.expire_all()
                fields: dict[str, Any] = {}
                if pub_score is not None:
                    fields["public_score"] = pub_score
                    fields["final_weighted_score_public"] = pub_score
                if priv_score is not None:
                    fields["private_score"] = priv_score
                    fields["final_weighted_score_private"] = priv_score
                if time_ms is not None:
                    fields["execution_time_ms"] = time_ms
                if m_pub is not None:
                    fields["metrics_payload_public"] = m_pub
                if m_priv is not None:
                    fields["metrics_payload_private"] = m_priv
                if eval_ms is not None:
                    fields["evaluation_time_ms"] = eval_ms
                if failure is not None:
                    fields["failure_code"] = failure
                if evaluator_env is not None:
                    fields["evaluator_env_sha256"] = evaluator_env
                # A run killed or timed out meanwhile keeps that end
                applied = transition(
                    submission_id,
                    status_val,
                    from_statuses=predecessors(status_val),
                    detailed_status=detailed_val,
                    attempt_id=attempt_id,
                    fields=fields,
                )
                sub = db.session.get(submission_cls, submission_id) if applied else None
                if sub is None:
                    db.session.rollback()
                else:
                    if logs_list is not None:
                        sub.logs = joined_log(logs_list)
                    db.session.commit()

                    if status_val in TERMINAL_STATUSES:
                        try:
                            from utils.cache_utils import invalidate_leaderboard_cache

                            invalidate_leaderboard_cache(sub.challenge_id)
                        except Exception:
                            logger.exception(
                                "Failed to invalidate leaderboard cache in submission runner"
                            )

                    publish_queue_update()

    logs: StreamingLogList | None = None
    status: str = QUEUED
    public_score: float | None = None
    private_score: float | None = None
    execution_time_ms: int = 0
    metrics_payload_pub: dict[str, Any] | None = None
    metrics_payload_priv: dict[str, Any] | None = None
    evaluation_time_ms: int | None = None

    # 3. Start evaluation execution
    try:
        # Pre-execution phase (image build / GPU acquisition). The server only
        # stamps executed_at once the container actually starts, so the watchdog
        # clock excludes build/GPU wait time
        update_status(RUNNING, BUILDING_ENV)

        file_mode = getattr(task, "evaluation_mode", None) == "file"
        if file_mode:
            # The single branch point: a file task runs no code, so it skips image and sandbox
            workspace_root = Config.LAVBENCH_WORKSPACE_DIR
            temp_dir = (
                tempfile.mkdtemp(dir=workspace_root) if workspace_root else tempfile.mkdtemp()
            )
            logs = StreamingLogList(submission_id)
            logs.append(f"--- Scoring the submitted file at {utcnow()} ---")
            sub_parquet_path = os.path.join(temp_dir, "submission.parquet")
            process_timeout = False
            retcode = 0
            time_limit = 0
            if not _fetch_submission_artifact(
                metadata, getattr(submission, "artifact_path", None), sub_parquet_path, logs
            ):
                logs.append("Error: The submitted file could not be fetched for scoring.")
                update_status(FAILED, INFRA_FAILURE, logs_list=logs)
                if metadata:
                    report_status_to_server(metadata, FAILED, INFRA_FAILURE, logs=logs)
                return None
            start_wall_time = end_wall_time = time.time()
            update_status(RUNNING, EVALUATING, logs_list=logs)
        else:
            # Extract user code
            try:
                cells_list = json.loads(submission.code_cells)
                extracted_cells = []
                for cell in cells_list:
                    if isinstance(cell, dict):
                        source = cell.get("source", "")
                        if isinstance(source, list):
                            extracted_cells.append("".join(source))
                        else:
                            extracted_cells.append(str(source))
                    elif isinstance(cell, str):
                        extracted_cells.append(cell)
                    else:
                        extracted_cells.append(str(cell))
                user_code = "\n\n".join(extracted_cells)
            except Exception as e:
                err_msg = f"Failed to parse code cells JSON: {e!s}"
                update_status(FAILED, FAILED, logs_list=[err_msg])
                return

            # Determine resource limits — always enforce the dispatch-time limit so
            # both the runner and the server watchdog share one clock
            time_limit = 300
            if metadata and metadata.get("time_limit"):
                time_limit = int(metadata["time_limit"])
            elif task and task.time_limit_sec is not None:
                time_limit = task.time_limit_sec
            elif challenge and challenge.time_limit_sec is not None:
                time_limit = challenge.time_limit_sec

            # Write user code to temporary file / directory
            workspace_root = Config.LAVBENCH_WORKSPACE_DIR
            temp_dir = (
                tempfile.mkdtemp(dir=workspace_root) if workspace_root else tempfile.mkdtemp()
            )
            data_dir = os.path.join(temp_dir, "data")
            os.makedirs(data_dir, exist_ok=True)

            # Create logs holder
            logs = StreamingLogList(submission_id)
            logs.append(f"--- Starting execution sandbox at {utcnow()} ---")
            logs.append(f"Time limit: {time_limit} seconds.")

            # Retrieve task files
            if metadata:
                sync_ok = sync_task_files_to_assets_cache(metadata, logs)
                if not sync_ok:
                    err_msg = (
                        "Error: Could not fetch task resource files for execution."
                        " The submission was blocked."
                    )
                    logs.append(err_msg)
                    # Report the problem code first: the server takes it only during the run
                    if task is not None:
                        _report_runtime_sync_failure(
                            task.id, metadata, ["ERR_TASK_FILE_SYNC_FAILED"]
                        )
                    update_status(FAILED, INFRA_FAILURE, logs_list=logs)
                    report_status_to_server(metadata, FAILED, INFRA_FAILURE, logs=logs)
                    return
            else:
                if task and task.files:
                    try:
                        files_meta = json.loads(task.files)
                        task_files_dir = os.path.join(
                            (app.config["UPLOAD_FOLDER"] if app else Config.UPLOAD_FOLDER),
                            f"task_{task.id}",
                        )
                        if os.path.exists(task_files_dir):
                            for f in files_meta:
                                # Hidden files never reach student code
                                if task_file_visibility(f) == "hidden":
                                    continue
                                src_file = os.path.join(task_files_dir, f["saved_name"])
                                dest_file = os.path.join(data_dir, f["filename"])
                                if os.path.exists(src_file):
                                    shutil.copy(src_file, dest_file)
                    except Exception as copy_err:
                        logs.append(f"Error copying task files: {copy_err}")

            try:
                hf_dir = _ensure_hf_data(task, metadata, app, logs)
            except HfCacheError as exc:
                _hf_failed(exc, task, submission_id, metadata, logs)
                update_status(FAILED, INFRA_FAILURE, logs_list=logs)
                if metadata:
                    report_status_to_server(metadata, FAILED, INFRA_FAILURE, logs=logs)
                return

            # Determine resource requirements early
            gpu_required = False
            if task and task.gpu_required is not None:
                gpu_required = task.gpu_required
            elif challenge and challenge.gpu_required is not None:
                gpu_required = challenge.gpu_required

            # Setup environment variables
            env = os.environ.copy()
            gpu_id = Config.WORKER_GPU_ID or None

            if gpu_required and gpu_id:
                gpus = [g.strip() for g in gpu_id.split(",") if g.strip()]
                acquired_gpu = None
                if gpus:
                    r = get_coordination_client()
                    if r:
                        gpu_wait_deadline = time.time() + Config.GPU_ACQUISITION_TIMEOUT
                        logs.append("Waiting for an available GPU device...")
                        while acquired_gpu is None:
                            if time.time() > gpu_wait_deadline:
                                break
                            for g_id in gpus:
                                lock_key = f"gpu:lock:{_WORKER_HOSTNAME}:{g_id}"
                                result = r.set(
                                    lock_key, str(submission.id), nx=True, ex=GPU_LOCK_TTL
                                )
                                if result is not None:
                                    acquired_gpu = g_id
                                    break
                            if acquired_gpu is None:
                                time.sleep(1)
                        if acquired_gpu is None:
                            err_msg = (
                                "No GPU device became available within "
                                f"{Config.GPU_ACQUISITION_TIMEOUT}s — submission aborted."
                            )
                            logs.append(err_msg)
                            update_status(FAILED, INFRA_FAILURE, logs_list=logs)
                            report_status_to_server(metadata, FAILED, INFRA_FAILURE, logs=logs)
                            return
                    else:
                        logs.append(
                            "WARNING: Redis unavailable — falling back to count=-1 (all GPUs)"
                        )
                if acquired_gpu:
                    logs.append(f"Acquired GPU device: {acquired_gpu}")
                    submission.gpu_node = f"gpu-worker-device-{acquired_gpu}"
                    gpu_id = acquired_gpu
                else:
                    submission.gpu_node = env.get("HOSTNAME", "local-worker")
            else:
                submission.gpu_node = env.get("HOSTNAME", "local-worker")
                gpu_id = None

            # Generate secret results key and write competitor actual code
            import secrets

            results_key = secrets.token_hex(16)
            # The executed module is named after the submission UUID (run by path,
            # not import, so the deterministic name is collision-proof per task)
            exec_filename = f"submission_{submission_id}.py"
            with open(os.path.join(temp_dir, exec_filename), "w") as f:
                f.write(user_code)
                os.fchmod(f.fileno(), 0o644)

            # Phase 2: Build / Prepare environment (image pre-built by worker startup)
            docker_available = check_docker_available()
            if not docker_available:
                logs.append(
                    "Error: Docker is not available on the worker node. "
                    "Execution blocked for security."
                )
                update_status(FAILED, INFRA_FAILURE, logs_list=logs)
                report_status_to_server(metadata, FAILED, INFRA_FAILURE, logs=logs)
                return

            # Checked on every run, so changes reach workers that built an older image
            build_meta: dict[str, Any] = {
                "task_id": task.id,
                "base_docker_image": task.base_docker_image or DEFAULT_BASE_IMAGE,
                "pip_requirements": task.pip_requirements or "",
                "apt_packages": task.apt_packages or "",
                "task_files": metadata.get("task_files", []) if metadata else [],
                "custom_eval_code": metadata.get("custom_eval_code", "") if metadata else "",
                "_main_server_url": metadata.get("main_server_url", "") if metadata else "",
                "_worker_metadata": metadata
                if metadata and metadata.get("main_server_url")
                else {},
            }
            from .image_builder import ensure_task_image, task_image_tag

            image_tag = task_image_tag(build_meta)
            build_logs: list[str] = []
            wait = build_wait_budget(
                _soft_time_limit(self_task), time.monotonic() - run_started, time_limit
            )
            image_ready = ensure_task_image(
                build_meta, log_callback=build_logs.append, wait_seconds=wait
            )
            logs.extend(build_logs)
            if not image_ready:
                logs.append(f"Docker sandbox image '{image_tag}' could not be built.")
                update_status(FAILED, INFRA_FAILURE, logs_list=logs)
                report_status_to_server(metadata, FAILED, INFRA_FAILURE, logs=logs)
                return
            logs.append(f"Docker sandbox image '{image_tag}' is ready.")

            # Update status: Running Inference
            # The task's HF data is ready here, which clears a recorded HF data failure
            update_status(RUNNING, RUNNING_INFERENCE, logs_list=logs, hf_ready=bool(hf_dir))

            exec_file = f"submission_{submission_id}.py"
            start_wall_time = time.time()
            stdout, stderr = "", ""
            process_timeout = False

            ram_limit = 8192
            if task and task.ram_limit_mb is not None:
                ram_limit = task.ram_limit_mb
            elif challenge and challenge.ram_limit_mb is not None:
                ram_limit = challenge.ram_limit_mb

            # ── RAM budget clamping ──────────────────────────────────────
            budget_gb = int(
                Config.GPU_RAM_PER_TASK_GB if gpu_required else Config.CPU_RAM_PER_TASK_GB
            )
            budget_mb = budget_gb * 1024
            clamp_factor = Config.RAM_CLAMP_FACTOR

            if ram_limit <= budget_mb:
                pass
            elif ram_limit <= int(budget_mb * clamp_factor):
                logger.warning(
                    "Clamping ram_limit from %d MB to %d MB "
                    "(task needs %d, budget is %d, factor=%.2f)",
                    ram_limit,
                    budget_mb,
                    ram_limit,
                    budget_mb,
                    clamp_factor,
                )
                ram_limit = budget_mb
            else:
                logger.warning(
                    "RAM limit of %d MB exceeds allowed worker budget limit of %d MB. "
                    "Clamping ram_limit to budget limit: %d MB.",
                    ram_limit,
                    int(budget_mb * clamp_factor),
                    budget_mb,
                )
                ram_limit = budget_mb

            environment = {
                # Sandbox runs as nobody with a read-only rootfs — user-level pip
                # installs (pip --user) land here on the writable tmpfs
                "HOME": "/tmp",  # noqa: S108
                "PYTHONUSERBASE": "/tmp/pythonuser",  # noqa: S108
                # The sandbox has no network; models load from ../models/<org>/<name>
                "HF_HUB_OFFLINE": "1",
                "HF_DATASETS_OFFLINE": "1",
                "TRANSFORMERS_OFFLINE": "1",
                "PYTHONUNBUFFERED": "1",
                "RESULTS_KEY": results_key,
            }

            total_cpus = os.cpu_count() or 1
            cpu_limit = (
                Config.GPU_CORES_PER_TASK
                if gpu_required and Config.GPU_CORES_PER_TASK > 0
                else Config.CPU_CORES_PER_TASK
                if Config.CPU_CORES_PER_TASK > 0
                else max(1, total_cpus - Config.RESERVED_CPU_CORES)
            )
            docker_client = _get_client()
            logs.append(
                f"Executing sandbox: image={image_tag}, "
                f"command=python -u {exec_file}, "
                f"ram={ram_limit}M, cpus={cpu_limit}"
            )
            sub_parquet_path = os.path.join(temp_dir, "submission.parquet")
            task_id = metadata.get("task_id") if metadata else None
            if task_id:
                # Snapshot the asset cache into the per-run sandbox dir instead of
                # bind-mounting the live cache: the cache is shared and a rebuild
                # re-sync can swap files under a running container. Copying at
                # launch keeps the in-flight run reading the files it started
                # with. Labels are never in this cache (see sync function).
                assets_dir = os.path.join(Config.TASK_IMAGES_DIR, f"task_{task_id}", "data")
                try:
                    snapshot_asset_cache(assets_dir, data_dir)
                except OSError:
                    logger.warning("Could not snapshot asset cache dir %s", assets_dir)

            link_public_files(data_dir, temp_dir, reserved={exec_file, "submission.parquet"})
            try:
                hf_mounts = hf_sandbox_mounts(docker_client, hf_dir) if hf_dir else None
            except HfCacheError as exc:
                _hf_failed(exc, task, submission_id, metadata, logs)
                update_status(FAILED, INFRA_FAILURE, logs_list=logs)
                if metadata:
                    report_status_to_server(metadata, FAILED, INFRA_FAILURE, logs=logs)
                return
            try:
                retcode, stdout, stderr, process_timeout = run_sandbox(
                    docker_client,
                    image_tag,
                    command=["python", "-u", exec_file],
                    seed_dir=temp_dir,
                    collect_files=[("/app/submission.parquet", sub_parquet_path)],
                    logs_list=logs,
                    time_limit=time_limit,
                    mem_limit=f"{ram_limit}m",
                    cpu_count=cpu_limit,
                    working_dir="/app",
                    environment=environment,
                    gpu_required=gpu_required,
                    gpu_id=gpu_id,
                    mounts=hf_mounts,
                    attempt_id=attempt_id,
                )
            except SandboxStartError as exc:
                _note_problem("sandbox")
                logger.error("Sandbox for submission %s did not start: %s", submission_id, exc)
                logs.append(SANDBOX_FAILED_LINE)
                update_status(FAILED, INFRA_FAILURE, logs_list=logs)
                if metadata:
                    report_status_to_server(metadata, FAILED, INFRA_FAILURE, logs=logs)
                return

            end_wall_time = time.time()

            # Update status: Evaluating
            update_status(RUNNING, EVALUATING, logs_list=logs)

        status = COMPLETED
        # A failure that is not the student's fault uses no quota
        infra_failure = False
        public_score: float | None = None
        private_score: float | None = None
        execution_time_ms: int = 0
        metrics_payload_pub: dict[str, Any] = {}
        metrics_payload_priv: dict[str, Any] = {}
        evaluator_env: str | None = None

        failure: str | None = None
        if process_timeout:
            status, failure = FAILED, "timeout"
            logs.append(f"TIMEOUT EXPIRED: Executed code exceeded the {time_limit}s limit.")
        elif not os.path.exists(sub_parquet_path):
            status = FAILED
            # Docker reports 137 (SIGKILL) when the memory limit stops the sandbox
            failure = {0: "missing_output", 137: "memory"}.get(retcode, "runtime_error")
            logs.append(
                "Error: The submission did not generate "
                "'submission.parquet'. Ensure your code saves predictions to this file."
            )
        else:
            # Locate labels.parquet on the host
            labels_path = None
            if metadata:
                # Running on worker: use the host-only labels cache (never
                # mounted into the sandbox)
                labels_path = sync_labels_parquet_to_cache(metadata, logs)
            else:
                # Running locally with DB: find in task files folder
                if task and task.files:
                    try:
                        files_meta = json.loads(task.files)
                        task_files_dir = os.path.join(
                            (app.config["UPLOAD_FOLDER"] if app else Config.UPLOAD_FOLDER),
                            f"task_{task.id}",
                        )
                        for f in files_meta:
                            if f["filename"] == "labels.parquet":
                                labels_path = os.path.join(task_files_dir, f["saved_name"])
                                break
                    except Exception as e:
                        logs.append(f"Error locating local labels.parquet: {e}")
            if not labels_path or not os.path.exists(labels_path):
                status, infra_failure = FAILED, True
                logger.error(
                    "Task %s has no usable labels.parquet; submission %s was not scored",
                    getattr(task, "id", None),
                    submission_id,
                )
                logs.append(
                    "Error: The task's ground truth 'labels.parquet' could not be found or "
                    "loaded, so this run was not scored. This is a platform problem and "
                    "does not count toward your submission limit."
                )
                if task is not None and metadata:
                    _report_runtime_sync_failure(task.id, metadata, ["ERR_TASK_LABELS_SYNC_FAILED"])
            else:
                try:
                    from services.evaluation import (
                        EvaluationError,
                        derive_task_split_key,
                        evaluate_splits,
                        evaluator_env_sha256,
                        read_parquet_bounded,
                        split_evaluation_frames,
                        validate_parquet_schema,
                    )

                    parquet_limits = {
                        "max_file_bytes": Config.MAX_PARQUET_FILE_BYTES,
                        "max_uncompressed_bytes": Config.MAX_PARQUET_UNCOMPRESSED_BYTES,
                        "max_rows": Config.MAX_PARQUET_ROWS,
                        "max_columns": Config.MAX_PARQUET_COLUMNS,
                    }
                    df_sub = read_parquet_bounded(sub_parquet_path, **parquet_limits)

                    is_valid, err = validate_parquet_schema(df_sub, is_submission=True)
                    if not is_valid:
                        status = FAILED
                        logs.append(f"Submission schema validation failed: {err}")
                        update_status(FAILED, FAILED, logs_list=logs, failure="invalid_output")
                        return

                    df_labels = read_parquet_bounded(labels_path, **parquet_limits)

                    metrics_cfg = task.metrics_config
                    if isinstance(metrics_cfg, str):
                        try:
                            metrics_cfg = json.loads(metrics_cfg)
                        except (json.JSONDecodeError, TypeError, ValueError):
                            metrics_cfg = None

                    # Strip metadata keys (e.g., _columns) that are not metrics
                    if isinstance(metrics_cfg, dict):
                        metrics_cfg = {
                            k: v for k, v in metrics_cfg.items() if not k.startswith("_")
                        }

                    pub_pct = (
                        task.public_eval_percentage
                        if task.public_eval_percentage is not None
                        else 30
                    )
                    split_key = (metadata or {}).get("evaluation_split_key")
                    if not split_key:
                        split_key = derive_task_split_key(Config.EVALUATION_SPLIT_SECRET, task.id)
                    (
                        df_sub_pub,
                        df_labels_pub,
                        df_sub_priv,
                        df_labels_priv,
                    ) = split_evaluation_frames(df_sub, df_labels, pub_pct, split_key)

                    # The shared scoring step of both modes, timed in this one place
                    splits = [
                        (df_sub_pub, df_labels_pub),
                        (df_sub_priv, df_labels_priv),
                    ]
                    scored = [index for index, s in enumerate(splits) if len(s[1]) > 0]
                    scoring_start = time.monotonic()
                    custom_eval_code = getattr(task, "custom_eval_code", None) or None
                    results, custom_ran = evaluate_splits(
                        [splits[index] for index in scored], metrics_cfg, custom_eval_code
                    )
                    # Which fixed environment a custom evaluator scored in, only when it ran
                    evaluator_env = evaluator_env_sha256() if custom_ran else None
                    evaluation_time_ms = int((time.monotonic() - scoring_start) * 1000)
                    by_split = dict(zip(scored, results, strict=True))
                    m_pub = by_split.get(0, {})
                    m_priv = by_split.get(1, {})

                    public_score = (
                        calculate_weighted_score(m_pub, metrics_cfg)
                        if len(df_labels_pub) > 0
                        else None
                    )
                    private_score = (
                        calculate_weighted_score(m_priv, metrics_cfg)
                        if len(df_labels_priv) > 0
                        else None
                    )
                    metrics_payload_pub = m_pub
                    metrics_payload_priv = m_priv
                    execution_time_ms = int((end_wall_time - start_wall_time) * 1000)
                    status = COMPLETED
                    logs.append("Evaluation completed successfully.")
                except Exception as eval_err:
                    status = FAILED
                    # Full traceback goes to worker logs only — never into
                    # submission logs visible to competitors (path leak)
                    logger.exception(
                        "Parquet metric calculation failed for submission %s", submission_id
                    )
                    if (
                        isinstance(eval_err, EvaluationError)
                        and eval_err.code == "EVALUATOR_ENV_MISSING"
                    ):
                        infra_failure = True
                        logs.append(
                            "Error: The scoring environment is missing on this worker, so this "
                            "run was not scored. This is a platform problem and does not count "
                            "toward your submission limit."
                        )
                    elif isinstance(eval_err, EvaluationError):
                        failure = (
                            "metric_missing"
                            if eval_err.code == "EVALUATION_METRIC_FAILED"
                            else "invalid_output"
                        )
                        logs.append(f"Evaluation failed ({eval_err.code}): {eval_err}")
                    else:
                        logs.append(
                            "Evaluation failed unexpectedly. Contact an administrator for details."
                        )

        try:
            shutil.rmtree(temp_dir, ignore_errors=True)
        except OSError as e:
            logger.debug("Could not remove temp dir %s: %s", temp_dir, e)

        # Write final results status back to server or DB
        update_status(
            status_val=status,
            detailed_val=INFRA_FAILURE if infra_failure else status,
            logs_list=logs,
            pub_score=public_score,
            priv_score=private_score,
            time_ms=execution_time_ms,
            m_pub=metrics_payload_pub,
            m_priv=metrics_payload_priv,
            eval_ms=evaluation_time_ms,
            failure=failure if status == FAILED and not infra_failure else None,
            evaluator_env=evaluator_env,
        )

        try:
            from utils.sse_utils import clear_submission_logs

            clear_submission_logs(submission_id)
        except Exception as e:
            logger.warning("Failed to clear SSE logs for submission %s: %s", submission_id, e)

    except Exception as e:
        status = FAILED
        logger.exception("[FATAL] Unhandled worker crash for submission %s", submission_id)
        if "logs" in locals() and logs is not None:
            logs.append(f"[FATAL] Unhandled worker crash: {e}")
            logs_list = logs
        else:
            logs_list = [f"[FATAL] Unhandled worker crash: {e}"]
        with contextlib.suppress(Exception):
            update_status(FAILED, FAILED, logs_list=logs_list)
        raise
    finally:
        if "acquired_gpu" in locals() and acquired_gpu is not None:
            with contextlib.suppress(Exception):
                r = get_coordination_client()
                if r:
                    r.delete(f"gpu:lock:{_WORKER_HOSTNAME}:{acquired_gpu}")
        if "temp_dir" in locals() and temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)

    return f"Submission {submission_id} evaluated with status {status}"


@worker_ready.connect
def register_worker_specs(sender: Any, **kwargs: Any) -> None:
    try:
        import platform

        r = get_coordination_client()
        if not r:
            return

        worker_name = getattr(sender, "hostname", str(sender))
        cpu_cores = os.cpu_count() or 1

        ram_gb = 8.0
        try:
            if platform.system() == "Linux":
                with open("/proc/meminfo") as f:
                    for line in f:
                        if "MemTotal" in line:
                            ram_kb = int(line.split()[1])
                            ram_gb = round(ram_kb / (1024 * 1024), 1)
                            break
            elif platform.system() == "Darwin":
                total_bytes = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"]).strip())  # noqa: S607
                ram_gb = round(total_bytes / (1024**3), 1)
        except Exception as e:
            logger.warning("Failed to detect system RAM, using default 8.0 GB: %s", e)

        gpu_id = Config.WORKER_GPU_ID or None
        has_gpu = gpu_id is not None or "gpu" in worker_name.lower()
        gpu_type = "N/A"
        vram_gb = "N/A"

        try:
            gpu_name_out = (
                subprocess.check_output(
                    ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"]  # noqa: S607
                )
                .decode("utf-8")
                .strip()
            )
            if gpu_name_out:
                has_gpu = True
                gpu_type = gpu_name_out.split("\n")[0]
            vram_out = (
                subprocess.check_output(
                    [  # noqa: S607
                        "nvidia-smi",
                        "--query-gpu=memory.total",
                        "--format=csv,noheader,nounits",
                    ]
                )
                .decode("utf-8")
                .strip()
            )
            if vram_out:
                vram_mb = int(vram_out.split("\n")[0])
                vram_gb = round(vram_mb / 1024, 1)
        except Exception:
            if not has_gpu:
                gpu_type = "N/A"
                vram_gb = "N/A"
            else:
                gpu_type = "NVIDIA GPU"
                vram_gb = 8.0

        concurrency = 1
        try:
            if hasattr(sender, "pool") and hasattr(sender.pool, "limit"):
                concurrency = sender.pool.limit
            elif hasattr(sender, "app") and sender.app.conf.worker_concurrency:
                concurrency = sender.app.conf.worker_concurrency
            elif hasattr(sender, "concurrency"):
                concurrency = sender.concurrency
            else:
                concurrency = os.cpu_count() or 1
        except Exception:
            concurrency = os.cpu_count() or 1

        spec = {
            "name": worker_name,
            "type": "GPU" if has_gpu else "CPU",
            "concurrency": concurrency,
            "cpu_cores": cpu_cores,
            "gpu_type": gpu_type,
            "ram_gb": ram_gb,
            "vram_gb": vram_gb,
            "gpu_ram_per_task_gb": Config.GPU_RAM_PER_TASK_GB,
            "cpu_ram_per_task_gb": Config.CPU_RAM_PER_TASK_GB,
            "reserved_ram_gb": Config.RESERVED_RAM_GB,
            "reserved_cpu_cores": Config.RESERVED_CPU_CORES,
            "ram_clamp_factor": Config.RAM_CLAMP_FACTOR,
            "queues": _consumer_queue_names(sender),
            # The server flags a worker whose queue priorities differ from its own
            "priority_steps": list(EVALUATION_PRIORITY_STEPS),
            "version": BUILD_VERSION,
            "disk_free_bytes": _disk_free_bytes(),
        }
        global _cached_worker_spec, _cached_worker_name
        # Cache the spec and start the heartbeat before the first write, so a write that
        # fails at startup (Redis restarting) is retried on the next beat, not never
        _cached_worker_spec = dict(spec)
        _cached_worker_name = worker_name
        _start_heartbeat(sender)
        _cached_worker_spec = _write_worker_spec(r, worker_name, spec)
        logger.info("Worker specs registered: %s", spec)

        # Images are built on demand from the submission's scoped capabilities
        # so workers never receive global task enumeration access
    except Exception as e:
        logger.error("Failed to register specs: %s", e)


def _consumer_queue_names(consumer: Any) -> list[str]:
    """Return the queues this worker actually consumes, as Celery resolved them.

    ``task_consumer.queues`` follows ``-Q`` and later add/cancel-consumer control
    commands; ``amqp.queues.consume_from`` is the startup selection. A broadcast queue
    is reported by its alias, as its own name is unique to each worker.
    """
    names: set[str] = set()
    task_consumer = getattr(consumer, "task_consumer", None)
    queues = list(getattr(task_consumer, "queues", None) or [])
    if not queues:
        with contextlib.suppress(Exception):
            queues = list(consumer.app.amqp.queues.consume_from.values())
    for queue in queues:
        name = getattr(queue, "alias", None) or getattr(queue, "name", None)
        if isinstance(name, str) and name:
            names.add(name)
    return sorted(names)


def _refresh_worker_spec() -> None:
    """Heartbeat: rewrite the cached spec with a fresh ``last_seen`` and current queues."""
    global _cached_worker_spec
    if not _cached_worker_spec or not _cached_worker_name:
        return
    r = get_coordination_client()
    if not r:
        return
    spec = dict(_cached_worker_spec)
    if _heartbeat_consumer is not None:
        queues = _consumer_queue_names(_heartbeat_consumer)
        if queues:
            spec["queues"] = queues
    spec["disk_free_bytes"] = _disk_free_bytes()
    _cached_worker_spec = _write_worker_spec(r, _cached_worker_name, spec)


def _disk_free_bytes() -> int | None:
    """Free bytes on the fuller of the HF cache and the run directories' disks."""
    paths = {Config.HF_CACHE_DIR, Config.LAVBENCH_WORKSPACE_DIR or tempfile.gettempdir()}
    free: list[int] = []
    for path in paths:
        with contextlib.suppress(OSError):
            free.append(shutil.disk_usage(path).free)
    return min(free) if free else None


@worker_shutdown.connect
def unregister_worker_spec(sender: Any = None, **kwargs: Any) -> None:
    """Remove this worker's heartbeat on a clean stop, so only lost workers look offline."""
    global _cached_worker_spec
    name = _cached_worker_name
    # Cleared first, so a heartbeat running now cannot write the key back
    _cached_worker_spec = None
    if not name:
        return
    r = get_coordination_client()
    if not r:
        return
    try:
        r.delete(worker_spec_key(name))
    except Exception as e:
        logger.warning("Failed to remove the worker heartbeat: %s", e)


def _note_problem(code: str) -> None:
    global _pending_problem
    _pending_problem = code


def _record_run_outcome(worker_name: str | None, platform_failure: bool) -> None:
    """Record this worker's last platform failure, or clear it once a run ends normally."""
    global _pending_problem
    code, _pending_problem = _pending_problem, None
    if not worker_name:
        return
    r = get_coordination_client()
    if not r:
        return
    key = worker_problem_key(worker_name)
    try:
        if platform_failure:
            entry = {"code": code or "platform", "at": redis_time(r)}
            r.set(key, json.dumps(entry), ex=WORKER_PROBLEM_TTL_SECONDS)
        else:
            r.delete(key)
    except Exception as e:
        logger.warning("Failed to record the worker problem: %s", e)


def _heartbeat_loop(interval_seconds: float) -> None:
    while True:
        time.sleep(interval_seconds)
        try:
            _refresh_worker_spec()
        except Exception as e:
            logger.warning("Worker heartbeat failed: %s", e)


def _start_heartbeat(consumer: Any) -> None:
    """Start the daemon thread that refreshes the spec every WORKER_HEARTBEAT_SECONDS."""
    global _heartbeat_consumer, _heartbeat_thread
    _heartbeat_consumer = consumer
    if _heartbeat_thread is not None and _heartbeat_thread.is_alive():
        return
    _heartbeat_thread = threading.Thread(
        target=_heartbeat_loop,
        args=(max(1, Config.WORKER_HEARTBEAT_SECONDS),),
        name="worker-heartbeat",
        daemon=True,
    )
    _heartbeat_thread.start()
