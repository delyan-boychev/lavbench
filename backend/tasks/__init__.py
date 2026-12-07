"""Celery task definitions and beat schedule for async evaluation and backups."""

from __future__ import annotations

import contextlib
import logging
import os
import time
from datetime import datetime, timedelta
from itertools import chain
from typing import Any, NamedTuple

from celery import Celery
from celery import Task as CeleryTask
from celery.exceptions import Retry, SoftTimeLimitExceeded
from celery.signals import celeryd_init, task_received, worker_process_init, worker_ready
from flask import current_app, has_app_context
from kombu import Queue
from kombu.common import Broadcast
from sqlalchemy.exc import OperationalError

from config import Config
from config.log_config import RemoteShipHandler, setup_logging
from services.submission_status import (
    FAILED,
    INFRA_FAILURE,
    QUEUED,
    RECEIVED,
    RUNNING,
    WORKER_STATUSES,
    predecessors,
    transition,
    worker_may_report,
)
from utils.cache_utils import (
    EVALUATION_PRIORITY_STEPS,
    EVALUATION_QUEUES,
    FETCH_QUEUE,
    SCORE_QUEUE,
)
from utils.dates import utcnow

from .task_modules.submission_runner import (
    BrokerConnectionId,
    connection_id,
    run_notebook_submission,
)
from .task_modules.system import (
    BACKUP_DISPATCH_KEY,
    LAST_AUTO_BACKUP_KEY,
    LAST_FULL_BACKUP_KEY,
    active_competition_count,
    backup_dispatch_ttl,
    backup_interval,
    mark_scheduler_tick,
    record_backup_failure,
    release_backup_dispatch,
    run_docker_prune,
)
from .task_modules.system import (
    run_backup as _do_backup,
)

logger = logging.getLogger(__name__)

# Force UTC for Celery heartbeats to avoid clock drift warnings
# when the host system uses a non-UTC local timezone
os.environ["TZ"] = "UTC"
time.tzset()

# Imported inside an app context means a request handler in the web server, which
# only dispatches tasks: reuse its app and logging instead of building a second app,
# DB engine and celery.log handler in every gunicorn process
DISPATCH_ONLY = has_app_context()

if not DISPATCH_ONLY:
    setup_logging("celery")

# Worker role capabilities (see Config._worker_role). 'server', 'internal' and 'score'
# boot a full app; 'eval' and 'scheduler' run a bare Celery instance (eval reports over
# HTTP, scheduler only dispatches)
HAS_APP = Config.HAS_APP
IS_EVAL_WORKER = Config.IS_EVAL_WORKER
RUNS_EVALUATION = Config.RUNS_EVALUATION
RUNS_INTERNAL = Config.RUNS_INTERNAL
RUNS_SCORING = Config.RUNS_SCORING
RUNS_FETCH = Config.RUNS_FETCH

if RUNS_SCORING and not DISPATCH_ONLY:
    from utils.limited_process import make_non_dumpable

    # Evaluators run as this user: they must not read this process's memory or environment
    make_non_dumpable()

if IS_EVAL_WORKER and Config.WORKER_LOG_SHIP_URL:
    ship_url = Config.WORKER_LOG_SHIP_URL
    from utils.worker_auth import sign_worker_token

    token = sign_worker_token()
    if token:
        root = logging.getLogger()
        root.addHandler(RemoteShipHandler(ship_url, token))

if not HAS_APP:
    celery = Celery(
        "tasks",
        broker=Config.CELERY_BROKER_URL,
        task_serializer="json",
        accept_content=["json"],
    )
    app = None
    db = None
    Submission = None
else:
    from models import Submission, db

    if DISPATCH_ONLY:
        app = current_app._get_current_object()
    else:
        from app import create_app

        app = create_app()
    celery = Celery(
        "tasks",
        broker=app.config["CELERY_BROKER_URL"],
        task_serializer="json",
        accept_content=["json"],
    )


def configure_celery_ssl(celery_app: Celery) -> None:
    broker_url = celery_app.conf.broker_url or ""
    if broker_url.startswith("rediss://"):
        import ssl

        ssl_ca_certs = Config.REDIS_SSL_CA_CERTS or None
        ssl_certfile = Config.REDIS_SSL_CERTFILE or None
        ssl_keyfile = Config.REDIS_SSL_KEYFILE or None
        ssl_cert_reqs_str = Config.REDIS_SSL_CERT_REQS

        ssl_cert_reqs = ssl.CERT_REQUIRED
        if ssl_cert_reqs_str == "none":
            ssl_cert_reqs = ssl.CERT_NONE
        elif ssl_cert_reqs_str == "optional":
            ssl_cert_reqs = ssl.CERT_OPTIONAL

        ssl_opts = {"ssl_cert_reqs": ssl_cert_reqs}
        if ssl_ca_certs:
            ssl_opts["ssl_ca_certs"] = ssl_ca_certs
        if ssl_certfile:
            ssl_opts["ssl_certfile"] = ssl_certfile
        if ssl_keyfile:
            ssl_opts["ssl_keyfile"] = ssl_keyfile

        celery_app.conf.update(broker_use_ssl=ssl_opts)


configure_celery_ssl(celery)

# Jobs that can run for most of an hour, kept off "internal" so the leaderboard never waits
INTERNAL_LONG_QUEUE = "internal_long"

# Per-host upkeep reaches every evaluation host through a fanout exchange, so the
# evaluation queues carry only evaluations (Celery "Routing Tasks > Broadcast")
HOST_MAINTENANCE_QUEUE = "host_maintenance"
HOST_MAINTENANCE_TASKS = ("tasks.prune_docker_images", "tasks.sweep_stale_task_dirs")
_BROADCAST_ROUTE = {
    "queue": HOST_MAINTENANCE_QUEUE,
    "exchange": HOST_MAINTENANCE_QUEUE,
    "routing_key": HOST_MAINTENANCE_QUEUE,
}
LONG_INTERNAL_TASKS = (
    "tasks.run_backup",
    "tasks.sync_environment",
    "tasks.reconcile_nanocolab_events",
    "tasks.sweep_upload_store",
)

# Recycle worker child processes after 50 tasks to reclaim memory from ML model execution
celery.conf.update(
    worker_max_tasks_per_child=50,
    worker_concurrency=Config.CELERY_WORKER_CONCURRENCY,
    worker_prefetch_multiplier=1,  # Never hoard long-running evals per worker
    # Results travel over HTTP and the DB, never through Celery, so no result backend
    task_ignore_result=True,
    task_queues=(
        *(
            Queue(name)  # type: ignore[no-untyped-call]
            for name in (
                "celery",
                "internal",
                INTERNAL_LONG_QUEUE,
                *EVALUATION_QUEUES,
                SCORE_QUEUE,
                FETCH_QUEUE,
            )
        ),
        Broadcast(HOST_MAINTENANCE_QUEUE),  # type: ignore[no-untyped-call]
    ),
    task_routes={
        **{name: {"queue": INTERNAL_LONG_QUEUE} for name in LONG_INTERNAL_TASKS},
        **dict.fromkeys(HOST_MAINTENANCE_TASKS, _BROADCAST_ROUTE),
    },
    broker_transport_options={
        "socket_timeout": Config.CELERY_BROKER_TRANSPORT_OPTIONS["socket_timeout"],
        "socket_connect_timeout": Config.CELERY_BROKER_TRANSPORT_OPTIONS["socket_connect_timeout"],
        "visibility_timeout": Config.CELERY_BROKER_TRANSPORT_OPTIONS["visibility_timeout"],
        # One list per evaluation priority; kombu's default steps put 0 and 1 in one list
        "priority_steps": list(EVALUATION_PRIORITY_STEPS),
        "queue_order_strategy": "priority",
        # Kombu's recommended Redis fanout settings: broadcasts stay within this database
        # and routing key
        "fanout_prefix": True,
        "fanout_patterns": True,
    },
)


@worker_process_init.connect
def _dispose_inherited_db_connections(**kwargs: Any) -> None:
    """Drop pooled DB connections a prefork child inherited from its parent.

    The parent opened them at startup (schema revision check); sharing those
    sockets across processes corrupts the protocol stream. ``close=False`` leaves
    them open for the parent and only resets this child's pool.
    """
    if not HAS_APP or app is None:
        return
    with app.app_context():
        db.engine.dispose(close=False)


@worker_process_init.connect
def _reset_inherited_docker_client(**kwargs: Any) -> None:
    """A forked child must not share the parent's Docker socket; it opens its own."""
    from tasks.task_modules import docker_utils

    docker_utils._client = None


@celeryd_init.connect
def _configure_worker_logging(sender: str, conf: Any, **kwargs: Any) -> None:
    logfmt = f"[{sender}] [%(asctime)s: %(levelname)s/%(processName)s] %(message)s"
    conf.worker_log_format = logfmt
    conf.worker_task_log_format = logfmt


@celeryd_init.connect
def _stale_dir_sweep_on_start(sender: str, conf: Any, **kwargs: Any) -> None:
    """Sweep abandoned task execution dirs once at worker startup.

    Complements the daily ``task-dir-sweep-daily`` beat task: a worker boot is
    the likeliest moment a previous instance was killed and left plaintext in
    its workspace root (see ``worker_utils.run_stale_dir_sweep``). Serialized
    with a file lock so concurrent worker starts don't sweep twice.
    """
    from utils.worker_utils import run_stale_dir_sweep

    lock_path = os.path.join(Config.LAVBENCH_WORKSPACE_DIR or "", ".stale_sweep.lock")
    if not Config.LAVBENCH_WORKSPACE_DIR:
        return
    try:
        import fcntl

        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return
        try:
            removed = run_stale_dir_sweep()
            if removed:
                logger.info("[%s] removed %s stale task dir(s) on startup", sender, removed)
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


# Orphaned sandboxes are swept this often on every evaluation worker
SANDBOX_REAP_INTERVAL_SECONDS = 60


def _reap_sandboxes_forever() -> None:
    import docker

    from utils.worker_utils import reap_orphaned_sandboxes

    # Its own client: the shared one would be inherited by the pool children forked later
    client = None
    while True:
        try:
            client = client or docker.from_env()
            reap_orphaned_sandboxes(client)
        except Exception as e:
            logger.warning("Orphaned sandbox sweep failed: %s", e)
        time.sleep(SANDBOX_REAP_INTERVAL_SECONDS)


@worker_ready.connect
def _start_sandbox_reaper(sender: Any = None, **kwargs: Any) -> None:
    """Sweep sandboxes a killed worker left behind, at start and then every minute."""
    if not RUNS_EVALUATION:
        return
    import threading

    threading.Thread(target=_reap_sandboxes_forever, name="sandbox-reaper", daemon=True).start()


@worker_ready.connect
def _hf_cache_sweep_on_ready(sender: Any = None, **kwargs: Any) -> None:
    """Sweep unused HF caches at startup too: a worker may be down when the daily sweep runs."""
    from utils.worker_utils import run_hf_cache_sweep

    try:
        removed = run_hf_cache_sweep()
    except OSError:
        logger.exception("HF cache sweep on worker start failed")
        return
    if removed:
        logger.info("Removed %s unused Hugging Face cache(s) on startup", removed)


def _delivery_key(attempt_id: str) -> str:
    return f"eval_delivery:{attempt_id}"


def _start_delivery(attempt_id: str | None) -> int:
    """Count this delivery of an attempt (0 when unknown); a normal end clears the count."""
    if not attempt_id:
        return 0
    from utils.cache_utils import get_coordination_client

    r = get_coordination_client()
    if r is None:
        return 0
    try:
        pipe = r.pipeline(transaction=True)
        pipe.incr(_delivery_key(attempt_id))
        pipe.expire(
            _delivery_key(attempt_id),
            Config.CELERY_BROKER_TRANSPORT_OPTIONS["visibility_timeout"] * 2,
        )
        count, _ = pipe.execute()
        return int(count)
    except Exception as e:
        logger.warning("Could not count the delivery of %s: %s", attempt_id, e)
        return 0


def _end_delivery(attempt_id: str | None) -> None:
    if not attempt_id:
        return
    from utils.cache_utils import get_coordination_client

    r = get_coordination_client()
    if r is not None:
        with contextlib.suppress(Exception):
            r.delete(_delivery_key(attempt_id))


def _fail_as_platform_failure(submission_id: Any, metadata: dict[str, Any], message: str) -> None:
    """End a run as ``failed_infra``, reported to the server as its worker."""
    from utils.worker_auth import WorkerCapabilityClaimError, fetch_submission_capabilities
    from utils.worker_utils import report_status_to_server

    try:
        # A redelivered message carries no capabilities yet; a stale attempt has none
        fetch_submission_capabilities(metadata)
    except WorkerCapabilityClaimError as e:
        logger.warning("Cannot report the end of submission %s: %s", submission_id, e)
        return
    report_status_to_server(
        metadata=metadata, status=FAILED, detailed_status=INFRA_FAILURE, logs=message
    )


@celery.task(
    bind=True,
    soft_time_limit=Config.CELERY_TASK_SOFT_TIME_LIMIT,
    time_limit=Config.CELERY_TASK_TIME_LIMIT,
    acks_late=True,
    reject_on_worker_lost=True,
)
def execute_submission(self: CeleryTask, submission_id: Any, metadata: dict[str, Any]) -> Any:
    """Celery task: run a notebook submission in the sandbox and hand its Parquet to the server."""
    from utils.worker_utils import use_worker_server_url

    # A worker's own MAIN_SERVER_URL wins over the server's, which may be unreachable from it
    use_worker_server_url(metadata)
    attempt_id = self.request.id
    deliveries = _start_delivery(attempt_id)
    if deliveries > Config.EVALUATION_MAX_DELIVERIES:
        # Acknowledging ends the redelivery loop of a run that keeps killing its worker
        _fail_as_platform_failure(
            submission_id,
            metadata,
            f"[WORKER LOST] The worker process ended {deliveries - 1} times during this run "
            "(for example out of memory), so it was stopped.",
        )
        _end_delivery(attempt_id)
        return None
    retrying = False
    try:
        return run_notebook_submission(self, submission_id, metadata)
    except Retry:
        retrying = True
        raise
    except SoftTimeLimitExceeded:
        # The sandbox enforces the task's own time limit, so hitting Celery's limit means
        # the time went to waiting for a GPU or building the image: a platform failure
        _fail_as_platform_failure(
            submission_id, metadata, "[TIMEOUT] Celery soft time limit exceeded."
        )
        return None
    except Exception as e:
        from utils.cache_utils import log_dead_letter

        log_dead_letter(
            submission_id,
            task_id=metadata.get("task_id"),
            challenge_id=metadata.get("challenge_id"),
            error=e,
        )
        raise
    finally:
        # Not reached when the process is killed, which is what the count records; a retry is
        # the same run again, so its count carries over
        if not retrying:
            _end_delivery(attempt_id)


# Retries 15, 30, 60 and 120 s apart (3.75 minutes), longer than a managed Postgres failover
SCORE_DB_RETRIES = 4


@celery.task(
    bind=True,
    soft_time_limit=Config.SCORE_SOFT_TIME_LIMIT,
    time_limit=Config.SCORE_TIME_LIMIT,
    acks_late=True,
    reject_on_worker_lost=True,
    # A database outage or failover is retried with the same attempt; the watchdog takes over
    autoretry_for=(OperationalError,),
    max_retries=SCORE_DB_RETRIES,
    retry_backoff=15,
    retry_backoff_max=120,
    # Celery's default jitter picks each delay between 0 and that value, so the retries could
    # all fire within seconds of each other
    retry_jitter=False,
)
def score_submission(self: CeleryTask, submission_id: str) -> Any:
    """Celery task: score one submission on the server, in either mode."""
    if not RUNS_SCORING or app is None:
        return {"skipped": "role_not_score"}
    from services.scoring import end_as_platform_failure, run_score_step

    attempt_id = self.request.id
    deliveries = _start_delivery(attempt_id)
    with app.app_context():
        try:
            if deliveries > Config.EVALUATION_MAX_DELIVERIES:
                # Acknowledging ends the redelivery loop of a job that keeps killing its process
                end_as_platform_failure(
                    submission_id,
                    attempt_id,
                    f"[SCORER LOST] The scoring process ended {deliveries - 1} times while "
                    "scoring this run (for example out of memory), so it was stopped.",
                )
                return None
            return run_score_step(submission_id, attempt_id)
        except SoftTimeLimitExceeded:
            db.session.rollback()
            end_as_platform_failure(
                submission_id, attempt_id, "[TIMEOUT] Scoring exceeded its time limit."
            )
            return None
        except OperationalError:
            db.session.rollback()
            raise
        except Exception:
            db.session.rollback()
            logger.exception("Score job of submission %s failed", submission_id)
            end_as_platform_failure(
                submission_id, attempt_id, "[PLATFORM] Scoring failed on the server."
            )
            return None
        finally:
            _end_delivery(attempt_id)


# Two files of at most NANOCOLAB_EXPORT_MAX_BYTES each fit well within these
FETCH_SOFT_TIME_LIMIT = 240
FETCH_TIME_LIMIT = 300
# Full-jitter backoff from 5 s up to 120 s, about 4.5 minutes in all; the watchdog then sends
# the fetch again every ten minutes
FETCH_MAX_RETRIES = 6
FETCH_BACKOFF_SECONDS = 5
FETCH_BACKOFF_MAX_SECONDS = 120
# nanoColab's Retry-After is unbounded; this cap leaves a retry FETCH_IDLE_SECONDS minus it
# (five minutes) to find a free slot before the watchdog takes it for an ended one
FETCH_MAX_COUNTDOWN_SECONDS = 300


@task_received.connect
def _record_fetch_holder(sender: Any = None, request: Any = None, **kwargs: Any) -> None:
    """Note which worker connection took a fetch, a retry waiting for its countdown included."""
    if request is not None and request.name in FETCH_TASKS:
        from utils.cache_utils import record_fetch_holder

        record_fetch_holder(request.id, request.hostname, connection_id())


@celery.task(
    bind=True,
    soft_time_limit=FETCH_SOFT_TIME_LIMIT,
    time_limit=FETCH_TIME_LIMIT,
    acks_late=True,
    reject_on_worker_lost=True,
    max_retries=FETCH_MAX_RETRIES,
)
def fetch_submission(self: CeleryTask, submission_id: str) -> Any:
    """Celery task: collect a received workspace submission's files from nanoColab.

    A transient failure is retried here, with full-jitter backoff that honours nanoColab's
    Retry-After (the one retry point on this path); after the last retry, or for a failure an
    operator must fix, the row stays received and the watchdog sends the fetch again.
    """
    if not RUNS_FETCH or app is None:
        return {"skipped": "role_not_fetch"}
    from celery.exceptions import MaxRetriesExceededError
    from celery.utils.time import get_exponential_backoff_interval

    from services.submission_fetch import (
        FetchPlatformError,
        FetchRetryError,
        record_platform_error,
        run_fetch_step,
    )
    from utils.cache_utils import record_fetch_started

    attempt_id = self.request.id
    # A delivery may wait for a free slot long after it was taken; the watchdog counts from here
    record_fetch_started(attempt_id)
    deliveries = _start_delivery(attempt_id)
    with app.app_context():
        try:
            if deliveries > Config.EVALUATION_MAX_DELIVERIES:
                # Never failed for the platform's fault: acknowledging ends the loop of a fetch
                # that keeps killing its process, and the watchdog tries again in ten minutes
                logger.error("Fetch of submission %s ended its process repeatedly", submission_id)
                return None
            return run_fetch_step(submission_id, attempt_id)
        except FetchPlatformError as e:
            db.session.rollback()
            logger.error("Fetch of submission %s needs an operator: %s", submission_id, e)
            record_platform_error(str(e))
            return None
        except (FetchRetryError, SoftTimeLimitExceeded, OperationalError) as e:
            db.session.rollback()
            backoff = get_exponential_backoff_interval(
                FETCH_BACKOFF_SECONDS,
                self.request.retries,
                FETCH_BACKOFF_MAX_SECONDS,
                full_jitter=True,
            )
            retry_after = e.retry_after if isinstance(e, FetchRetryError) else None
            countdown = min(max(backoff, retry_after or 0), FETCH_MAX_COUNTDOWN_SECONDS)
            logger.warning("Fetch of submission %s retried in %ss: %s", submission_id, countdown, e)
            try:
                raise self.retry(countdown=countdown) from e
            except MaxRetriesExceededError:
                logger.warning("Fetch of submission %s is left to the watchdog", submission_id)
                return None
        finally:
            # Only a killed process skips this, which is what the count records
            _end_delivery(attempt_id)


@celery.task
def run_backup(auto: bool = True, db_only: bool = False, scheduled_at: str | None = None) -> Any:
    """Celery task: create a pg_dump+uploads tarball backup.

    ``scheduled_at`` is set by ``check_and_backup``; the claim it identifies is
    released however the backup ends, so a failed backup is retried at the next check.
    """
    try:
        if not RUNS_INTERNAL:
            return {"skipped": "role_not_internal"}
        if not app:
            return {"error": "no_app"}
        try:
            return _do_backup(app, auto=auto, db_only=db_only, scheduled_at=scheduled_at)
        except Exception as e:
            record_backup_failure("manual" if not auto else "database" if db_only else "full", e)
            raise
    finally:
        if scheduled_at:
            release_backup_dispatch(scheduled_at)


# The check itself runs every 20 min; the slack keeps beat jitter from skipping a run
_BACKUP_SCHEDULE_SLACK = timedelta(minutes=1)


def _backup_due(last_ts: Any, now: datetime, interval: timedelta) -> bool:
    if isinstance(last_ts, bytes):
        last_ts = last_ts.decode("utf-8")
    if not isinstance(last_ts, str):
        return True
    try:
        last = datetime.fromisoformat(last_ts)
    except ValueError:
        return True
    return now - last >= interval - _BACKUP_SCHEDULE_SLACK


@celery.task
def check_and_backup() -> dict[str, Any]:
    """Celery beat task: schedule automatic backups.

    The database is backed up every 20 min while a contest is active (every 6 h
    otherwise); the uploads folder is included only every
    BACKUP_UPLOADS_INTERVAL_SECONDS, because it dominates the backup size.

    The schedule markers record successful backups only (the backup writes them),
    so a failed backup is retried at the next check. While one is queued or running,
    the dispatch claim keeps further checks from queueing a duplicate.
    """
    if not RUNS_INTERNAL:
        return {"skipped": "role_not_internal"}
    if not app:
        return {"error": "no_app"}
    with app.app_context():
        now = utcnow()
        active_count = active_competition_count(now)

        from utils.cache_utils import get_coordination_client

        result: dict[str, Any] = {"active_competitions": active_count}
        # The markers and the claim prevent duplicate backups, so they live on the
        # broker instance, which never evicts (the cache instance runs volatile-lru)
        r = get_coordination_client()
        if not r:
            return result
        scheduled_at = now.isoformat()
        try:
            interval = backup_interval(active_count)
            if not _backup_due(r.get(LAST_AUTO_BACKUP_KEY), now, interval):
                return result
            uploads_interval = timedelta(seconds=Config.BACKUP_UPLOADS_INTERVAL_SECONDS)
            include_uploads = _backup_due(r.get(LAST_FULL_BACKUP_KEY), now, uploads_interval)
            claimed = r.set(BACKUP_DISPATCH_KEY, scheduled_at, nx=True, ex=backup_dispatch_ttl())
        except Exception as e:
            logger.warning("check_and_backup: backup markers unavailable, skipping: %s", e)
            return result
        if not claimed:
            result["backup"] = "in_progress"
            return result
        try:
            run_backup.delay(auto=True, db_only=not include_uploads, scheduled_at=scheduled_at)
        except Exception:
            release_backup_dispatch(scheduled_at)
            raise
        result["backup"] = "full" if include_uploads else "db_only"

    return result


# Periodic watchdog: marks submissions as failed if stuck in queued/running for too long
# Also recovers results from Redis fallback (workers that completed but couldn't reach the server)
# Runs every 5 minutes. Only the main server process runs this (not remote workers).
@celery.task
def watchdog_stuck_submissions() -> dict[str, Any]:
    """Celery beat task: recover fallback results and time-out stuck submissions."""
    if not RUNS_INTERNAL:
        return {"skipped": "role_not_internal"}
    if not app:
        return {"skipped": "no_app_context"}
    from services.scoring import resend_score_job
    from utils.metadata import HANDOFF_SECONDS

    mark_scheduler_tick()
    with app.app_context():
        affected_challenge_ids: set[Any] = set()
        # (id, status, is_baseline) of each submission this run ended; settled after the commit
        ended: list[tuple[Any, str, bool]] = []
        r = None
        try:
            from utils.cache_utils import get_coordination_client

            r = get_coordination_client()
        except Exception as e:
            logger.error("Watchdog: Redis connection error: %s", e)
        if not r:
            return {"error": "redis_unavailable"}

        # 1. Recover fallback results from Redis (workers that finished but couldn't reach server)
        recovered = 0
        for sub_id, challenge_id, is_baseline, fb in _owned_fallbacks(r):
            if _apply_fallback(sub_id, fb):
                recovered += 1
                if challenge_id:
                    affected_challenge_ids.add(challenge_id)
                ended.append((sub_id, fb["status"], is_baseline))

        # 2. Time out stuck submissions with dynamic per-task timeout
        lost = _lost_messages()
        timed_out_candidates = Submission.query.filter(
            Submission.status.in_(WORKER_STATUSES),
            Submission.executed_at.is_(None),
        ).yield_per(500)
        # Also check running submissions with executed_at set
        running_candidates = Submission.query.filter(
            Submission.status == RUNNING,
            Submission.executed_at.isnot(None),
        ).yield_per(500)
        now = utcnow()
        # (id, status read, attempt, challenge, is_baseline, reason); failed after the scan
        overdue: list[tuple[Any, str, str | None, Any, bool, str]] = []
        # Score jobs whose message was lost, which are sent again before they fail
        rescorable: set[Any] = set()
        # Chain() streams both queries lazily (yield_per) without materializing
        for sub in chain(timed_out_candidates, running_candidates):
            # The runner enforces the time limit inside the sandbox, so a run still
            # going at 1.5x the limit means its worker was lost; like a submission no
            # worker ever took, that is the platform's failure and costs no quota
            if sub.queue_name == SCORE_QUEUE:
                score_reason = _score_overdue(sub, now, lost)
                if score_reason is None:
                    continue
                reason = score_reason
                # A job that ran past its hard limit would only do so again, so it ends now
                if sub.id in lost:
                    rescorable.add(sub.id)
            elif sub.executed_at and sub.time_limit_snapshot is None:
                # Dispatch records the limit on every run, so its absence is a platform bug
                logger.error("Watchdog: running submission %s has no time limit snapshot", sub.id)
                reason = "the run has no time limit recorded at dispatch"
            elif sub.executed_at:
                limit = sub.time_limit_snapshot
                max_runtime = timedelta(seconds=int(limit * 1.5) + HANDOFF_SECONDS)
                if now - sub.executed_at <= max_runtime:
                    continue
                reason = f"worker lost, run time limit ({limit}s) exceeded"
            elif sub.status == QUEUED:
                # A queued run waits however long the queue is, unless its message is gone
                if sub.id not in lost:
                    continue
                reason = "its queue message was lost before a worker took it"
            else:
                if not _claimed_run_overdue(sub, now):
                    continue
                reason = "worker lost before the run started"
            overdue.append(
                (
                    sub.id,
                    sub.status,
                    sub.celery_task_id,
                    sub.challenge_id,
                    bool(sub.is_baseline),
                    reason,
                )
            )

        timeout_count = 0
        rescored = 0
        for sub_id, status, attempt, challenge_id, is_baseline, reason in overdue:
            if sub_id in rescorable:
                try:
                    resent = resend_score_job(sub_id, attempt, status, reason)
                except Exception as e:
                    db.session.rollback()
                    logger.warning("Watchdog: could not resend the score job of %s: %s", sub_id, e)
                    continue
                if resent:
                    _revoke(attempt)
                    rescored += 1
                    continue
            # Only from the status read: a run that completed or started since keeps going
            if not transition(
                sub_id,
                FAILED,
                from_statuses=(status,),
                detailed_status=INFRA_FAILURE,
                attempt_id=attempt,
            ):
                db.session.rollback()
                continue
            sub = db.session.get(Submission, sub_id)
            sub.logs = (sub.logs or "") + f"\n[WATCHDOG] Submission timed out — {reason}."
            db.session.commit()
            _revoke(attempt)
            from utils.cache_utils import mark_attempt_ended

            mark_attempt_ended(attempt)
            timeout_count += 1
            if challenge_id:
                affected_challenge_ids.add(challenge_id)
            ended.append((sub_id, FAILED, is_baseline))

        if recovered > 0 or timeout_count > 0:
            from utils.cache_utils import invalidate_leaderboard_cache

            for cid in affected_challenge_ids:
                invalidate_leaderboard_cache(cid)
            _settle_ended_submissions(ended)
        return {
            "recovered": recovered,
            "timed_out": timeout_count,
            "rescored": rescored,
        }


@celery.task
def watchdog_stalled_fetches() -> dict[str, Any]:
    """Celery beat task: send a fetch again when no queue or live worker holds its message.

    A received row is never failed for the platform's fault: its fetch is sent again until its
    files arrive or staff end it.
    """
    if not RUNS_INTERNAL:
        return {"skipped": "role_not_internal"}
    if not app:
        return {"skipped": "no_app_context"}
    from services.submission_fetch import resend_fetch

    with app.app_context():
        refetched = 0
        for sub_id, attempt in _stalled_fetches():
            try:
                refetched += int(resend_fetch(sub_id, attempt))
            except Exception as e:
                db.session.rollback()
                logger.warning("Watchdog: could not send the fetch of %s again: %s", sub_id, e)
        return {"refetched": refetched}


def _revoke(attempt: str | None) -> None:
    if not attempt:
        return
    try:
        celery.control.revoke(attempt, terminate=True)
    except Exception as e:
        logger.warning("Watchdog: failed to revoke celery task %s: %s", attempt, e)


def _owned_fallbacks(r: Any) -> list[tuple[Any, Any, bool, dict[str, Any]]]:
    """Active runs with a stored result of their own attempt and worker; others are dropped."""
    import json

    from utils.cache_utils import submission_fallback_key

    found: list[tuple[Any, Any, bool, dict[str, Any]]] = []
    try:
        active = Submission.query.filter(Submission.status.in_(WORKER_STATUSES)).yield_per(100)
        for sub in active:
            fallback_key = submission_fallback_key(sub.id)
            fallback_data = r.get(fallback_key)
            if not fallback_data:
                continue
            try:
                fb = json.loads(fallback_data)
                if not sub.celery_task_id or fb.get("attempt_id") != sub.celery_task_id:
                    logger.warning(
                        "Discarding stale fallback for submission %s (attempt %s)",
                        sub.id,
                        fb.get("attempt_id"),
                    )
                    r.delete(fallback_key)
                    continue
                bound_worker = r.get(f"worker:attempt:{sub.celery_task_id}")
                if isinstance(bound_worker, bytes):
                    bound_worker = bound_worker.decode()
                # The lease expires after WORKER_ATTEMPT_LEASE_TTL without
                # server contact, which is exactly when a worker falls back
                # to Redis; only a lease held by another worker disowns it
                if not fb.get("worker_id") or (
                    bound_worker and fb.get("worker_id") != bound_worker
                ):
                    logger.warning(
                        "Discarding unowned fallback for submission %s (worker %s)",
                        sub.id,
                        fb.get("worker_id"),
                    )
                    r.delete(fallback_key)
                    continue
                fb["attempt_id"] = sub.celery_task_id
                found.append((sub.id, sub.challenge_id, bool(sub.is_baseline), fb))
            except Exception as e:
                logger.error(
                    "Watchdog: failed to read the fallback of submission %s: %s", sub.id, e
                )
    except Exception as e:
        logger.error("Watchdog: Redis connection error: %s", e)
    return found


def _apply_fallback(submission_id: Any, fb: dict[str, Any]) -> bool:
    """Write a worker's stored end of a run if the run is still waiting for it.

    A worker only ever ends a run as failed: a run that produced its Parquet is scored
    on the server, so a stored result never carries a score.
    """
    from utils.cache_utils import get_coordination_client, submission_fallback_key

    fb["status"] = FAILED
    # Only a platform failure keeps its detail; any other stored end is a plain failure
    detailed = INFRA_FAILURE if fb.get("detailed_status") == INFRA_FAILURE else FAILED
    fields: dict[str, Any] = {}
    try:
        if fb.get("execution_time_ms") is not None:
            fields["execution_time_ms"] = int(fb["execution_time_ms"])
        if worker_may_report(fb.get("failure_code"), detailed):
            fields["failure_code"] = fb["failure_code"]
        applied = transition(
            submission_id,
            FAILED,
            from_statuses=predecessors(FAILED),
            detailed_status=detailed,
            attempt_id=fb["attempt_id"],
            fields=fields,
        )
        if applied:
            sub = db.session.get(Submission, submission_id)
            sub.logs = (sub.logs or "") + "\n" + (fb.get("logs") or "")
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        logger.error("Watchdog: failed to recover fallback for submission %s: %s", submission_id, e)
        return False
    # A run that ended otherwise keeps that end; its stored result is stale either way
    r = get_coordination_client()
    if r is not None:
        with contextlib.suppress(Exception):
            r.delete(submission_fallback_key(submission_id))
    return applied


# A queued run is checked against the broker only after this long, never before
LOST_MESSAGE_CHECK_SECONDS = 600
# Received rows the watchdog looks at per cycle, oldest first; the rest wait for the next cycle
STALLED_FETCH_SCAN_LIMIT = 1000
# How often received rows are checked; a fetch sent more recently is left alone, as its row is
# committed before its message is sent
FETCH_CHECK_SECONDS = 60
# A fetch not sent, taken or started for this long has ended without moving its row: a live one
# starts within the longest retry countdown of being taken and ends within its time limit
FETCH_IDLE_SECONDS = 600
# A claimed run that has not started its container after its hard limit was lost with its worker
CLAIM_OVERRUN_SECONDS = 300
# Without a recorded claim time (claimed before this check existed) a run is given a day
UNKNOWN_CLAIM_LIMIT = timedelta(days=1)


def _lost_messages() -> set[Any]:
    """Unclaimed runs sent over ten minutes ago whose message is not in the broker.

    Queued runs of either step, and notebook runs whose Parquet waits for the score service.
    After the cutoff the broker alone decides, so a message consumed without a claim (a
    failed delivery, a crash before the send) ends the run instead of leaving it queued.
    """
    from services.scoring import attempt_sent_at
    from utils.cache_utils import broker_message_ids, get_coordination_client

    cutoff = utcnow() - timedelta(seconds=LOST_MESSAGE_CHECK_SECONDS)
    rows = (
        db.session.query(Submission.id, Submission.celery_task_id, Submission.created_at)
        .filter(
            (Submission.status == QUEUED)
            | ((Submission.status == RUNNING) & (Submission.queue_name == SCORE_QUEUE))
        )
        .all()
    )
    sent = [
        (sid, attempt)
        for sid, attempt, created in rows
        if (attempt_sent_at(attempt) or created) < cutoff
    ]
    # A queued row without an attempt id was never sent, so no worker can take it
    unsent = {sid for sid, attempt in sent if not attempt}
    sent = [(sid, attempt) for sid, attempt in sent if attempt]
    r = get_coordination_client()
    if not sent or r is None:
        return unsent
    queues = (*EVALUATION_QUEUES, SCORE_QUEUE)
    try:
        suspects = _unclaimed(r, sent)
        if suspects:
            in_broker = broker_message_ids(queues)
            suspects = [(sid, a) for sid, a in suspects if a not in in_broker]
        if suspects:
            # Kombu moves a message from its queue to the unacknowledged hash in two steps, so
            # one being taken can be in neither: look again, then at its claim
            in_broker = broker_message_ids(queues)
            suspects = _unclaimed(r, [(sid, a) for sid, a in suspects if a not in in_broker])
    except Exception as e:
        logger.warning("Watchdog: could not check queued messages: %s", e)
        return unsent
    return unsent | {sid for sid, _attempt in suspects}


def _stalled_fetches() -> list[tuple[Any, str | None]]:
    """Received rows sent over a minute ago whose fetch is not waiting on the queue and was
    either taken on a broker connection that is gone or has seen nothing for ten minutes.

    A connection is gone when its worker's heartbeat is stale or names another connection
    (Docker restarted the worker, or its consumer reconnected): kombu leaves the messages it
    held unacknowledged until the visibility timeout (two hours). A fetch that nothing happened
    to for ten minutes was lost, taken without a holder record, out of retries or waiting for an
    operator. The queue is read only when some row needs it.
    """
    from services.scoring import attempt_sent_at
    from utils.cache_utils import broker_waiting_ids, get_coordination_client, redis_time

    cutoff = utcnow() - timedelta(seconds=FETCH_CHECK_SECONDS)
    idle_cutoff = utcnow() - timedelta(seconds=FETCH_IDLE_SECONDS)
    rows = (
        db.session.query(Submission.id, Submission.celery_task_id, Submission.created_at)
        .filter(Submission.status == RECEIVED)
        .order_by(Submission.created_at)
        .limit(STALLED_FETCH_SCAN_LIMIT)
        .all()
    )
    sent = [
        (sid, attempt, (attempt_sent_at(attempt) or created) < idle_cutoff)
        for sid, attempt, created in rows
        if (attempt_sent_at(attempt) or created) < cutoff
    ]
    r = get_coordination_client()
    if not sent or r is None:
        return []
    idle = sent
    try:
        # A message being taken is in no queue until its holder is written a moment later:
        # look twice, the second time only at the rows the first look found
        for _look in range(2):
            now = redis_time(r)
            holders = _fetch_holders(r, [attempt for _sid, attempt, _sent in idle], now)
            idle = [
                (sid, attempt, sent_long_ago)
                for (sid, attempt, sent_long_ago), holder in zip(idle, holders, strict=True)
                if holder.gone
                or (sent_long_ago and (holder.at is None or holder.at < now - FETCH_IDLE_SECONDS))
            ]
            if not idle:
                break
            waiting = broker_waiting_ids((FETCH_QUEUE,))
            idle = [row for row in idle if row[1] not in waiting]
            if not idle:
                break
    except Exception as e:
        logger.warning("Watchdog: could not check received submissions: %s", e)
        return []
    return [(sid, attempt) for sid, attempt, _sent in idle]


class _FetchHolder(NamedTuple):
    # Taken on a broker connection that has since ended, so nothing holds its message
    gone: bool
    # When it was last taken or started, on the broker clock
    at: float | None


def _fetch_holders(r: Any, attempts: list[str | None], now: float) -> list[_FetchHolder]:
    """What each attempt's holder record says, read in two round trips."""
    import json

    from utils.cache_utils import fetch_holder_key, heartbeat_is_fresh, worker_spec_key

    pipe = r.pipeline(transaction=False)
    for attempt in attempts:
        pipe.hmget(fetch_holder_key(attempt), "worker", "connection", "at")
    records = [
        [value.decode() if isinstance(value, bytes) else value for value in record]
        for record in pipe.execute()
    ]
    workers = sorted({worker for worker, connection, _at in records if worker and connection})
    specs = r.mget([worker_spec_key(w) for w in workers]) if workers else []
    live: dict[str, Any] = {}
    for worker, raw in zip(workers, specs, strict=True):
        spec = json.loads(raw) if raw else {}
        if heartbeat_is_fresh(spec.get("last_seen"), now):
            live[worker] = spec.get("connection_id")
    return [
        _FetchHolder(
            bool(worker and connection) and live.get(worker) != connection,
            float(at) if at else None,
        )
        for worker, connection, at in records
    ]


def _unclaimed(r: Any, runs: list[tuple[Any, str]]) -> list[tuple[Any, str]]:
    """The (submission, attempt) pairs whose attempt no worker has claimed, in one round trip."""
    from utils.cache_utils import attempt_claimed_key

    if not runs:
        return []
    pipe = r.pipeline(transaction=False)
    for _sid, attempt in runs:
        pipe.exists(attempt_claimed_key(attempt))
    claimed = pipe.execute()
    return [run for run, is_claimed in zip(runs, claimed, strict=True) if not is_claimed]


def _claimed_at(attempt_id: str | None) -> float | None:
    from utils.cache_utils import attempt_claimed_key, get_coordination_client

    r = get_coordination_client()
    if r is None or not attempt_id:
        return None
    with contextlib.suppress(Exception):
        raw = r.get(attempt_claimed_key(attempt_id))
        return float(raw) if raw else None
    return None


def _score_overdue(sub: Any, now: datetime, lost: set[Any]) -> str | None:
    """Why a run waiting for or in its score job has failed, or None while it may go on.

    A job waits in the score queue however long the queue is, unless its message is gone;
    once the score service took it, it ends within its own hard time limit.
    """
    from services.scoring import score_time_limits

    # The claim moves a row to running, so a queued one needs no Redis lookup per scan
    claimed_at = None if sub.status == QUEUED else _claimed_at(sub.celery_task_id)
    if claimed_at is None:
        if sub.id in lost:
            return "its scoring message was lost before the score service took it"
        return None
    _soft, hard = score_time_limits(sub.task)
    if now.timestamp() - claimed_at <= hard + CLAIM_OVERRUN_SECONDS:
        return None
    return f"score service lost, scoring time limit ({hard}s) exceeded"


def _claimed_run_overdue(sub: Any, now: datetime) -> bool:
    """A claimed run whose container never started within its hard time limit."""
    from utils.metadata import hf_prep_seconds

    claimed_at = _claimed_at(sub.celery_task_id)
    if claimed_at is None:
        return bool(now - sub.created_at > UNKNOWN_CLAIM_LIMIT)
    hf_size = sub.task.hf_zip_size if sub.task else None
    limit = Config.CELERY_TASK_TIME_LIMIT + hf_prep_seconds(hf_size) + CLAIM_OVERRUN_SECONDS
    return bool(now.timestamp() - claimed_at > limit)


def _settle_ended_submissions(ended: list[tuple[Any, str, bool]]) -> None:
    """Signal final statuses, then settle ended baselines; called after the watchdog commits."""
    from services.baseline_service import apply_baseline_outcome
    from utils.sse_utils import publish_submission_status

    for submission_id, status, is_baseline in ended:
        publish_submission_status(submission_id, status)
        if not is_baseline:
            continue
        try:
            sub = db.session.get(Submission, submission_id)
            if sub is not None:
                apply_baseline_outcome(sub)
        except Exception as e:
            db.session.rollback()
            logger.warning("Watchdog: failed to settle submission %s: %s", submission_id, e)


@celery.task
def recalculate_dirty_leaderboards() -> dict[str, Any]:
    """Celery beat task: rebuild leaderboard cache for challenges marked as dirty."""
    if not RUNS_INTERNAL:
        return {"skipped": "role_not_internal"}
    if not app:
        return {"skipped": "no_app_context"}

    from utils.cache_utils import (
        clear_dirty_leaderboard_version,
        get_coordination_client,
        get_dirty_leaderboard_versions,
    )

    r = get_coordination_client()
    if not r:
        return {"error": "redis_unavailable"}
    mark_scheduler_tick()

    try:
        dirty_versions = get_dirty_leaderboard_versions(r)
        if not dirty_versions:
            return {"recalculated": 0}

        recalculated_count = 0

        from models import Challenge
        from services.leaderboard_service import rebuild_leaderboard
        from utils.sse_utils import publish_leaderboard_update

        with app.app_context():
            for cid, dirty_version in dirty_versions.items():
                try:
                    challenge = db.session.get(Challenge, cid)
                    if not challenge:
                        clear_dirty_leaderboard_version(r, cid, dirty_version)
                        continue

                    if not rebuild_leaderboard(cid):
                        # Another rebuild holds the lock; keep the marker for the next run
                        continue

                    # The only publisher of leaderboard SSE updates
                    publish_leaderboard_update(cid)
                    clear_dirty_leaderboard_version(r, cid, dirty_version)
                    recalculated_count += 1
                except Exception as e:
                    logger.error("recalculate_dirty_leaderboards: failed for %s: %s", cid, e)

        return {"recalculated": recalculated_count}
    except Exception as e:
        logger.error("recalculate_dirty_leaderboards failed: %s", e)
        return {"error": str(e)}


@celery.task
def sync_environments() -> dict[str, Any]:
    """Celery beat task: queue one sync per environment with workspaces or a build to follow."""
    if not RUNS_INTERNAL:
        return {"skipped": "role_not_internal"}
    if not app:
        return {"skipped": "no_app_context"}

    from services.environment_service import enabled_environment_ids, nanocolab_enabled
    from services.nanocolab_limits import refresh_limits
    from utils.cache_utils import cache_lock

    interval = Config.NANOCOLAB_SYNC_INTERVAL_SECONDS
    with app.app_context():
        if not nanocolab_enabled():
            return {"skipped": "nanocolab_disabled"}
        with cache_lock("nanocolab_sync", ttl=interval) as got:
            if not got:
                return {"skipped": "locked"}
            ids = enabled_environment_ids()
            for environment_id in ids:
                sync_environment.apply_async(args=[environment_id], expires=interval)
            # Validation reads the limits only from the cache, so keep it within nanoColab's max-age
            refresh_limits()
    return {"queued": len(ids)}


# Listing every event of the API key is heavier than a sync tick, so it runs less often
NANOCOLAB_RECONCILE_SECONDS = 600.0


@celery.task
def reconcile_nanocolab_events() -> dict[str, Any]:
    """Celery beat task: cancel nanoColab events whose stage or competition LavBench deleted."""
    if not RUNS_INTERNAL:
        return {"skipped": "role_not_internal"}
    if not app:
        return {"skipped": "no_app_context"}

    from services.environment_service import nanocolab_enabled, reconcile_events

    with app.app_context():
        if not nanocolab_enabled():
            return {"skipped": "nanocolab_disabled"}
        try:
            return dict(reconcile_events())
        except Exception:
            db.session.rollback()
            logger.exception("nanoColab event reconciliation failed")
            return {"result": "error"}


@celery.task
def run_due_baseline(task_id: str, token: str) -> str:
    """Celery task: the debounced baseline run of a changed task (see ``schedule_baseline``)."""
    if not app:
        return "no_app_context"
    from services.baseline_service import run_due_baseline as run_due

    with app.app_context():
        try:
            return run_due(task_id, token)
        except Exception:
            db.session.rollback()
            logger.exception("Debounced baseline of task %s failed", task_id)
            return "error"


@celery.task
def sweep_upload_store() -> dict[str, Any]:
    """Celery beat task: dead upload temps, unlisted task files and unused HF ZIPs."""
    if not RUNS_INTERNAL:
        return {"skipped": "role_not_internal"}
    if not app:
        return {"skipped": "no_app_context"}
    from services.task_data import sweep_upload_store as sweep

    with app.app_context():
        return dict(sweep())


# Room to build and upload a 2 GiB package, while the hard limit stays under the sync lock TTL
ENVIRONMENT_SYNC_SOFT_TIME_LIMIT = 3000
ENVIRONMENT_SYNC_TIME_LIMIT = 3300


@celery.task(
    soft_time_limit=ENVIRONMENT_SYNC_SOFT_TIME_LIMIT, time_limit=ENVIRONMENT_SYNC_TIME_LIMIT
)
def sync_environment(environment_id: str) -> dict[str, Any]:
    """Celery task: package, push and refresh one nanoColab environment."""
    if not RUNS_INTERNAL:
        return {"skipped": "role_not_internal"}
    if not app:
        return {"skipped": "no_app_context"}

    from services.environment_service import sync_environment as run_sync

    with app.app_context():
        try:
            return {"result": run_sync(environment_id)}
        except Exception:
            db.session.rollback()
            logger.exception("Environment sync failed for %s", environment_id)
            return {"result": "error"}


# Celery Beat schedule for periodic tasks
# watchdog_stuck_submissions: checks for stuck submissions every 5 minutes
# watchdog_stalled_fetches: checks received rows every minute
# Start with: celery -A tasks.celery beat -l info
@celery.task
def prune_docker_images() -> dict[str, str]:
    """Celery task: prune unused Docker images/layers on worker nodes."""
    return run_docker_prune()


@celery.task
def sweep_stale_task_dirs() -> dict[str, Any]:
    """Celery task: remove abandoned task execution dirs left behind by
    killed/restarted workers (see ``worker_utils.run_stale_dir_sweep``)."""
    from utils.worker_utils import run_hf_cache_sweep, run_stale_dir_sweep

    return {"removed": run_stale_dir_sweep(), "hf_caches_removed": run_hf_cache_sweep()}


def _beat_entry(task: str, every_seconds: float, queue: str) -> dict[str, Any]:
    """Schedule a periodic task whose message expires before the next run is sent.

    Runs that wait behind slow work (or on a queue with no consumer) are dropped
    instead of piling up and executing back to back.
    """
    route = _BROADCAST_ROUTE if queue == HOST_MAINTENANCE_QUEUE else {"queue": queue}
    return {
        "task": task,
        "schedule": every_seconds,
        "options": {**route, "expires": every_seconds * 0.75},
    }


celery.conf.beat_schedule = {
    "watchdog-every-5m": _beat_entry("tasks.watchdog_stuck_submissions", 300.0, "internal"),
    "fetch-watchdog-every-1m": _beat_entry(
        "tasks.watchdog_stalled_fetches", float(FETCH_CHECK_SECONDS), "internal"
    ),
    "backup-check-every-20m": _beat_entry("tasks.check_and_backup", 1200.0, "internal"),
    "recalculate-dirty-leaderboards-every-20s": _beat_entry(
        "tasks.recalculate_dirty_leaderboards", 20.0, "internal"
    ),
    "nanocolab-sync": _beat_entry(
        "tasks.sync_environments", float(Config.NANOCOLAB_SYNC_INTERVAL_SECONDS), "internal"
    ),
    "nanocolab-reconcile": _beat_entry(
        "tasks.reconcile_nanocolab_events", NANOCOLAB_RECONCILE_SECONDS, INTERNAL_LONG_QUEUE
    ),
    "docker-prune-weekly": _beat_entry(
        "tasks.prune_docker_images", 604800.0, HOST_MAINTENANCE_QUEUE
    ),
    "task-dir-sweep-daily": _beat_entry(
        "tasks.sweep_stale_task_dirs", 86400.0, HOST_MAINTENANCE_QUEUE
    ),
    "upload-store-sweep-daily": _beat_entry(
        "tasks.sweep_upload_store", 86400.0, INTERNAL_LONG_QUEUE
    ),
}

# Role-gated task registration. 'internal' workers handle only system tasks, 'eval'
# workers only notebook runs, 'score' workers only score jobs; the main server runs all
INTERNAL_TASKS = {
    "tasks.check_and_backup",
    "tasks.recalculate_dirty_leaderboards",
    "tasks.run_backup",
    "tasks.sync_environment",
    "tasks.sync_environments",
    "tasks.reconcile_nanocolab_events",
    "tasks.run_due_baseline",
    "tasks.sweep_upload_store",
    "tasks.watchdog_stuck_submissions",
    "tasks.watchdog_stalled_fetches",
}
# Every consumer (re)connect gets a new id, published in the heartbeat (Celery "Bootsteps")
celery.steps["consumer"].add(BrokerConnectionId)
EVALUATION_TASKS = {
    "tasks.execute_submission",
    "tasks.prune_docker_images",
}
SCORING_TASKS = {"tasks.score_submission"}
FETCH_TASKS = {"tasks.fetch_submission"}

if not RUNS_SCORING:
    for tname in SCORING_TASKS:
        with contextlib.suppress(KeyError):
            celery.tasks.unregister(tname)
if not RUNS_FETCH:
    for tname in FETCH_TASKS:
        with contextlib.suppress(KeyError):
            celery.tasks.unregister(tname)
if not RUNS_EVALUATION:
    for tname in EVALUATION_TASKS:
        with contextlib.suppress(KeyError):
            celery.tasks.unregister(tname)
if not RUNS_INTERNAL:
    for tname in INTERNAL_TASKS:
        with contextlib.suppress(KeyError):
            celery.tasks.unregister(tname)
