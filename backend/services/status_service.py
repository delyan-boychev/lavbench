"""Service status computed from worker heartbeats, Redis markers and the database.

One cached snapshot feeds ``GET /api/status`` (coarse, public), the admin system status
and the jury's projection. It never calls Celery ``inspect`` or nanoColab: every reading
is a heartbeat, a marker some job wrote, a database count or a local disk.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, exists, func, or_

from config import Config
from models import Challenge, Environment, Stage, Submission, Task, db
from services import status_checks as rules
from services.execution import notebook_runs_available
from services.status_checks import (
    CPU_QUEUE,
    GPU_QUEUE,
    BackupReading,
    DiskReading,
    EnvironmentReading,
    EvaluatorFailureReading,
    MachineReading,
    NanoColabReading,
    Readings,
    RedisReading,
    TaskProblemReading,
    epoch_iso,
    iso,
    worst_status,
)
from services.submission_status import (
    ACTIVE_STATUSES,
    EVALUATOR_ERROR,
    FAILED,
    INFRA_FAILURE,
    QUEUED,
    RECEIVED,
    REFUSED,
    RUNNING,
    TERMINAL_STATUSES,
)
from services.task_data import problem_fields
from utils.cache_utils import (
    EVALUATION_PRIORITY_STEPS,
    FETCH_PLATFORM_ERROR_KEY,
    SCORE_QUEUE,
    cache_lock,
    get_cached,
    get_coordination_client,
    get_queue_depths,
    get_redis_client,
    redis_time,
    set_cached,
    worker_problem_key,
)
from utils.dates import utcnow
from utils.version import BUILD_VERSION

logger = logging.getLogger(__name__)

STATUS_CACHE_KEY = "status:system"
# The previous snapshot, kept for _STATUS_LAST_PERIODS cache periods, answers requests
# that miss the cache while another process holds the compute lock
STATUS_LAST_KEY = "status:system:last"
_STATUS_LAST_PERIODS = 10
_STATUS_LOCK_KEY = "lock:status:system"
_STATUS_LOCK_SECONDS = 30
# First-seen time of each alert, and the alert itself so it survives one quiet snapshot
ALERTS_SINCE_KEY = "status:alerts:since"

_WORKER_SPEC_PATTERN = "worker_spec:*"
_RECENT_WINDOW = timedelta(minutes=15)
_DEAD_LETTER_WINDOW = timedelta(hours=24)
_DEAD_LETTER_SCAN = 100

# First-level cache: the last snapshot this process saw, kept for what remains of its
# STATUS_CACHE_SECONDS, so requests do not recompute while the cache Redis is down
_local_lock = threading.Lock()
_local_snapshot: dict[str, Any] | None = None
_local_expires_at = 0.0


def _number(value: Any, cast: type[int] | type[float]) -> Any:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return cast(value)


def _text(value: Any) -> str | None:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value if isinstance(value, str) else None


def _parse_time(value: Any) -> datetime | None:
    """Read an ISO time (naive UTC or with an offset) as naive UTC."""
    text = _text(value)
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.removesuffix("Z"))
    except ValueError:
        return None
    if moment.tzinfo is not None:
        moment = moment.astimezone(UTC).replace(tzinfo=None)
    return moment


def _database_ms() -> float | None:
    """Time a ``SELECT 1``; None when the database is unreachable."""
    started = time.monotonic()
    try:
        db.session.execute(db.text("SELECT 1"))
    except Exception as e:
        logger.warning("Status check: database unreachable: %s", e)
        db.session.rollback()
        return None
    return (time.monotonic() - started) * 1000


def _broker_client() -> Any | None:
    """Return the broker client when it answers PING, otherwise None."""
    client = get_coordination_client()
    if client is None:
        return None
    try:
        client.ping()
    except Exception as e:
        logger.warning("Status check: broker Redis unreachable: %s", e)
        return None
    return client


def _redis_reading(client: Any, *, persistence: bool) -> RedisReading:
    """Memory use and, for the broker, the AOF state; fields stay None if INFO fails."""
    try:
        memory = client.info("memory")
        used, limit = int(memory.get("used_memory", 0)), int(memory.get("maxmemory", 0))
        percent = round(used * 100 / limit, 1) if limit > 0 else None
        if not persistence:
            stats = client.info("stats")
            return RedisReading(percent, evicted_keys=_number(stats.get("evicted_keys"), int))
        info = client.info("persistence")
    except Exception as e:
        logger.warning("Status check: Redis INFO failed: %s", e)
        return RedisReading()
    if int(info.get("aof_enabled", 0)) != 1:
        aof = "off"
    else:
        aof = "ok" if info.get("aof_last_write_status") == "ok" else "failing"
    return RedisReading(percent, aof, loading=int(info.get("loading", 0)) != 0)


def _cache_reading() -> RedisReading | None:
    client = get_redis_client()
    if client is None:
        return None
    try:
        client.ping()
    except Exception as e:
        logger.warning("Status check: cache Redis unreachable: %s", e)
        return None
    return _redis_reading(client, persistence=False)


def _read_worker_specs(client: Any) -> list[tuple[str, dict[str, Any]]]:
    specs: list[tuple[str, dict[str, Any]]] = []
    try:
        for key in client.scan_iter(match=_WORKER_SPEC_PATTERN, count=200):
            raw = client.get(key)
            if not raw:
                continue
            try:
                spec = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if isinstance(spec, dict):
                key_name = key.decode("utf-8") if isinstance(key, bytes) else str(key)
                specs.append((key_name.removeprefix("worker_spec:"), spec))
    except Exception as e:
        logger.warning("Status check: reading worker heartbeats failed: %s", e)
    return specs


def _worker_problems(client: Any, names: list[str]) -> dict[str, dict[str, Any]]:
    """The last platform failure of each worker, read in one MGET."""
    if not names:
        return {}
    try:
        values = client.mget([worker_problem_key(name) for name in names])
    except Exception as e:
        logger.warning("Status check: reading worker problems failed: %s", e)
        return {}
    problems: dict[str, dict[str, Any]] = {}
    for name, raw in zip(names, values, strict=True):
        try:
            problem = json.loads(raw) if raw else None
        except (TypeError, ValueError):
            continue
        if isinstance(problem, dict) and problem.get("code"):
            at = _number(problem.get("at"), float)
            problems[name] = {"code": str(problem["code"]), "at": epoch_iso(at)}
    return problems


def _sandbox(value: Any) -> dict[str, int] | None:
    """A heartbeat's per-run size, or None from a worker too old to report it."""
    if not isinstance(value, dict):
        return None
    size = {key: _number(value.get(key), int) for key in ("memory_gib", "cpu_cores")}
    return size if None not in size.values() else None


def _worker_entry(
    key_name: str, spec: dict[str, Any], now_epoch: float, problem: dict[str, Any] | None
) -> dict[str, Any]:
    last_seen = _number(spec.get("last_seen"), float)
    online = last_seen is not None and now_epoch - last_seen < Config.WORKER_HEARTBEAT_STALE_SECONDS
    version = spec.get("version") if isinstance(spec.get("version"), str) else None
    return {
        "name": str(spec.get("name") or key_name),
        "type": "gpu" if str(spec.get("type", "")).upper() == "GPU" else "cpu",
        "queues": sorted(q for q in spec.get("queues") or [] if isinstance(q, str)),
        "online": online,
        "last_seen": epoch_iso(last_seen),
        "concurrency": _number(spec.get("concurrency"), int),
        "cpu_cores": _number(spec.get("cpu_cores"), int),
        "ram_gb": _number(spec.get("ram_gb"), float),
        "gpu_type": _text(spec.get("gpu_type")) or None,
        "vram_gb": _number(spec.get("vram_gb"), float),
        "cpu_sandbox": _sandbox(spec.get("cpu_sandbox")),
        "gpu_sandbox": _sandbox(spec.get("gpu_sandbox")),
        # A worker on another version (or one too old to report it) misses priority lists
        "priority_steps_match": spec.get("priority_steps") == list(EVALUATION_PRIORITY_STEPS),
        "version": version,
        # Warn only: a worker of another build still evaluates
        "version_match": version == BUILD_VERSION,
        "disk_free_bytes": _number(spec.get("disk_free_bytes"), int),
        "last_problem": problem,
    }


def _queue_entries(client: Any | None, workers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """List the score and evaluation queues plus any queue a live worker reports."""
    live_queues = {q for w in workers if w["online"] for q in w["queues"]}
    listed = rules.listed_queues(notebook_runs_available())
    names = list(listed) + sorted(live_queues - set(listed))
    # With the broker down the depths are unknown, not zero
    depths: dict[str, int | None] = (
        dict(get_queue_depths(names)) if client is not None else dict.fromkeys(names)
    )
    return [
        {
            "name": name,
            "consumers": sum(1 for w in workers if w["online"] and name in w["queues"]),
            "queued": depths.get(name),
        }
        for name in names
    ]


def _submission_counts(now: datetime, slots: int) -> dict[str, Any]:
    # A fetched row waits in the queue from its files' arrival, not from its postmark
    waiting_since = func.coalesce(Submission.queued_at, Submission.created_at)
    grouped = (
        db.session.query(Submission.status, func.count(), func.min(waiting_since))
        .filter(Submission.status.in_(ACTIVE_STATUSES))
        .group_by(Submission.status)
        .all()
    )
    active = {status: count for status, count, _oldest in grouped}
    oldest = {status: first for status, _count, first in grouped}
    oldest_queued, oldest_received = oldest.get(QUEUED), oldest.get(RECEIVED)
    # A row stored without a finish time counts from its creation
    finished_since = func.coalesce(Submission.finished_at, Submission.created_at)
    recent = (
        db.session.query(
            Submission.status, Submission.detailed_status, Submission.failure_code, func.count()
        )
        .filter(
            Submission.status.in_(TERMINAL_STATUSES),
            finished_since >= now - _RECENT_WINDOW,
        )
        .group_by(Submission.status, Submission.detailed_status, Submission.failure_code)
        .all()
    )

    def recent_count(status: str) -> int:
        # A refused file is shown as Refused, not Failed, and counts as neither
        return sum(int(n) for s, d, _, n in recent if s == status and d != REFUSED)

    # A failing evaluator is its task's problem (EVALUATOR_FAILING), not the platform's
    platform_failures = sum(
        int(n)
        for s, d, code, n in recent
        if s == FAILED and d == INFRA_FAILURE and code != EVALUATOR_ERROR
    )

    return {
        "queued": int(active.get(QUEUED, 0)),
        "running": int(active.get(RUNNING, 0)),
        "oldest_queued_seconds": _age_seconds(now, oldest_queued),
        "received": int(active.get(RECEIVED, 0)),
        "oldest_received_seconds": _age_seconds(now, oldest_received),
        "completed_last_15m": recent_count("completed"),
        "failed_last_15m": recent_count(FAILED),
        "failed_infra_last_15m": platform_failures,
        "slots": slots,
    }


def _age_seconds(now: datetime, since: datetime | None) -> int | None:
    return max(0, int((now - since).total_seconds())) if since else None


def _empty_submission_counts(slots: int) -> dict[str, Any]:
    return {
        "queued": 0,
        "running": 0,
        "oldest_queued_seconds": None,
        "received": 0,
        "oldest_received_seconds": None,
        "completed_last_15m": 0,
        "failed_last_15m": 0,
        "failed_infra_last_15m": 0,
        "slots": slots,
    }


def _markers(client: Any) -> dict[str, Any]:
    """Read the backup, scheduler, nanoColab and dead-letter markers in one round trip."""
    from services.environment_service import NANOCOLAB_CONTACT_KEY
    from tasks.task_modules.system import (
        BACKUP_FAILURE_KEY,
        LAST_AUTO_BACKUP_KEY,
        LAST_FULL_BACKUP_KEY,
        SCHEDULER_TICK_KEY,
    )

    try:
        pipe = client.pipeline(transaction=False)
        pipe.get(LAST_AUTO_BACKUP_KEY)
        pipe.get(LAST_FULL_BACKUP_KEY)
        pipe.get(BACKUP_FAILURE_KEY)
        pipe.get(SCHEDULER_TICK_KEY)
        pipe.hgetall(NANOCOLAB_CONTACT_KEY)
        pipe.lrange("dead_letter_queue", 0, _DEAD_LETTER_SCAN - 1)
        pipe.get(FETCH_PLATFORM_ERROR_KEY)
        last_auto, last_full, failure, tick, contact, letters, fetch_error = pipe.execute()
    except Exception as e:
        logger.warning("Status check: reading the status markers failed: %s", e)
        return {}
    try:
        failure_at = _parse_time(json.loads(failure).get("at")) if failure else None
    except (TypeError, ValueError, AttributeError):
        failure_at = None
    tick_text = _text(tick)
    try:
        tick_epoch = float(tick_text) if tick_text else None
    except ValueError:
        tick_epoch = None
    return {
        "last_auto": _parse_time(last_auto),
        "last_full": _parse_time(last_full),
        "failed_at": failure_at,
        "tick": tick_epoch,
        "contact": {_text(k): _text(v) for k, v in (contact or {}).items()},
        "letters": letters or [],
        "fetch_error": _text(fetch_error),
    }


def _dead_letters(letters: list[Any], now: datetime) -> tuple[int, datetime | None]:
    """Entries of the last 24 h (the list is newest first) and the oldest of them."""
    count, oldest = 0, None
    for raw in letters:
        try:
            failed_at = _parse_time(json.loads(raw).get("failed_at"))
        except (TypeError, ValueError, AttributeError):
            continue
        if failed_at is None or now - failed_at > _DEAD_LETTER_WINDOW:
            break
        count, oldest = count + 1, failed_at
    return count, oldest


def _backup_reading(markers: dict[str, Any], now: datetime) -> BackupReading:
    from tasks.task_modules.system import (
        active_competition_count,
        backup_interval,
        required_free_bytes,
    )

    active = active_competition_count(now)
    free = required = None
    try:
        free = shutil.disk_usage(Config.BACKUPS_DIR).free
        required = max(
            required_free_bytes(Config.BACKUPS_DIR, db_only=True),
            required_free_bytes(Config.BACKUPS_DIR, db_only=False),
        )
    except OSError:
        pass
    return BackupReading(
        last_auto=markers.get("last_auto"),
        last_full=markers.get("last_full"),
        failed_at=markers.get("failed_at"),
        free_bytes=free,
        required_bytes=required,
        interval=backup_interval(active),
        active=active > 0,
    )


def _disks() -> list[DiskReading]:
    """Free space of the uploads and logs disks, each disk once."""
    disks: list[DiskReading] = []
    seen: set[int] = set()
    for name, path in (("uploads", Config.UPLOAD_FOLDER), ("logs", Config.LOG_DIR)):
        try:
            usage = shutil.disk_usage(path)
            device = os.stat(path).st_dev
        except OSError:
            continue
        if device not in seen:
            seen.add(device)
            disks.append(DiskReading(name, usage.free, usage.total))
    return disks


def _environments(now: datetime) -> list[EnvironmentReading]:
    """Enabled environments before their end, from the readiness the sync cached."""
    from services import environment_service as envs

    ids = envs.enabled_environment_ids()
    if not ids:
        return []
    lead = timedelta(hours=Config.NANOCOLAB_AUTO_PUBLISH_LEAD_HOURS)
    readings: list[EnvironmentReading] = []
    for env in Environment.query.filter(Environment.id.in_(ids)).all():
        owner = envs.owner_of(env)
        status = envs.environment_status(env)
        readings.append(
            EnvironmentReading(
                environment_id=str(env.id),
                challenge_id=str(owner.challenge.id),
                challenge_title=str(owner.challenge.title),
                stage_id=str(owner.stage.id) if owner.stage else None,
                stage_title=str(owner.stage.title) if owner.stage else None,
                phase=envs.environment_phase(env, owner),
                state=str(status["state"]),
                fetched_at=iso(_parse_time(status.get("fetched_at"))),
                alert=bool(status["alert"]),
                in_window=owner.start - lead <= now < envs.closes_at(env, owner),
                since=iso(_parse_time(status.get("since"))),
            )
        )
    return sorted(readings, key=lambda e: (e.challenge_title, e.stage_title or ""))


def _machines(now: datetime) -> list[MachineReading]:
    """The compute of every owner with notebook tasks that has not ended, in one query."""
    start = func.coalesce(Stage.start_time, Challenge.start_time)
    end = func.coalesce(Stage.end_time, Challenge.end_time)
    owns_task = or_(
        and_(Environment.stage_id.isnot(None), Task.stage_id == Environment.stage_id),
        and_(Task.challenge_id == Environment.challenge_id, Task.stage_id.is_(None)),
    )
    notebook_tasks = exists().where(owns_task, Task.evaluation_mode == "notebook")
    rows = (
        db.session.query(Environment, Challenge.id, Challenge.title, Stage.title, start)
        .outerjoin(Stage, Environment.stage_id == Stage.id)
        .join(
            Challenge, Challenge.id == func.coalesce(Stage.challenge_id, Environment.challenge_id)
        )
        # A machine nanoColab has not confirmed yet runs nothing
        .filter(
            ~Challenge.is_archived, end > now, notebook_tasks, Environment.cpu_cores.isnot(None)
        )
        .all()
    )
    return [
        MachineReading(
            environment_id=str(env.id),
            challenge_id=str(challenge_id),
            challenge_title=str(challenge_title),
            stage_title=stage_title,
            cpu_cores=int(env.cpu_cores),
            memory_gib=int(env.memory_gib),
            gpu_type=env.gpu_type or None,
            in_window=owner_start <= now,
        )
        for env, challenge_id, challenge_title, stage_title, owner_start in rows
    ]


def _nanocolab_reading(
    markers: dict[str, Any], environments: list[EnvironmentReading]
) -> NanoColabReading | None:
    if not Config.NANOCOLAB_API_URL:
        return None
    contact = markers.get("contact") or {}
    return NanoColabReading(
        ok_at=_parse_time(contact.get("ok_at")),
        unavailable_at=_parse_time(contact.get("unavailable_at")),
        unavailable_error=contact.get("unavailable_error"),
        enabled_count=len(environments),
        open_count=sum(1 for env in environments if env.in_window),
    )


def _task_problems(now: datetime) -> list[TaskProblemReading]:
    """Tasks with readiness problems in competitions that are running or still ahead."""
    rows = (
        db.session.query(Task, Challenge)
        .join(Challenge, Task.challenge_id == Challenge.id)
        .filter(Task.problem_codes.isnot(None), ~Challenge.is_archived, Challenge.end_time > now)
        .all()
    )
    problems: list[TaskProblemReading] = []
    for task, challenge in rows:
        codes = [str(c) for c in task.problem_codes or [] if c]
        if codes:
            problems.append(
                TaskProblemReading(
                    task_id=str(task.id),
                    task_title=str(task.title),
                    challenge_id=str(challenge.id),
                    challenge_title=str(challenge.title),
                    codes=sorted(codes),
                    active_round=challenge.start_time <= now,
                    fields=problem_fields(task, codes),
                )
            )
    return problems


def _evaluator_failures(now: datetime) -> list[EvaluatorFailureReading]:
    """Tasks whose evaluator failed a run in the recent window, with the count."""
    finished_since = func.coalesce(Submission.finished_at, Submission.created_at)
    rows = (
        db.session.query(Task.id, Task.title, Challenge.id, Challenge.title, func.count())
        .select_from(Submission)
        .join(Task, Submission.task_id == Task.id)
        .join(Challenge, Task.challenge_id == Challenge.id)
        .filter(
            Submission.status == FAILED,
            Submission.failure_code == EVALUATOR_ERROR,
            finished_since >= now - _RECENT_WINDOW,
        )
        .group_by(Task.id, Task.title, Challenge.id, Challenge.title)
        .all()
    )
    return [
        EvaluatorFailureReading(
            task_id=str(task_id),
            task_title=str(task_title),
            challenge_id=str(challenge_id),
            challenge_title=str(challenge_title),
            count=int(count),
        )
        for task_id, task_title, challenge_id, challenge_title, count in rows
    ]


def _track_alerts(
    client: Any | None, alerts: list[dict[str, Any]], now: datetime
) -> list[dict[str, Any]]:
    """Give each alert its first-seen time and keep a cleared one for one more snapshot.

    The hash is the only alert state: an alert missing from one snapshot is shown once
    more (Prometheus ``keep_firing_for``), so a brief recovery does not make it flap.
    """
    if client is None:
        return alerts
    try:
        stored = {_text(k): v for k, v in client.hgetall(ALERTS_SINCE_KEY).items()}
    except Exception as e:
        logger.warning("Status check: reading alert times failed: %s", e)
        return alerts
    current = {a["key"] for a in alerts}
    kept: list[dict[str, Any]] = []
    writes: dict[str, str] = {}
    removed: list[str] = []
    for alert in alerts:
        try:
            previous = json.loads(stored.get(alert["key"]) or "null")
        except (TypeError, ValueError):
            previous = None
        if alert["since"] is None:
            alert["since"] = (previous or {}).get("since") or iso(now)
        writes[alert["key"]] = json.dumps({"since": alert["since"], "alert": alert, "missed": 0})
    for key, raw in stored.items():
        if key is None or key in current:
            continue
        try:
            previous = json.loads(raw)
        except (TypeError, ValueError):
            previous = None
        if isinstance(previous, dict) and not previous.get("missed") and previous.get("alert"):
            kept.append(previous["alert"])
            writes[key] = json.dumps({**previous, "missed": 1})
        else:
            removed.append(key)
    try:
        pipe = client.pipeline(transaction=False)
        if writes:
            pipe.hset(ALERTS_SINCE_KEY, mapping=writes)
        if removed:
            pipe.hdel(ALERTS_SINCE_KEY, *removed)
        pipe.execute()
    except Exception as e:
        logger.warning("Status check: storing alert times failed: %s", e)
    return alerts + kept


def compute_system_status() -> dict[str, Any]:
    """Compute a fresh snapshot shaped like ``SystemStatusResponse``."""
    now = utcnow()
    database_ms = _database_ms()
    database_ok = database_ms is not None
    client = _broker_client()
    # Heartbeats carry the broker's clock, so liveness is judged against the same clock
    now_epoch = redis_time(client) if client is not None else time.time()

    specs = _read_worker_specs(client) if client is not None else []
    problems = _worker_problems(client, [name for name, _ in specs]) if client else {}
    workers = sorted(
        (_worker_entry(name, spec, now_epoch, problems.get(name)) for name, spec in specs),
        key=lambda w: w["name"],
    )
    for worker in workers:
        if worker["online"] and not worker["priority_steps_match"]:
            logger.warning(
                "Worker %s runs other queue priorities than this server; update it", worker["name"]
            )
    queues = _queue_entries(client, workers)
    # Runs at once: notebook runs on CPU workers plus score jobs on the score service
    slots = sum(
        w["concurrency"] or 0
        for w in workers
        if w["online"] and {CPU_QUEUE, SCORE_QUEUE} & set(w["queues"])
    )
    submissions = _submission_counts(now, slots) if database_ok else _empty_submission_counts(slots)
    markers = _markers(client) if client is not None else {}
    environments = _environments(now) if database_ok else []
    letters = markers.get("letters")
    uses_workers = notebook_runs_available()

    readings = Readings(
        now=now,
        now_epoch=now_epoch,
        database_ms=database_ms,
        broker=_redis_reading(client, persistence=True) if client is not None else None,
        cache=_cache_reading(),
        workers=workers,
        queues=queues,
        submissions=submissions,
        scheduler_tick=markers.get("tick"),
        backups=_backup_reading(markers, now) if markers and database_ok else None,
        disks=_disks(),
        nanocolab=_nanocolab_reading(markers, environments),
        environments=environments,
        task_problems=_task_problems(now) if database_ok else [],
        evaluator_failures=_evaluator_failures(now) if database_ok else [],
        dead_letters=_dead_letters(letters, now) if letters is not None else None,
        fetch_error=markers.get("fetch_error"),
        server_version=BUILD_VERSION,
        uses_workers=uses_workers,
        machines=_machines(now) if database_ok and uses_workers else [],
    )
    evaluation = rules.evaluate(readings)
    alerts = rules.sort_alerts(_track_alerts(client, evaluation.alerts, now))
    components = evaluation.components
    return {
        "status": worst_status(*(word for word in components.values() if word)),
        "components": components,
        "reasons": evaluation.reasons,
        "checks": evaluation.checks,
        "alerts": alerts,
        "queues": queues,
        "workers": workers,
        "submissions": submissions,
        "workspaces": [
            {
                "challenge_id": env.challenge_id,
                "challenge_title": env.challenge_title,
                "stage_id": env.stage_id,
                "stage_title": env.stage_title,
                "phase": env.phase,
                "state": env.state,
                "fetched_at": env.fetched_at,
                "alert": env.alert,
            }
            for env in environments
        ],
        "server_version": BUILD_VERSION,
        "updated_at": iso(now),
    }


def _snapshot_age_seconds(snapshot: dict[str, Any]) -> float:
    """Seconds since the snapshot was computed, from its ``updated_at``; inf if unreadable."""
    try:
        updated = datetime.fromisoformat(str(snapshot["updated_at"]).removesuffix("Z"))
    except (KeyError, ValueError):
        return float("inf")
    return (utcnow() - updated).total_seconds()


def _local_get() -> dict[str, Any] | None:
    with _local_lock:
        if _local_snapshot is not None and time.monotonic() < _local_expires_at:
            return _local_snapshot
    return None


def _local_put(snapshot: dict[str, Any]) -> None:
    """Keep the snapshot in this process for the rest of its STATUS_CACHE_SECONDS."""
    global _local_snapshot, _local_expires_at
    remaining = Config.STATUS_CACHE_SECONDS - _snapshot_age_seconds(snapshot)
    if remaining <= 0:
        return
    with _local_lock:
        _local_snapshot = snapshot
        _local_expires_at = time.monotonic() + remaining


def system_status() -> dict[str, Any]:
    """Return the snapshot, cached for STATUS_CACHE_SECONDS and computed by one process at a time.

    ``GET /api/status`` needs no login, so a cache miss must not let every request run
    the database aggregates and broker reads at once. The process-local copy answers
    first, also while the cache Redis is down; the shared Redis cache and its lock
    are the second level.
    """
    snapshot = _local_get()
    if snapshot is None:
        snapshot = _shared_status()
        _local_put(snapshot)
    return snapshot


def _shared_status() -> dict[str, Any]:
    """Read the shared snapshot, or compute it under the broker lock.

    A request that misses while another process computes gets the previous snapshot;
    only when there is none does it compute as well, so the endpoint always answers.
    """
    cached: dict[str, Any] | None = get_cached(STATUS_CACHE_KEY)
    if cached is not None:
        return cached
    with cache_lock(_STATUS_LOCK_KEY, ttl=_STATUS_LOCK_SECONDS) as got:
        # The lock holder re-checks, as another process may have stored a snapshot since
        # the miss; a request without the lock falls back to the previous snapshot
        cached = get_cached(STATUS_CACHE_KEY if got else STATUS_LAST_KEY)
        if cached is not None:
            return cached
        snapshot = compute_system_status()
        set_cached(STATUS_CACHE_KEY, snapshot, timeout=Config.STATUS_CACHE_SECONDS)
        set_cached(
            STATUS_LAST_KEY, snapshot, timeout=_STATUS_LAST_PERIODS * Config.STATUS_CACHE_SECONDS
        )
        return snapshot


def live_gpu_types() -> set[str]:
    """The GPU types live workers on the GPU queue report, from the cached snapshot."""
    return {
        w["gpu_type"]
        for w in system_status()["workers"]
        if w["online"] and w["gpu_type"] and GPU_QUEUE in w["queues"]
    }


def server_time() -> str:
    """The server clock with milliseconds, read per request and never cached."""
    return utcnow().isoformat(timespec="milliseconds") + "Z"


def public_status() -> dict[str, Any]:
    """Return the public projection: coarse words and times only."""
    snapshot = system_status()
    return {
        "status": snapshot["status"],
        "components": snapshot["components"],
        "updated_at": snapshot["updated_at"],
        "server_time": server_time(),
    }


def jury_status(snapshot: dict[str, Any], challenge_ids: set[str]) -> dict[str, Any]:
    """Symptoms only: no hosts, checks or backups; workspaces of the given competitions."""
    alerts = [
        alert
        for alert in snapshot["alerts"]
        if alert["code"] in rules.JURY_ALERT_CODES
        or (
            alert["code"] in rules.COMPETITION_ALERT_CODES
            and alert["link"]["challenge_id"] in challenge_ids
        )
    ]
    return {
        "status": snapshot["status"],
        "components": snapshot["components"],
        "reasons": snapshot["reasons"],
        "alerts": alerts,
        "submissions": snapshot["submissions"],
        "workspaces": [w for w in snapshot["workspaces"] if w["challenge_id"] in challenge_ids],
        "updated_at": snapshot["updated_at"],
    }
