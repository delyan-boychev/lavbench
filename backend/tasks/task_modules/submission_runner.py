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
from services import hf_zip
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
    WORKER_CAPACITY,
    predecessors,
    transition,
)
from utils import notebook_driver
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
from utils.notebook_driver import EXIT_KERNEL_START, EXIT_OK, EXIT_OUT_OF_MEMORY, EXIT_USAGE
from utils.version import BUILD_VERSION
from utils.worker_auth import (
    WorkerCapabilityClaimError,
    fetch_submission_capabilities,
)
from utils.worker_utils import (
    COMPETITION_DIR,
    DOWNLOAD_TEMP_PREFIX,
    DRIVER_DIR,
    SANDBOX_ORPHAN_GRACE_SECONDS,
    WORKSPACE_DIR,
    HfCacheError,
    MockModel,
    SandboxStartError,
    StreamingLogList,
    ensure_hf_cache,
    hf_sandbox_mounts,
    joined_log,
    report_status_to_server,
    report_task_problem,
    run_sandbox,
    sandbox_fits,
    sync_task_files_to_assets_cache,
    upload_executed_notebook,
    upload_submission_output,
    use_worker_server_url,
    worker_path_mounts,
)

from .docker_utils import _get_client, check_docker_available
from .environment_image import EnvironmentImageError, ensure_environment_image, note_use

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
KERNEL_FAILED_LINE = (
    "Error: The Python kernel of the environment could not start, so your code did not run. "
    "This is a platform problem, so the run does not count. Submit again."
)
SOLUTION_NOTEBOOK = "solution.ipynb"
SUBMISSION_PARQUET = "submission.parquet"
EXECUTED_NOTEBOOK = "executed.ipynb"
EXECUTED_IN_SANDBOX = f"{WORKSPACE_DIR}/.lavbench/{EXECUTED_NOTEBOOK}"
DRIVER_SOURCE = notebook_driver.__file__
DRIVER_FILE = "notebook_driver.py"
# Driver exits before any student code ran: a platform failure that never counts
DRIVER_PLATFORM_EXITS = frozenset({EXIT_USAGE, EXIT_KERNEL_START})
# The BLAS, OpenMP and NumExpr pools, and Python 3.13's os.cpu_count()
THREAD_VARIABLES = (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "BLIS_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "PYTHON_CPU_COUNT",
)


# What a notebook run executes in, from the dispatch metadata
EXECUTION_KEYS = ("environment_image", "cpu_cores", "memory_gib", "gpu_type")


def local_execution(db_submission: Any) -> dict[str, Any]:
    """A run without worker metadata: the digest recorded at dispatch, its stage's compute."""
    from services.environment_service import environment_for_task

    env = environment_for_task(db_submission.task) if db_submission.task else None
    return {
        "environment_image": db_submission.environment_digest,
        "cpu_cores": env.cpu_cores if env else None,
        "memory_gib": env.memory_gib if env else None,
        "gpu_type": env.gpu_type if env else None,
    }


def sandbox_size(gpu: bool) -> dict[str, int]:
    """The memory (GiB) and CPU cores one sandbox of this worker gets, for a GPU run or not."""
    per_task = (
        Config.GPU_CORES_PER_TASK
        if gpu and Config.GPU_CORES_PER_TASK > 0
        else Config.CPU_CORES_PER_TASK
    )
    return {
        "memory_gib": Config.GPU_RAM_PER_TASK_GB if gpu else Config.CPU_RAM_PER_TASK_GB,
        "cpu_cores": (
            per_task if per_task > 0 else max(1, (os.cpu_count() or 1) - Config.RESERVED_CPU_CORES)
        ),
    }


def _capacity_line(execution: dict[str, Any], size: dict[str, int]) -> str:
    """The log line of a run refused for compute this worker cannot give."""
    gpu = execution["gpu_type"]
    needs = f"{execution['memory_gib']} GiB of memory, {execution['cpu_cores']} CPU cores"
    gives = f"{size['memory_gib']} GiB, {size['cpu_cores']} CPU cores"
    if gpu:
        needs += f" and a {gpu} GPU"
        gives += f" and GPU type {Config.WORKER_GPU_TYPE or 'none'}"
    return (
        f"Error: The stage's notebooks run with {needs}; the worker that took this run gives "
        f"{gives}. This is a platform problem, so the run does not count."
    )


def _report_runtime_sync_failure(
    task_id: int | str, metadata: dict[str, Any] | None, problem_codes: list[str]
) -> None:
    """Arm task problem codes when a runtime asset/labels sync fails (worker mode).

    A broken task becomes "not ready" (403) instead of silently failing every submission.
    No-op in local (non-worker) runs, which have no server to report to.
    """
    _note_problem("sync")
    if not metadata or not metadata.get("main_server_url"):
        return
    report_task_problem(str(task_id), metadata, problem_codes)


def _write_worker_spec(r: Any, worker_name: str, spec: dict[str, Any]) -> dict[str, Any]:
    """Store a copy of the spec stamped with the broker clock as ``last_seen``; return it.

    Copying (instead of mutating the shared dict) keeps the heartbeat thread and
    the reconnect guard from serializing a dict another thread is changing.
    """
    stamped = {**spec, "last_seen": redis_time(r)}
    r.set(worker_spec_key(worker_name), json.dumps(stamped), ex=WORKER_SPEC_TTL_SECONDS)
    return stamped


class RunLayout:
    """A run's directory on the worker, laid out as the student's workspace.

    ``workspace/`` seeds the run's writable ``/workspace``: the task folder with copies of
    the public files and ``solution.ipynb``, plus ``.tmp`` and ``.lavbench``.
    ``competition/<folder>`` is the snapshot of the public files, mounted read-only at
    ``/competition``, and ``driver/`` holds the notebook driver, mounted read-only.
    """

    def __init__(self, run_dir: str, folder: str) -> None:
        self.run_dir = run_dir
        self.folder = folder
        self.competition_dir = os.path.join(run_dir, "competition")
        self.public_dir = os.path.join(self.competition_dir, folder)
        self.seed_dir = os.path.join(run_dir, "workspace")
        self.task_dir = os.path.join(self.seed_dir, folder)
        self.driver_dir = os.path.join(run_dir, "driver")
        self.working_dir = f"{WORKSPACE_DIR}/{folder}"
        for path in (self.public_dir, self.task_dir, self.driver_dir):
            os.makedirs(path, exist_ok=True)
        for name in (".tmp", ".lavbench"):
            os.makedirs(os.path.join(self.seed_dir, name), exist_ok=True)

    def stage(self, cells: list[str], *, with_hf: bool) -> None:
        """Place the public files, the notebook and the driver once the files are synced."""
        for name in sorted(os.listdir(self.public_dir)):
            source = os.path.join(self.public_dir, name)
            os.chmod(source, 0o644)
            if name in (SOLUTION_NOTEBOOK, SUBMISSION_PARQUET) or not os.path.isfile(source):
                continue
            try:
                os.link(source, os.path.join(self.task_dir, name))
            except OSError:
                shutil.copy2(source, os.path.join(self.task_dir, name))
        with open(os.path.join(self.task_dir, SOLUTION_NOTEBOOK), "w", encoding="utf-8") as nb:
            nb.write(notebook_json(cells))
        if with_hf:
            # Mount points for the read-only HF folders inside the read-only /competition
            for name in hf_zip.HF_ROOTS:
                os.makedirs(os.path.join(self.competition_dir, name), exist_ok=True)
        shutil.copy(DRIVER_SOURCE, os.path.join(self.driver_dir, DRIVER_FILE))
        # The sandbox user reads the mounted folders; the run directory stays private
        for path in (self.competition_dir, self.public_dir, self.driver_dir):
            os.chmod(path, 0o755)  # noqa: S103
        os.chmod(os.path.join(self.driver_dir, DRIVER_FILE), 0o644)

    def mounts(self) -> list[tuple[str, str]]:
        return [(self.competition_dir, COMPETITION_DIR), (self.driver_dir, DRIVER_DIR)]

    def command(self, max_notebook_bytes: int) -> list[str]:
        return [
            "python",
            "-I",
            f"{DRIVER_DIR}/{DRIVER_FILE}",
            f"{self.working_dir}/{SOLUTION_NOTEBOOK}",
            EXECUTED_IN_SANDBOX,
            str(max_notebook_bytes),
        ]


def notebook_json(cells: list[str]) -> str:
    """The run's ``solution.ipynb``: the cells in order, each with the id nbformat 4.5 needs."""
    notebook = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {
            "kernelspec": {"name": "python3", "display_name": "Python 3", "language": "python"},
            "language_info": {"name": "python"},
        },
        "cells": [
            {
                "cell_type": "code",
                "id": f"cell-{index + 1}",
                "metadata": {},
                "execution_count": None,
                "outputs": [],
                "source": source,
            }
            for index, source in enumerate(cells)
        ],
    }
    return json.dumps(notebook, ensure_ascii=False, indent=1)


def sandbox_environment(cpus: int) -> dict[str, str]:
    """The run's variables: the workspace's paths and offline flags, threads matching its CPUs."""
    threads = str(cpus)
    environment = {
        "HOME": WORKSPACE_DIR,
        # On the run's volume: the tmpfs /tmp is small and counts toward the memory limit
        "TMPDIR": f"{WORKSPACE_DIR}/.tmp",
        "JOBLIB_TEMP_FOLDER": f"{WORKSPACE_DIR}/.tmp",
        # Images set JUPYTER_PLATFORM_DIRS, which would put the kernel's sockets in /run/user
        "JUPYTER_RUNTIME_DIR": "/tmp/jupyter-runtime",  # noqa: S108
        "HF_HUB_CACHE": f"{COMPETITION_DIR}/models",
        "HF_HUB_OFFLINE": "1",
        "HF_DATASETS_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "PYTHONUNBUFFERED": "1",
    }
    # --cpus is a quota, so the libraries would otherwise start one thread per host core
    environment.update(dict.fromkeys(THREAD_VARIABLES, threads))
    return environment


def run_failure(retcode: int) -> str:
    """The verdict of a run that ended without its Parquet, from the driver's exit status."""
    return {
        EXIT_OK: "missing_output",
        EXIT_OUT_OF_MEMORY: "memory",
        # The driver itself killed by the memory limit
        137: "memory",
    }.get(retcode, "runtime_error")


def _keep_executed_notebook(
    submission_id: Any,
    attempt_id: str | None,
    path: str,
    metadata: dict[str, Any] | None,
    app: Any,
) -> None:
    """Hand the executed notebook to the server for staff; a failure loses only the notebook."""
    if not os.path.isfile(path) or os.path.getsize(path) > Config.EXECUTED_NOTEBOOK_MAX_BYTES:
        return
    try:
        if metadata:
            upload_executed_notebook(metadata, path)
            return
        from services.executed_notebook import keep_executed_notebook

        with app.app_context():
            keep_executed_notebook(submission_id, attempt_id, path)
    except Exception:
        logger.exception("Could not keep the executed notebook of %s", submission_id)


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


def gpu_lock_expiry(self_task: Any, run_started: float) -> float:
    """When the run's GPU lock expires (monotonic): the hard limit it was dispatched with (the
    HF budget included) plus the orphan grace."""
    limits = getattr(getattr(self_task, "request", None), "timelimit", None)
    hard = limits[0] if isinstance(limits, (list, tuple)) and len(limits) == 2 else None
    # The reaper's own grace, so a killed worker's sandbox is gone before its lock expires
    return run_started + float(hard or Config.CELERY_TASK_TIME_LIMIT) + SANDBOX_ORPHAN_GRACE_SECONDS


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

            content = fetch_submission_run_content(metadata)
        except Exception as e:
            logger.exception("Failed to fetch run content for submission %s", submission_id)
            return f"Failed to fetch submission run content: {e}"
        if content is None:
            return "Submission has no code cells to execute."
        metadata["cells"], metadata["folder"] = content["cells"], content["folder"]
        execution: dict[str, Any] = {key: metadata.get(key) for key in EXECUTION_KEYS}
        task = MockModel(
            id=metadata.get("task_id"),
            time_limit_sec=metadata.get("time_limit"),
            hf_zip_sha256=metadata.get("hf_zip_sha256"),
            hf_zip_size=metadata.get("hf_zip_size"),
            hf_unpacked_bytes=metadata.get("hf_unpacked_bytes"),
            evaluation_mode=metadata.get("evaluation_mode") or "notebook",
        )
        challenge = MockModel(
            id=metadata.get("challenge_id"),
            time_limit_sec=metadata.get("time_limit"),
        )
        submission = MockModel(
            id=submission_id,
            task_id=task.id,
            challenge_id=challenge.id,
            cells=metadata["cells"],
            folder=metadata["folder"],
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
            )
            execution = local_execution(db_submission)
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

            from services.submission_service import run_cells, run_folder

            submission = MockModel(
                id=db_submission.id,
                task_id=db_submission.task_id,
                challenge_id=db_submission.challenge_id,
                user_id=db_submission.user_id,
                cells=run_cells(db_submission),
                folder=run_folder(db_submission.task),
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
        # Pre-execution phase (image pull / GPU acquisition). The server only
        # stamps executed_at once the container actually starts, so the watchdog
        # clock excludes pull/GPU wait time
        update_status(RUNNING, BUILDING_ENV)

        if getattr(task, "evaluation_mode", None) == "file":
            # File submissions go straight to the score service; one sent here is a misroute
            update_status(
                FAILED,
                INFRA_FAILURE,
                logs_list=["Error: File submissions are scored on the server, not on a worker."],
            )
            return None
        # Determine resource limits — always enforce the dispatch-time limit so
        # both the runner and the server watchdog share one clock
        time_limit = 300
        if metadata and metadata.get("time_limit"):
            time_limit = int(metadata["time_limit"])
        elif task and task.time_limit_sec is not None:
            time_limit = task.time_limit_sec
        elif challenge and challenge.time_limit_sec is not None:
            time_limit = challenge.time_limit_sec

        # The run's own directory: the seed of /workspace, the task data for /competition
        workspace_root = Config.LAVBENCH_WORKSPACE_DIR
        temp_dir = tempfile.mkdtemp(dir=workspace_root) if workspace_root else tempfile.mkdtemp()
        layout = RunLayout(temp_dir, submission.folder)
        data_dir = layout.public_dir

        # Create logs holder
        logs = StreamingLogList(submission_id)
        logs.append(f"--- Starting execution sandbox at {utcnow()} ---")
        logs.append(f"Time limit: {time_limit} seconds.")

        # The run gets its stage's compute exactly; a worker that cannot give it refuses
        gpu_required = bool(execution["gpu_type"])
        sandbox = sandbox_size(gpu_required)
        if not sandbox_fits(execution, sandbox, Config.WORKER_GPU_TYPE or None):
            _note_problem(WORKER_CAPACITY)
            logs.append(_capacity_line(execution, sandbox))
            update_status(FAILED, INFRA_FAILURE, logs_list=logs, failure=WORKER_CAPACITY)
            return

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

        # Docker and the image come before a GPU is taken, so a long pull holds no GPU
        docker_available = check_docker_available()
        if not docker_available:
            logs.append(
                "Error: Docker is not available on the worker node. Execution blocked for security."
            )
            update_status(FAILED, INFRA_FAILURE, logs_list=logs)
            report_status_to_server(metadata, FAILED, INFRA_FAILURE, logs=logs)
            return

        # The environment nanoColab built, pinned by digest at dispatch
        try:
            image_tag = ensure_environment_image(_get_client(), execution.get("environment_image"))
        except EnvironmentImageError as exc:
            _note_problem("environment_image")
            logs.append(f"Error: The environment image is not available: {exc}")
            update_status(FAILED, INFRA_FAILURE, logs_list=logs)
            report_status_to_server(metadata, FAILED, INFRA_FAILURE, logs=logs)
            return
        note_use(image_tag)
        logs.append(f"Environment image {image_tag} is ready.")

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

        # Update status: Running Inference
        # The task's HF data is ready here, which clears a recorded HF data failure
        update_status(RUNNING, RUNNING_INFERENCE, logs_list=logs, hf_ready=bool(hf_dir))

        start_wall_time = time.time()
        stdout, stderr = "", ""
        process_timeout = False

        cpu_cores = int(execution["cpu_cores"])
        docker_client = _get_client()
        logs.append(
            f"Running {len(submission.cells)} cells of {SOLUTION_NOTEBOOK} in a Python kernel in "
            f"{layout.working_dir}: image={image_tag}, "
            f"memory={execution['memory_gib']} GiB, cpus={cpu_cores}"
        )
        sub_parquet_path = os.path.join(temp_dir, "submission.parquet")
        executed_path = os.path.join(temp_dir, EXECUTED_NOTEBOOK)
        task_id = metadata.get("task_id") if metadata else None
        if task_id:
            # Snapshot the asset cache into the per-run sandbox dir instead of
            # bind-mounting the live cache: the cache is shared and a rebuild
            # re-sync can swap files under a running container. Copying at
            # launch keeps the in-flight run reading the files it started
            # with. Hidden files, labels included, never reach a worker
            assets_dir = os.path.join(Config.TASK_CACHE_DIR, f"task_{task_id}", "data")
            try:
                snapshot_asset_cache(assets_dir, data_dir)
            except OSError:
                logger.warning("Could not snapshot asset cache dir %s", assets_dir)

        layout.stage(submission.cells, with_hf=bool(hf_dir))
        try:
            hf_mounts = hf_sandbox_mounts(docker_client, hf_dir) if hf_dir else []
        except HfCacheError as exc:
            _hf_failed(exc, task, submission_id, metadata, logs)
            update_status(FAILED, INFRA_FAILURE, logs_list=logs)
            if metadata:
                report_status_to_server(metadata, FAILED, INFRA_FAILURE, logs=logs)
            return
        try:
            mounts = [*worker_path_mounts(docker_client, layout.mounts()), *hf_mounts]
            retcode, stdout, stderr, process_timeout = run_sandbox(
                docker_client,
                image_tag,
                command=layout.command(Config.EXECUTED_NOTEBOOK_MAX_BYTES),
                seed_dir=layout.seed_dir,
                seed_target=WORKSPACE_DIR,
                collect_files=[
                    (f"{layout.working_dir}/{SUBMISSION_PARQUET}", sub_parquet_path),
                    (EXECUTED_IN_SANDBOX, executed_path),
                ],
                logs_list=logs,
                time_limit=time_limit,
                mem_limit=f"{int(execution['memory_gib']) * 1024}m",
                cpu_count=cpu_cores,
                working_dir=layout.working_dir,
                environment=sandbox_environment(cpu_cores),
                gpu_id=gpu_id,
                mounts=mounts,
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
        _keep_executed_notebook(submission_id, attempt_id, executed_path, metadata, app)
        failure: str | None = None
        if process_timeout:
            failure = "timeout"
            logs.append(f"TIMEOUT EXPIRED: Executed code exceeded the {time_limit}s limit.")
        elif retcode in DRIVER_PLATFORM_EXITS:
            # The kernel did not start, so no code of the student ran
            _note_problem("kernel")
            logs.append(KERNEL_FAILED_LINE)
            update_status(FAILED, INFRA_FAILURE, logs_list=logs, time_ms=execution_time_ms)
            if metadata:
                report_status_to_server(metadata, FAILED, INFRA_FAILURE, logs=logs)
            return
        elif not os.path.exists(sub_parquet_path):
            failure = run_failure(retcode)
            if failure == "missing_output":
                logs.append(
                    f"Error: The run ended without writing {SUBMISSION_PARQUET} in "
                    f"{submission.folder}/. Make sure a cell saves your predictions there."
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
        vram_gb: float | str = "N/A"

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
            vram_gb = 8.0 if has_gpu else "N/A"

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
            # The server offers a GPU stage only the types its live workers name
            "gpu_type": Config.WORKER_GPU_TYPE or None,
            "ram_gb": ram_gb,
            "vram_gb": vram_gb,
            # What one run gets here; the server warns when no worker fits a stage
            "cpu_sandbox": sandbox_size(gpu=False),
            "gpu_sandbox": sandbox_size(gpu=True),
            "reserved_ram_gb": Config.RESERVED_RAM_GB,
            "reserved_cpu_cores": Config.RESERVED_CPU_CORES,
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
