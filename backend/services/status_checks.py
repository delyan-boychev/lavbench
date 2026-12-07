"""Status rules: pure functions from readings to components, checks and alerts.

``status_service`` gathers the readings (heartbeats, markers, database counts); this
module only decides, so every threshold is testable without Redis or a database.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, get_args

from config import Config
from schemas.responses.status import StatusWord
from utils.cache_utils import EVALUATION_QUEUES, SCORE_QUEUE
from utils.worker_utils import sandbox_fits

GIB = 1024**3
# Notebook runs; listed only on a platform with evaluation workers
CPU_QUEUE, GPU_QUEUE = EVALUATION_QUEUES
INTERNAL_QUEUE = "internal"
INTERNAL_LONG_QUEUE = "internal_long"
STATUS_ORDER: tuple[str, ...] = get_args(StatusWord)
DATABASE_SLOW_MS = 500
BROKER_MEMORY_WARN_PERCENT = 80
SERVER_DISK_ERROR_BYTES = GIB
SERVER_DISK_WARN_RATIO = 0.10
# A backlog with no finished run in this window is stuck, not busy
STUCK_SECONDS = 15 * 60
RECENT_MINUTES = 15
NANOCOLAB_UNREACHABLE_SECONDS = 180
# Codes the jury sees, besides the COMPETITION_ALERT_CODES of its own competitions
JURY_ALERT_CODES = frozenset(
    {
        "SCORING_NO_SCORER",
        "SCORING_NO_CPU_WORKER",
        "SCORING_STUCK",
        "SCORING_DELAYED",
        "PLATFORM_FAILURES",
        "FILES_NOT_COLLECTED",
    }
)
COMPETITION_ALERT_CODES = frozenset(
    {
        "ENVIRONMENT_PROBLEM",
        "ENVIRONMENT_OVERDUE",
        "ENVIRONMENT_SLOW",
        "ENVIRONMENT_NO_WORKER",
        "TASK_PROBLEM",
        "EVALUATOR_FAILING",
    }
)

Params = dict[str, str | int | float | None]


@dataclass(frozen=True)
class RedisReading:
    memory_percent: float | None = None
    aof: str | None = None  # "ok", "failing" or "off"
    loading: bool = False
    evicted_keys: int | None = None


@dataclass(frozen=True)
class BackupReading:
    last_auto: datetime | None
    last_full: datetime | None
    failed_at: datetime | None
    free_bytes: int | None
    required_bytes: int | None
    interval: timedelta
    active: bool


@dataclass(frozen=True)
class DiskReading:
    name: str
    free_bytes: int
    total_bytes: int


@dataclass(frozen=True)
class NanoColabReading:
    ok_at: datetime | None
    unavailable_at: datetime | None
    unavailable_error: str | None
    enabled_count: int
    open_count: int


@dataclass(frozen=True)
class EnvironmentReading:
    environment_id: str
    challenge_id: str
    challenge_title: str
    stage_id: str | None
    stage_title: str | None
    phase: str
    state: str
    fetched_at: str | None
    alert: bool
    in_window: bool
    since: str | None = None


@dataclass(frozen=True)
class MachineReading:
    """The compute a running or coming owner's notebook runs get, from its environment."""

    environment_id: str
    challenge_id: str
    challenge_title: str
    stage_title: str | None
    cpu_cores: int
    memory_gib: int
    gpu_type: str | None
    in_window: bool


@dataclass(frozen=True)
class TaskProblemReading:
    task_id: str
    task_title: str
    challenge_id: str
    challenge_title: str
    codes: list[str]
    active_round: bool
    # The message fields stored with a code (reason, file, values), as the task dict has them
    fields: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class EvaluatorFailureReading:
    task_id: str
    task_title: str
    challenge_id: str
    challenge_title: str
    count: int


@dataclass(frozen=True)
class Readings:
    now: datetime
    now_epoch: float
    database_ms: float | None
    broker: RedisReading | None
    cache: RedisReading | None
    workers: list[dict[str, Any]]
    queues: list[dict[str, Any]]
    submissions: dict[str, Any]
    scheduler_tick: float | None
    backups: BackupReading | None
    disks: list[DiskReading]
    nanocolab: NanoColabReading | None
    environments: list[EnvironmentReading]
    task_problems: list[TaskProblemReading]
    evaluator_failures: list[EvaluatorFailureReading]
    dead_letters: tuple[int, datetime | None] | None
    server_version: str
    # Whether evaluation workers run notebooks here (NOTEBOOK_RUNNER=workers)
    uses_workers: bool = True
    # The last fetch nanoColab refused for a reason only an operator can fix (JSON), if recent
    fetch_error: str | None = None
    machines: list[MachineReading] = field(default_factory=list)


@dataclass
class Evaluation:
    components: dict[str, str | None]
    reasons: dict[str, list[str]]
    checks: dict[str, dict[str, Any] | None]
    alerts: list[dict[str, Any]] = field(default_factory=list)


def worst_status(*statuses: str) -> str:
    """Return the worst status word, ordered as in ``StatusWord``."""
    return max(statuses, key=STATUS_ORDER.index)


def iso(moment: datetime | None) -> str | None:
    """Format a naive UTC datetime as RFC 3339 with a ``Z`` suffix."""
    return None if moment is None else moment.replace(microsecond=0).isoformat() + "Z"


def epoch_iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return iso(datetime.fromtimestamp(epoch, UTC).replace(tzinfo=None))


def _alert(
    code: str,
    severity: str,
    section: str,
    *,
    key: str | None = None,
    params: Params | None = None,
    since: str | None = None,
    challenge_id: str | None = None,
    task_id: str | None = None,
) -> dict[str, Any]:
    return {
        "key": key or code,
        "severity": severity,
        "code": code,
        "params": params or {},
        "since": since,
        "link": {"section": section, "challenge_id": challenge_id, "task_id": task_id},
    }


def _check(status: str, observed: Params | None = None, at: str | None = None) -> dict[str, Any]:
    return {"status": status, "observed": observed or {}, "at": at}


def listed_queues(uses_workers: bool) -> tuple[str, ...]:
    """The queues a status page always lists, even without consumers: the score queue,
    and the evaluation workers' queues on a platform that has them."""
    return (SCORE_QUEUE, *EVALUATION_QUEUES) if uses_workers else (SCORE_QUEUE,)


def _consumers(workers: list[dict[str, Any]], queue: str) -> int:
    return sum(1 for w in workers if w["online"] and queue in w["queues"])


def _gib(value: int) -> float:
    return round(value / GIB, 1)


# ── Website and API ──


def _api(r: Readings, ev: Evaluation) -> str:
    reasons = ev.reasons["api"]
    now = iso(r.now)
    if r.database_ms is None:
        ev.checks["database"] = _check("error", {"response_ms": None}, now)
        ev.alerts.append(_alert("DATABASE_DOWN", "error", "system-status"))
        reasons.append("database_down")
    else:
        slow = r.database_ms > DATABASE_SLOW_MS
        ev.checks["database"] = _check(
            "warning" if slow else "ok", {"response_ms": round(r.database_ms, 1)}, now
        )

    broker = r.broker
    if broker is None or broker.aof == "failing" or broker.loading:
        observed: Params = {} if broker is None else {"aof": broker.aof, "loading": 1}
        ev.checks["broker_redis"] = _check("error", observed, now)
        ev.alerts.append(_alert("BROKER_REDIS_UNHEALTHY", "error", "system-status"))
        reasons.append("broker_unhealthy")
    else:
        memory = broker.memory_percent
        high = memory is not None and memory > BROKER_MEMORY_WARN_PERCENT
        status = "warning" if high or broker.aof == "off" else "ok"
        ev.checks["broker_redis"] = _check(
            status, {"memory_percent": memory, "aof": broker.aof}, now
        )
        if memory is not None and memory > 100 - Config.REDIS_HEALTH_MIN_FREE_PERCENT:
            reasons.append("broker_memory_high")

    if r.cache is None:
        ev.checks["cache_redis"] = _check("warning", {}, now)
        ev.alerts.append(_alert("CACHE_REDIS_DOWN", "warning", "system-status"))
        reasons.append("cache_down")
    else:
        ev.checks["cache_redis"] = _check(
            "ok",
            {"memory_percent": r.cache.memory_percent, "evicted_keys": r.cache.evicted_keys},
            now,
        )

    if {"database_down", "broker_unhealthy"} & set(reasons):
        return "major_outage"
    return "degraded_performance" if reasons else "operational"


# ── Scoring ──


def _scheduler(r: Readings, ev: Evaluation) -> None:
    """Stale tick or missing internal consumers: beat or the internal workers stopped."""
    if r.broker is None:
        ev.checks["scheduler"] = _check("unknown")
        return
    internal = _consumers(r.workers, INTERNAL_QUEUE)
    long_workers = _consumers(r.workers, INTERNAL_LONG_QUEUE)
    age = None if r.scheduler_tick is None else max(0.0, r.now_epoch - r.scheduler_tick)
    stale = Config.STATUS_SCHEDULER_STALE_SECONDS
    observed: Params = {
        "tick_age_seconds": None if age is None else int(age),
        "internal_workers": internal,
        "long_workers": long_workers,
    }
    tick_error = age is None or age > 5 * stale
    tick_warning = tick_error or (age is not None and age > stale)
    if tick_error or internal == 0:
        status = "error"
    elif tick_warning or long_workers == 0:
        status = "warning"
    else:
        status = "ok"
    ev.checks["scheduler"] = _check(status, observed, epoch_iso(r.scheduler_tick))
    if tick_warning:
        ev.alerts.append(
            _alert(
                "SCHEDULER_STALE",
                "error" if tick_error else "warning",
                "system-status",
                params={"minutes": None if age is None else int(age // 60)},
                since=epoch_iso(r.scheduler_tick),
            )
        )
        ev.reasons["scoring"].append("scheduler_stale")
    if internal == 0:
        ev.alerts.append(_alert("INTERNAL_WORKER_DOWN", "error", "system-status"))
        ev.reasons["scoring"].append("internal_worker_down")
    if long_workers == 0:
        ev.alerts.append(_alert("LONG_WORKER_DOWN", "warning", "system-status"))
        ev.reasons["scoring"].append("long_worker_down")


def _scoring(r: Readings, ev: Evaluation) -> str:
    reasons = ev.reasons["scoring"]
    subs = r.submissions
    by_name = {q["name"]: q for q in r.queues}
    finished = subs["completed_last_15m"] + subs["failed_last_15m"]
    oldest = subs["oldest_queued_seconds"]
    status = "operational"

    scorers = by_name.get(SCORE_QUEUE, {}).get("consumers", 0)
    if scorers == 0:
        ev.alerts.append(_alert("SCORING_NO_SCORER", "error", "system-status"))
        reasons.append("no_scorer")
        status = "major_outage"
    cpu_consumers = by_name.get(CPU_QUEUE, {}).get("consumers", 0)
    if r.uses_workers and cpu_consumers == 0:
        # File tasks are still scored; notebook tasks wait for a worker
        ev.alerts.append(_alert("SCORING_NO_CPU_WORKER", "error", "system-status"))
        reasons.append("no_cpu_worker")
        status = worst_status(status, "partial_outage")
    for name in EVALUATION_QUEUES[1:] if r.uses_workers else ():
        queue = by_name.get(name)
        if queue and (queue["queued"] or 0) > 0 and queue["consumers"] == 0:
            ev.alerts.append(
                _alert(
                    "QUEUE_NO_CONSUMER",
                    "error",
                    "system-status",
                    key=f"QUEUE_NO_CONSUMER:{name}",
                    params={"queue": name},
                )
            )
            reasons.append("queue_no_consumer")
            status = worst_status(status, "partial_outage")

    consumers = scorers > 0 and (cpu_consumers > 0 or not r.uses_workers)
    stuck = (
        consumers
        and subs["queued"] > 0
        and finished == 0
        and oldest is not None
        and oldest > STUCK_SECONDS
    )
    if stuck:
        ev.alerts.append(_alert("SCORING_STUCK", "error", "submission-queue"))
        reasons.append("stuck")
        status = worst_status(status, "partial_outage")
    elif oldest is not None and oldest > Config.STATUS_QUEUE_DEGRADED_SECONDS:
        per_minute = finished / RECENT_MINUTES
        drain = math.ceil(subs["queued"] / per_minute) if per_minute > 0 else None
        ev.alerts.append(
            _alert(
                "SCORING_DELAYED",
                "warning",
                "submission-queue",
                params={"minutes": oldest // 60, "drain_minutes": drain},
            )
        )
        reasons.append("delayed")
        status = worst_status(status, "degraded_performance")

    infra = subs["failed_infra_last_15m"]
    threshold = max(
        Config.STATUS_PLATFORM_FAILURE_MIN, Config.STATUS_PLATFORM_FAILURE_RATIO * finished
    )
    if infra > 0 and infra >= threshold:
        ev.alerts.append(
            _alert("PLATFORM_FAILURES", "warning", "submission-queue", params={"count": infra})
        )
        reasons.append("platform_failures")
        status = worst_status(status, "degraded_performance")

    _fetches(r, ev)
    if {"files_not_collected", "fetch_platform_error"} & set(reasons):
        status = worst_status(status, "degraded_performance")

    _scheduler(r, ev)
    if {"scheduler_stale", "internal_worker_down", "long_worker_down"} & set(reasons):
        status = worst_status(status, "degraded_performance")
    return status


def _fetches(r: Readings, ev: Evaluation) -> None:
    """A received submission waits for its files; past 15 minutes something is wrong.

    The alert is on the age of the oldest received row, not the number waiting, because a
    long queue that drains is normal at a deadline (AWS, "Avoiding insurmountable queue
    backlogs").
    """
    reasons = ev.reasons["scoring"]
    oldest = r.submissions.get("oldest_received_seconds")
    if oldest is not None and oldest > STUCK_SECONDS:
        ev.alerts.append(
            _alert(
                "FILES_NOT_COLLECTED",
                "error",
                "submission-queue",
                params={"minutes": oldest // 60, "count": r.submissions.get("received", 0)},
            )
        )
        reasons.append("files_not_collected")
    if r.fetch_error:
        try:
            reason = str(json.loads(r.fetch_error).get("reason") or "")
        except (ValueError, AttributeError):
            reason = ""
        ev.alerts.append(
            _alert(
                "FETCH_PLATFORM_ERROR", "error", "system-status", params={"reason": reason[:200]}
            )
        )
        reasons.append("fetch_platform_error")


# ── Workspaces ──


def _nanocolab(r: Readings, ev: Evaluation) -> bool:
    """Fill the nanoColab check; True while nanoColab is unreachable with a window open."""
    reading = r.nanocolab
    if reading is None:
        ev.checks["nanocolab"] = None
        return False
    ok_age = None if reading.ok_at is None else (r.now - reading.ok_at).total_seconds()
    observed: Params = {
        "ok_age_seconds": None if ok_age is None else int(ok_age),
        "unavailable_at": iso(reading.unavailable_at),
        "unavailable_error": reading.unavailable_error,
    }
    failing = reading.unavailable_at is not None and (
        reading.ok_at is None or reading.unavailable_at > reading.ok_at
    )
    down = (
        failing
        and reading.open_count > 0
        and (ok_age is None or ok_age > NANOCOLAB_UNREACHABLE_SECONDS)
    )
    late = ok_age is None or ok_age > 3 * Config.NANOCOLAB_SYNC_INTERVAL_SECONDS
    status = (
        "ok" if reading.enabled_count == 0 else "error" if down else "warning" if late else "ok"
    )
    ev.checks["nanocolab"] = _check(status, observed, iso(reading.ok_at))
    if down:
        ev.alerts.append(
            _alert("NANOCOLAB_UNREACHABLE", "error", "system-status", since=iso(reading.ok_at))
        )
    return down


def _workspaces(r: Readings, ev: Evaluation) -> str | None:
    down = _nanocolab(r, ev)
    reasons = ev.reasons["workspaces"]
    status = "operational"
    for env in r.environments:
        params: Params = {"challenge": env.challenge_title, "stage": env.stage_title}
        link = {"challenge_id": env.challenge_id}
        if env.state == "problem":
            ev.alerts.append(
                _alert(
                    "ENVIRONMENT_PROBLEM",
                    "error",
                    "competition-mgmt",
                    key=f"ENVIRONMENT_PROBLEM:{env.environment_id}",
                    params=params,
                    **link,
                )
            )
            if env.in_window:
                reasons.append("environment_problem")
                status = worst_status(status, "partial_outage")
        if env.phase == "overdue":
            ev.alerts.append(
                _alert(
                    "ENVIRONMENT_OVERDUE",
                    "error",
                    "competition-mgmt",
                    key=f"ENVIRONMENT_OVERDUE:{env.environment_id}",
                    params=params,
                    **link,
                )
            )
            reasons.append("environment_overdue")
            status = worst_status(status, "partial_outage")
        published = env.phase in ("open", "published")
        if env.in_window and published and (env.alert or env.state == "unknown"):
            ev.alerts.append(
                _alert(
                    "ENVIRONMENT_SLOW",
                    "warning",
                    "competition-mgmt",
                    key=f"ENVIRONMENT_SLOW:{env.environment_id}",
                    params=params,
                    since=env.since,
                    **link,
                )
            )
            reasons.append("environment_slow")
            status = worst_status(status, "degraded_performance")
    if down:
        reasons.append("nanocolab_unreachable")
        status = "major_outage"
    in_window = any(env.in_window for env in r.environments)
    return status if r.nanocolab is not None and in_window else None


# ── Checks that only operators act on ──


def _backups(r: Readings, ev: Evaluation) -> None:
    b = r.backups
    if b is None:
        ev.checks["backups"] = _check("unknown")
        return
    db_age = None if b.last_auto is None else (r.now - b.last_auto).total_seconds()
    full_age = None if b.last_full is None else (r.now - b.last_full).total_seconds()
    interval = b.interval.total_seconds()
    full_interval = Config.BACKUP_UPLOADS_INTERVAL_SECONDS
    failed = b.failed_at is not None
    disk_low = (
        b.free_bytes is not None
        and b.required_bytes is not None
        and b.free_bytes < b.required_bytes
    )
    overdue_error = (db_age is None and b.active) or (db_age is not None and db_age > 3 * interval)
    overdue = (
        overdue_error
        or db_age is None
        or db_age > 2 * interval
        or full_age is None
        or full_age > 2 * full_interval
    )
    observed: Params = {
        "database_age_seconds": None if db_age is None else int(db_age),
        "full_age_seconds": None if full_age is None else int(full_age),
        "free_bytes": b.free_bytes,
        "required_bytes": b.required_bytes,
        "last_failure_at": iso(b.failed_at),
    }
    status = "error" if failed or disk_low or overdue_error else "warning" if overdue else "ok"
    ev.checks["backups"] = _check(status, observed, iso(b.last_auto))
    if failed:
        ev.alerts.append(_alert("BACKUP_FAILED", "error", "backups", since=iso(b.failed_at)))
    if disk_low:
        ev.alerts.append(
            _alert(
                "BACKUP_DISK_LOW",
                "error",
                "backups",
                params={
                    "free_gib": _gib(b.free_bytes or 0),
                    "required_gib": _gib(b.required_bytes or 0),
                },
            )
        )
    if overdue:
        ev.alerts.append(
            _alert(
                "BACKUP_OVERDUE",
                "error" if overdue_error else "warning",
                "backups",
                params={"minutes": None if db_age is None else int(db_age // 60)},
            )
        )


def _server_disk(r: Readings, ev: Evaluation) -> None:
    if not r.disks:
        ev.checks["server_disk"] = _check("unknown")
        return
    warn_bytes = Config.STATUS_DISK_WARN_GIB * GIB
    status = "ok"
    observed: Params = {}
    for disk in r.disks:
        observed[f"{disk.name}_free_bytes"] = disk.free_bytes
        low = (
            disk.free_bytes < warn_bytes
            or disk.free_bytes < SERVER_DISK_WARN_RATIO * disk.total_bytes
        )
        level = "error" if disk.free_bytes < SERVER_DISK_ERROR_BYTES else "warning" if low else "ok"
        if level != "ok":
            ev.alerts.append(
                _alert(
                    "SERVER_DISK_LOW",
                    level,
                    "system-status",
                    key=f"SERVER_DISK_LOW:{disk.name}",
                    params={"disk": disk.name, "free_gib": _gib(disk.free_bytes)},
                )
            )
            status = worst_check(status, level)
    ev.checks["server_disk"] = _check(status, observed, iso(r.now))


def worst_check(*statuses: str) -> str:
    order = ("ok", "unknown", "warning", "error")
    return max(statuses, key=order.index)


def _workers(r: Readings, ev: Evaluation) -> None:
    if r.broker is None:
        ev.checks["workers"] = _check("unknown")
        return
    warn_bytes = Config.STATUS_WORKER_DISK_WARN_GIB * GIB
    status = "ok"
    for w in r.workers:
        name = w["name"]
        if not w["online"]:
            ev.alerts.append(
                _alert(
                    "WORKER_LOST",
                    "warning",
                    "system-status",
                    key=f"WORKER_LOST:{name}",
                    params={"worker": name},
                    since=w["last_seen"],
                )
            )
            status = worst_check(status, "warning")
            continue
        if not w["version_match"]:
            ev.alerts.append(
                _alert(
                    "WORKER_VERSION_MISMATCH",
                    "warning",
                    "system-status",
                    key=f"WORKER_VERSION_MISMATCH:{name}",
                    params={
                        "worker": name,
                        "version": w["version"],
                        "server_version": r.server_version,
                    },
                )
            )
            status = worst_check(status, "warning")
        if not w["priority_steps_match"]:
            ev.alerts.append(
                _alert(
                    "WORKER_PRIORITY_MISMATCH",
                    "error",
                    "system-status",
                    key=f"WORKER_PRIORITY_MISMATCH:{name}",
                    params={"worker": name},
                )
            )
            status = worst_check(status, "error")
        free = w["disk_free_bytes"]
        if free is not None and free < warn_bytes:
            level = "error" if free < GIB else "warning"
            ev.alerts.append(
                _alert(
                    "WORKER_DISK_LOW",
                    level,
                    "system-status",
                    key=f"WORKER_DISK_LOW:{name}",
                    params={"worker": name, "free_gib": _gib(free)},
                )
            )
            status = worst_check(status, level)
        problem = w["last_problem"]
        if problem:
            ev.alerts.append(
                _alert(
                    "WORKER_PROBLEM",
                    "warning",
                    "system-status",
                    key=f"WORKER_PROBLEM:{name}",
                    params={"worker": name, "problem": problem["code"]},
                    since=problem["at"],
                )
            )
    online = [w for w in r.workers if w["online"]]
    ev.checks["workers"] = _check(
        status,
        {
            "online": len(online),
            "known": len(r.workers),
            "slots": r.submissions["slots"],
            "running": r.submissions["running"],
        },
        iso(r.now),
    )


def _serves(worker: dict[str, Any], machine: MachineReading) -> bool:
    """A live worker takes the machine's queue and gives each run its whole compute."""
    gpu = machine.gpu_type is not None
    queue = GPU_QUEUE if gpu else CPU_QUEUE
    size = worker.get("gpu_sandbox" if gpu else "cpu_sandbox")
    if not worker["online"] or queue not in worker["queues"] or size is None:
        return False
    need = {
        "memory_gib": machine.memory_gib,
        "cpu_cores": machine.cpu_cores,
        "gpu_type": machine.gpu_type,
    }
    return sandbox_fits(need, size, worker.get("gpu_type"))


def _machines(r: Readings, ev: Evaluation) -> None:
    """Warn when no live worker can run a stage's notebooks with the stage's compute."""
    if not r.uses_workers or r.broker is None:
        return
    for machine in r.machines:
        if any(_serves(worker, machine) for worker in r.workers):
            continue
        ev.alerts.append(
            _alert(
                "ENVIRONMENT_NO_WORKER",
                "error" if machine.in_window else "warning",
                "competition-mgmt",
                key=f"ENVIRONMENT_NO_WORKER:{machine.environment_id}",
                params={
                    "challenge": machine.challenge_title,
                    "stage": machine.stage_title,
                    "memory_gib": machine.memory_gib,
                    "cpu_cores": machine.cpu_cores,
                    "gpu_type": machine.gpu_type,
                },
                challenge_id=machine.challenge_id,
            )
        )


def _task_problems(r: Readings, ev: Evaluation) -> None:
    for task in r.task_problems:
        for code in task.codes:
            ev.alerts.append(
                _alert(
                    "TASK_PROBLEM",
                    "error" if task.active_round else "warning",
                    "competition-mgmt",
                    key=f"TASK_PROBLEM:{task.task_id}:{code}",
                    params={
                        **{
                            name: value
                            for name, value in task.fields.get(code, {}).items()
                            if value is None or isinstance(value, str | int | float)
                        },
                        "task": task.task_title,
                        "challenge": task.challenge_title,
                        "problem": code,
                    },
                    challenge_id=task.challenge_id,
                    task_id=task.task_id,
                )
            )


def _evaluator_failures(r: Readings, ev: Evaluation) -> None:
    for task in r.evaluator_failures:
        ev.alerts.append(
            _alert(
                "EVALUATOR_FAILING",
                "error",
                "competition-mgmt",
                key=f"EVALUATOR_FAILING:{task.task_id}",
                params={
                    "task": task.task_title,
                    "challenge": task.challenge_title,
                    "count": task.count,
                },
                challenge_id=task.challenge_id,
                task_id=task.task_id,
            )
        )


def _dead_letters(r: Readings, ev: Evaluation) -> None:
    if r.dead_letters is None:
        return
    count, oldest = r.dead_letters
    if count > 0:
        ev.alerts.append(
            _alert(
                "DEAD_LETTERS",
                "warning",
                "submission-queue",
                params={"count": count},
                since=iso(oldest),
            )
        )


def evaluate(r: Readings) -> Evaluation:
    """Apply every rule to one set of readings."""
    ev = Evaluation(
        components={},
        reasons={"api": [], "scoring": [], "workspaces": []},
        checks={},
    )
    ev.components["api"] = _api(r, ev)
    ev.components["scoring"] = _scoring(r, ev)
    ev.components["workspaces"] = _workspaces(r, ev)
    _backups(r, ev)
    _server_disk(r, ev)
    _workers(r, ev)
    _machines(r, ev)
    _task_problems(r, ev)
    _evaluator_failures(r, ev)
    _dead_letters(r, ev)
    ev.reasons = {k: list(dict.fromkeys(v)) for k, v in ev.reasons.items() if v}
    return ev


def sort_alerts(alerts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Errors before warnings, then the oldest first."""
    return sorted(
        alerts,
        key=lambda a: (a["severity"] != "error", a["since"] is None, a["since"] or "", a["key"]),
    )
