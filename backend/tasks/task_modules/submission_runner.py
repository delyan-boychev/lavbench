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

import redis as redis_lib
from celery.signals import worker_ready, worker_shutdown

from config import Config
from services.submission_status import (
    ACTIVE_STATUSES,
    BUILDING_ENV,
    EVALUATING,
    FAILED,
    GPU_UNAVAILABLE,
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
    delete_if_value,
    get_coordination_client,
    redis_time,
    submission_fallback_key,
    worker_problem_key,
    worker_spec_key,
)
from utils.dates import utcnow
from utils.files import task_file_visibility
from utils.metadata import HANDOFF_SECONDS
from utils.version import BUILD_VERSION
from utils.worker_auth import (
    WorkerCapabilityClaimError,
    fetch_submission_capabilities,
)
from utils.worker_utils import (
    DOWNLOAD_TEMP_PREFIX,
    SANDBOX_ORPHAN_GRACE_SECONDS,
    HfCacheError,
    MockModel,
    SandboxStartError,
    StreamingLogList,
    ensure_hf_cache,
    hf_sandbox_mounts,
    joined_log,
    report_status_to_server,
    run_sandbox,
    sync_task_files_to_assets_cache,
    upload_submission_output,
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


def _hand_off_output(
    submission_id: Any,
    attempt_id: str | None,
    path: str,
    logs: list[str],
    execution_time_ms: int,
    metadata: dict[str, Any] | None,
    app: Any,
) -> bool:
    """Give the produced Parquet to the server, which keeps it and queues its score job.

    False when it could not be handed over; the run then ends as a platform failure.
    """
    if metadata:
        # The logs and run time first: once the server takes the file, this attempt is over
        report_status_to_server(
            metadata, RUNNING, EVALUATING, logs=logs, execution_time_ms=execution_time_ms
        )
        return upload_submission_output(metadata, path)
    from services.scoring import end_as_too_large, receive_output

    with app.app_context():
        if os.path.getsize(path) > Config.MAX_PARQUET_FILE_BYTES:
            # As the upload route does: an oversized output is the run's own fault
            end_as_too_large(submission_id, attempt_id)
            return True
        with open(path, "rb") as source:
            accepted = receive_output(
                submission_id,
                attempt_id,
                source,
                logs=joined_log(logs),
                execution_time_ms=execution_time_ms,
            )
        return accepted is not None


def _time_limits(self_task: Any) -> tuple[float, float]:
    """The Celery (hard, soft) limits of this delivery, as dispatched (the HF budget included)."""
    limits = getattr(getattr(self_task, "request", None), "timelimit", None)
    hard, soft = limits if isinstance(limits, (list, tuple)) and len(limits) == 2 else (None, None)
    return (
        float(hard or Config.CELERY_TASK_TIME_LIMIT),
        float(soft or Config.CELERY_TASK_SOFT_TIME_LIMIT),
    )


def gpu_lock_expiry(self_task: Any, run_started: float) -> float:
    """When the run's GPU lock expires (monotonic): its hard limit plus the orphan grace."""
    # The reaper's own grace, so a killed worker's sandbox is gone before its lock expires
    return run_started + _time_limits(self_task)[0] + SANDBOX_ORPHAN_GRACE_SECONDS


def build_wait_budget(soft_limit: float, elapsed: float, time_limit: float) -> float:
    """Seconds a run may wait for its image so the run and its hand-off fit the soft limit."""
    room = soft_limit - elapsed - time_limit - HANDOFF_SECONDS
    return max(0.0, min(float(Config.IMAGE_BUILD_WAIT_SECONDS), room))


def run_notebook_submission(
    self_task: Any,
    submission_id: Any,
    metadata: dict[str, Any] | None,
    app: Any,
    db: Any,
    submission_cls: Any,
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
        # The user's code is not embedded in the Celery message; it is fetched on demand
        try:
            from utils.worker_utils import fetch_submission_run_content

            metadata["user_code"] = fetch_submission_run_content(metadata)
        except Exception as e:
            logger.exception("Failed to fetch run content for submission %s", submission_id)
            return f"Failed to fetch submission run content: {e}"
        if metadata.get("user_code") is None:
            return "Submission has no user code to execute."
        task = MockModel(
            id=metadata.get("task_id"),
            time_limit_sec=metadata.get("time_limit"),
            ram_limit_mb=metadata.get("ram_limit"),
            gpu_required=metadata.get("gpu_required"),
            base_docker_image=metadata.get("base_docker_image"),
            apt_packages=metadata.get("apt_packages"),
            pip_requirements=metadata.get("pip_requirements"),
            hf_zip_sha256=metadata.get("hf_zip_sha256"),
            hf_zip_size=metadata.get("hf_zip_size"),
            hf_unpacked_bytes=metadata.get("hf_unpacked_bytes"),
            evaluation_mode=metadata.get("evaluation_mode") or "notebook",
        )
        challenge = MockModel(
            id=metadata.get("challenge_id"),
            time_limit_sec=metadata.get("time_limit"),
            ram_limit_mb=metadata.get("ram_limit"),
            gpu_required=metadata.get("gpu_required"),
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
                # The ZIP recorded at dispatch; a later replace must not change this run
                hf_zip_sha256=db_submission.hf_zip_sha256,
                hf_zip_size=(
                    db_submission.task.hf_zip_size if same_hf_zip(db_submission) else None
                ),
                hf_unpacked_bytes=(
                    db_submission.task.hf_unpacked_bytes if same_hf_zip(db_submission) else None
                ),
                files=db_submission.task.files if db_submission.task else None,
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
            )

    # 2. Define status callback helper
    def update_status(
        status_val: str,
        detailed_val: str,
        logs_list: list[str] | None = None,
        time_ms: int | None = None,
        hf_ready: bool = False,
        failure: str | None = None,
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
                execution_time_ms=time_ms,
                gpu_node=submission.gpu_node,
                hf_ready=hf_ready,
                failure_code=failure,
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
                        "execution_time_ms": time_ms,
                        "failure_code": failure,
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
                if time_ms is not None:
                    fields["execution_time_ms"] = time_ms
                if failure is not None:
                    fields["failure_code"] = failure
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
    gpu_id: str | None = None

    # 3. Start evaluation execution
    try:
        # Pre-execution phase (image build / GPU acquisition). The server only
        # stamps executed_at once the container actually starts, so the watchdog
        # clock excludes build/GPU wait time
        update_status(RUNNING, BUILDING_ENV)

        if getattr(task, "evaluation_mode", None) == "file":
            # File submissions go straight to the score service; one sent here is a misroute
            update_status(
                FAILED,
                INFRA_FAILURE,
                logs_list=["Error: File submissions are scored on the server, not on a worker."],
            )
            return None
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
        temp_dir = tempfile.mkdtemp(dir=workspace_root) if workspace_root else tempfile.mkdtemp()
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
                    _report_runtime_sync_failure(task.id, metadata, ["ERR_TASK_FILE_SYNC_FAILED"])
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
        submission.gpu_node = env.get("HOSTNAME", "local-worker")
        if gpu_required:
            logs.append("Waiting for an available GPU device...")
            try:
                gpu_id = _acquire_gpu(submission_id, gpu_lock_expiry(self_task, run_started))
            except GpuUnavailableError as exc:
                _note_problem("gpu")
                logger.error("No GPU for submission %s: %s", submission_id, exc)
                # The cause goes to the worker log; competitors see a neutral line
                logs.append(
                    "Error: No GPU device could be allocated for this run. This is a platform "
                    "problem and does not count toward your submission limit."
                )
                update_status(FAILED, INFRA_FAILURE, logs_list=logs, failure=GPU_UNAVAILABLE)
                return
            logs.append(f"Acquired GPU device: {gpu_id}")
            submission.gpu_node = f"gpu-worker-device-{gpu_id}"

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
                "Error: Docker is not available on the worker node. Execution blocked for security."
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
            "_main_server_url": metadata.get("main_server_url", "") if metadata else "",
            "_worker_metadata": metadata if metadata and metadata.get("main_server_url") else {},
        }
        from .image_builder import ensure_task_image, task_image_tag

        image_tag = task_image_tag(build_meta)
        build_logs: list[str] = []
        wait = build_wait_budget(
            _time_limits(self_task)[1], time.monotonic() - run_started, time_limit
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
        budget_gb = int(Config.GPU_RAM_PER_TASK_GB if gpu_required else Config.CPU_RAM_PER_TASK_GB)
        budget_mb = budget_gb * 1024
        clamp_factor = Config.RAM_CLAMP_FACTOR

        if ram_limit <= budget_mb:
            pass
        elif ram_limit <= int(budget_mb * clamp_factor):
            logger.warning(
                "Clamping ram_limit from %d MB to %d MB (task needs %d, budget is %d, factor=%.2f)",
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
            # with. Hidden files, labels included, never reach a worker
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

        execution_time_ms = int((end_wall_time - start_wall_time) * 1000)
        failure: str | None = None
        if process_timeout:
            failure = "timeout"
            logs.append(f"TIMEOUT EXPIRED: Executed code exceeded the {time_limit}s limit.")
        elif not os.path.exists(sub_parquet_path):
            # Docker reports 137 (SIGKILL) when the memory limit stops the sandbox
            failure = {0: "missing_output", 137: "memory"}.get(retcode, "runtime_error")
            logs.append(
                "Error: The submission did not generate "
                "'submission.parquet'. Ensure your code saves predictions to this file."
            )
        if failure is not None:
            status = FAILED
            update_status(
                FAILED, FAILED, logs_list=logs, time_ms=execution_time_ms, failure=failure
            )
        else:
            # The server checks and scores the Parquet; labels never reach this worker
            logs.append("The run produced submission.parquet; it is scored on the server.")
            status = EVALUATING
            if not _hand_off_output(
                submission_id, attempt_id, sub_parquet_path, logs, execution_time_ms, metadata, app
            ):
                status = FAILED
                logs.append(
                    "Error: The produced file could not be handed to the server for scoring. "
                    "This is a platform problem and does not count toward your submission limit."
                )
                update_status(FAILED, INFRA_FAILURE, logs_list=logs, time_ms=execution_time_ms)
            else:
                _record_run_outcome(
                    getattr(getattr(self_task, "request", None), "hostname", None), False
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
            update_status(FAILED, INFRA_FAILURE, logs_list=logs_list)
        raise
    finally:
        if gpu_id is not None:
            _release_gpu(gpu_id, submission_id)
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


class GpuUnavailableError(Exception):
    """No GPU device of this worker could be locked for a run."""


def _gpu_lock_key(device: str) -> str:
    return f"gpu:lock:{_WORKER_HOSTNAME}:{device}"


def _acquire_gpu(submission_id: Any, expires_at: float) -> str:
    """Lock one of this worker's GPU devices for a run, or raise; never hand out every GPU."""
    devices = [d.strip() for d in Config.WORKER_GPU_ID.split(",") if d.strip()]
    if not devices:
        raise GpuUnavailableError("This worker has no GPU devices configured (WORKER_GPU_ID).")
    r = get_coordination_client()
    if r is None:
        raise GpuUnavailableError("The GPU locks in Redis are unavailable.")
    deadline = time.monotonic() + Config.GPU_ACQUISITION_TIMEOUT
    try:
        while True:
            for device in devices:
                ttl = max(1, math.ceil(expires_at - time.monotonic()))
                if r.set(_gpu_lock_key(device), str(submission_id), nx=True, ex=ttl):
                    return device
            if time.monotonic() > deadline:
                raise GpuUnavailableError(
                    f"No GPU device became available within {Config.GPU_ACQUISITION_TIMEOUT}s."
                )
            time.sleep(1)
    except redis_lib.RedisError as exc:
        raise GpuUnavailableError("The GPU locks in Redis are unavailable.") from exc


def _release_gpu(device: str, submission_id: Any) -> None:
    """Unlock the device only while this run holds it: an expired lock may be another run's."""
    r = get_coordination_client()
    try:
        if r is not None:
            delete_if_value(r, _gpu_lock_key(device), str(submission_id))
    except redis_lib.RedisError as exc:
        # The lock's TTL frees the device later
        logger.warning("Could not release GPU device %s: %s", device, exc)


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
