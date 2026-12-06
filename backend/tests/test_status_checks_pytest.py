"""Threshold edges of the status rules, from readings to components, checks and alerts."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest

from config import Config
from services import status_checks as rules
from services.status_checks import (
    GIB,
    BackupReading,
    EnvironmentReading,
    EvaluatorFailureReading,
    MachineReading,
    NanoColabReading,
    Readings,
    RedisReading,
    TaskProblemReading,
    evaluate,
    sort_alerts,
)
from services.status_service import jury_status

NOW = datetime(2026, 12, 3, 12, 0, 0)
NOW_EPOCH = 1_796_000_000.0
VERSION = "1.5.0+abc123"


def _worker(name: str, queues: list[str], **extra: Any) -> dict[str, Any]:
    return {
        "name": name,
        "queues": queues,
        "online": True,
        "last_seen": "2026-12-03T12:00:00Z",
        "version": VERSION,
        "version_match": True,
        "priority_steps_match": True,
        "disk_free_bytes": 50 * GIB,
        "last_problem": None,
        **extra,
    }


def _scorer(**extra: Any) -> dict[str, Any]:
    return _worker("score@srv", ["score"], **extra)


def _submissions(**extra: Any) -> dict[str, Any]:
    return {
        "queued": 0,
        "running": 0,
        "oldest_queued_seconds": None,
        "completed_last_15m": 0,
        "failed_last_15m": 0,
        "failed_infra_last_15m": 0,
        "slots": 2,
        **extra,
    }


def _backups(**extra: Any) -> BackupReading:
    values: dict[str, Any] = {
        "last_auto": NOW - timedelta(minutes=5),
        "last_full": NOW - timedelta(hours=1),
        "failed_at": None,
        "free_bytes": 100 * GIB,
        "required_bytes": GIB,
        "interval": timedelta(minutes=20),
        "active": True,
        **extra,
    }
    return BackupReading(**values)


def _readings(**extra: Any) -> Readings:
    workers = extra.pop(
        "workers",
        [
            _worker("cpu@w1", ["cpu_queue", "host_maintenance"]),
            _scorer(),
            _worker("internal@srv", ["celery", "internal"]),
            _worker("long@srv", ["internal_long"]),
        ],
    )
    queues = extra.pop(
        "queues",
        [
            {"name": name, "consumers": rules._consumers(workers, name), "queued": 0}
            for name in rules.listed_queues(extra.get("uses_workers", True))
        ],
    )
    values: dict[str, Any] = {
        "now": NOW,
        "now_epoch": NOW_EPOCH,
        "database_ms": 2.0,
        "broker": RedisReading(memory_percent=10.0, aof="ok"),
        "cache": RedisReading(memory_percent=10.0, evicted_keys=0),
        "workers": workers,
        "queues": queues,
        "submissions": _submissions(),
        "scheduler_tick": NOW_EPOCH - 10,
        "backups": _backups(),
        "disks": [rules.DiskReading("uploads", 100 * GIB, 200 * GIB)],
        "nanocolab": None,
        "environments": [],
        "task_problems": [],
        "evaluator_failures": [],
        "dead_letters": (0, None),
        "server_version": VERSION,
        **extra,
    }
    return Readings(**values)


def _env(**extra: Any) -> EnvironmentReading:
    values: dict[str, Any] = {
        "environment_id": "env-1",
        "challenge_id": "c-1",
        "challenge_title": "Spring round",
        "stage_id": "s-1",
        "stage_title": "Round 1",
        "phase": "open",
        "state": "ready",
        "fetched_at": "2026-12-03T11:59:00Z",
        "alert": False,
        "in_window": True,
        **extra,
    }
    return EnvironmentReading(**values)


def _nanocolab(**extra: Any) -> NanoColabReading:
    values: dict[str, Any] = {
        "ok_at": NOW - timedelta(seconds=30),
        "unavailable_at": None,
        "unavailable_error": None,
        "enabled_count": 1,
        "open_count": 1,
        **extra,
    }
    return NanoColabReading(**values)


def _codes(ev: rules.Evaluation) -> dict[str, str]:
    return {alert["code"]: alert["severity"] for alert in ev.alerts}


def test_healthy_readings_are_operational_without_alerts():
    ev = evaluate(_readings())
    assert ev.components == {"api": "operational", "scoring": "operational", "workspaces": None}
    assert ev.alerts == []
    assert ev.reasons == {}
    assert {name: check["status"] for name, check in ev.checks.items() if check} == {
        "database": "ok",
        "broker_redis": "ok",
        "cache_redis": "ok",
        "scheduler": "ok",
        "backups": "ok",
        "server_disk": "ok",
        "workers": "ok",
    }
    assert ev.checks["nanocolab"] is None


class TestScoring:
    @pytest.mark.parametrize(
        ("offset", "delayed"), [(-1, False), (1, True)], ids=["just-under", "just-over"]
    )
    def test_queue_age_edge(self, offset, delayed):
        oldest = Config.STATUS_QUEUE_DEGRADED_SECONDS + offset
        subs = _submissions(queued=4, oldest_queued_seconds=oldest, completed_last_15m=15)
        ev = evaluate(_readings(submissions=subs))
        assert ("SCORING_DELAYED" in _codes(ev)) is delayed
        assert ev.components["scoring"] == ("degraded_performance" if delayed else "operational")
        if delayed:
            alert = next(a for a in ev.alerts if a["code"] == "SCORING_DELAYED")
            assert alert["params"] == {"minutes": oldest // 60, "drain_minutes": 4}

    def test_old_backlog_without_finished_runs_is_stuck(self):
        subs = _submissions(queued=3, oldest_queued_seconds=rules.STUCK_SECONDS + 1)
        ev = evaluate(_readings(submissions=subs))
        assert _codes(ev) == {"SCORING_STUCK": "error"}
        assert ev.components["scoring"] == "partial_outage"
        assert ev.reasons["scoring"] == ["stuck"]

    def test_old_backlog_with_finished_runs_is_busy(self):
        subs = _submissions(
            queued=3, oldest_queued_seconds=rules.STUCK_SECONDS + 1, completed_last_15m=1
        )
        ev = evaluate(_readings(submissions=subs))
        assert set(_codes(ev)) == {"SCORING_DELAYED"}

    @pytest.mark.parametrize(("infra", "fires"), [(2, False), (3, True)])
    def test_platform_failure_minimum(self, infra, fires):
        subs = _submissions(failed_last_15m=infra, failed_infra_last_15m=infra)
        ev = evaluate(_readings(submissions=subs))
        assert ("PLATFORM_FAILURES" in _codes(ev)) is fires

    def test_platform_failure_ratio_on_a_busy_queue(self):
        # 100 finished runs: the 20 % ratio needs 20 platform failures, not 3
        quiet = _submissions(completed_last_15m=81, failed_last_15m=19, failed_infra_last_15m=19)
        assert "PLATFORM_FAILURES" not in _codes(evaluate(_readings(submissions=quiet)))
        loud = _submissions(completed_last_15m=80, failed_last_15m=20, failed_infra_last_15m=20)
        ev = evaluate(_readings(submissions=loud))
        assert _codes(ev)["PLATFORM_FAILURES"] == "warning"
        assert ev.components["scoring"] == "degraded_performance"

    def test_no_cpu_consumer_with_a_scorer_is_a_partial_outage(self):
        # File tasks are still scored, so only notebook tasks are out
        workers = [
            _scorer(),
            _worker("internal@srv", ["celery", "internal"]),
            _worker("long@srv", ["internal_long"]),
            _worker("cpu@lost", ["cpu_queue"], online=False),
        ]
        ev = evaluate(_readings(workers=workers))
        assert ev.components["scoring"] == "partial_outage"
        assert _codes(ev) == {"SCORING_NO_CPU_WORKER": "error", "WORKER_LOST": "warning"}
        assert ev.reasons["scoring"] == ["no_cpu_worker"]

    def test_no_scorer_is_a_major_outage(self):
        workers = [
            _worker("cpu@w1", ["cpu_queue"]),
            _worker("internal@srv", ["celery", "internal"]),
            _worker("long@srv", ["internal_long"]),
            _scorer(online=False),
        ]
        ev = evaluate(_readings(workers=workers))
        assert ev.components["scoring"] == "major_outage"
        assert _codes(ev) == {"SCORING_NO_SCORER": "error", "WORKER_LOST": "warning"}
        assert ev.reasons["scoring"] == ["no_scorer"]
        alert = next(a for a in ev.alerts if a["code"] == "SCORING_NO_SCORER")
        assert alert["link"]["section"] == "system-status"
        assert "SCORING_NO_SCORER" in rules.JURY_ALERT_CODES

    def test_no_scorer_and_no_cpu_consumer_is_a_major_outage(self):
        workers = [_worker("internal@srv", ["internal"]), _worker("long@srv", ["internal_long"])]
        ev = evaluate(_readings(workers=workers))
        assert ev.components["scoring"] == "major_outage"
        assert _codes(ev) == {"SCORING_NO_SCORER": "error", "SCORING_NO_CPU_WORKER": "error"}
        assert ev.reasons["scoring"] == ["no_scorer", "no_cpu_worker"]

    @pytest.mark.parametrize("missing", ["score@srv", "cpu@w1"])
    def test_backlog_behind_a_missing_consumer_is_not_stuck(self, missing):
        workers = [
            _worker("cpu@w1", ["cpu_queue"]),
            _scorer(),
            _worker("internal@srv", ["internal"]),
            _worker("long@srv", ["internal_long"]),
        ]
        workers = [w for w in workers if w["name"] != missing]
        subs = _submissions(queued=3, oldest_queued_seconds=rules.STUCK_SECONDS + 1)
        ev = evaluate(_readings(workers=workers, submissions=subs))
        assert "SCORING_STUCK" not in _codes(ev)

    def test_gpu_backlog_without_consumer_is_partial(self):
        workers = [
            _worker("cpu@w1", ["cpu_queue"]),
            _scorer(),
            _worker("internal@srv", ["internal"]),
            _worker("long@srv", ["internal_long"]),
        ]
        queues = [
            {"name": "score", "consumers": 1, "queued": 0},
            {"name": "cpu_queue", "consumers": 1, "queued": 0},
            {"name": "gpu_queue", "consumers": 0, "queued": 2},
        ]
        ev = evaluate(_readings(workers=workers, queues=queues))
        assert ev.components["scoring"] == "partial_outage"
        alert = next(a for a in ev.alerts if a["code"] == "QUEUE_NO_CONSUMER")
        assert alert["key"] == "QUEUE_NO_CONSUMER:gpu_queue"

    def test_internal_worker_down_is_a_scheduler_error(self):
        workers = [
            _worker("cpu@w1", ["cpu_queue"]),
            _scorer(),
            _worker("long@srv", ["internal_long"]),
        ]
        ev = evaluate(_readings(workers=workers))
        assert ev.checks["scheduler"]["status"] == "error"
        assert _codes(ev)["INTERNAL_WORKER_DOWN"] == "error"
        assert ev.components["scoring"] == "degraded_performance"

    def test_long_worker_down_is_a_scheduler_warning(self):
        workers = [
            _worker("cpu@w1", ["cpu_queue"]),
            _scorer(),
            _worker("internal@srv", ["internal"]),
        ]
        ev = evaluate(_readings(workers=workers))
        assert ev.checks["scheduler"]["status"] == "warning"
        assert _codes(ev) == {"LONG_WORKER_DOWN": "warning"}


class TestWithoutWorkers:
    """NOTEBOOK_RUNNER=none: only file tasks, all scored on the server."""

    @staticmethod
    def _server(scorer: bool = True) -> list[dict[str, Any]]:
        workers = [
            _worker("internal@srv", ["celery", "internal"]),
            _worker("long@srv", ["internal_long"]),
        ]
        return [_scorer(), *workers] if scorer else workers

    def test_listed_queues_follow_the_runner(self):
        assert rules.listed_queues(True) == ("score", "cpu_queue", "gpu_queue")
        assert rules.listed_queues(False) == ("score",)

    def test_scorer_alone_is_operational(self):
        ev = evaluate(_readings(workers=self._server(), uses_workers=False))
        assert ev.components["scoring"] == "operational"
        assert ev.alerts == []
        assert ev.reasons == {}

    def test_worker_queues_without_consumers_raise_no_alert(self):
        queues = [
            {"name": "score", "consumers": 1, "queued": 0},
            {"name": "cpu_queue", "consumers": 0, "queued": 3},
            {"name": "gpu_queue", "consumers": 0, "queued": 2},
        ]
        ev = evaluate(_readings(workers=self._server(), queues=queues, uses_workers=False))
        assert ev.components["scoring"] == "operational"
        assert ev.alerts == []

    def test_no_scorer_is_a_major_outage(self):
        ev = evaluate(_readings(workers=self._server(scorer=False), uses_workers=False))
        assert ev.components["scoring"] == "major_outage"
        assert _codes(ev) == {"SCORING_NO_SCORER": "error"}

    def test_old_backlog_with_a_scorer_is_stuck(self):
        subs = _submissions(queued=3, oldest_queued_seconds=rules.STUCK_SECONDS + 1)
        ev = evaluate(_readings(workers=self._server(), submissions=subs, uses_workers=False))
        assert _codes(ev) == {"SCORING_STUCK": "error"}
        assert ev.components["scoring"] == "partial_outage"


class TestScheduler:
    @pytest.mark.parametrize(
        ("age", "status", "alert"),
        [
            (119, "ok", None),
            (121, "warning", "warning"),
            (599, "warning", "warning"),
            (601, "error", "error"),
        ],
    )
    def test_tick_age_edges(self, age, status, alert, monkeypatch):
        monkeypatch.setattr(Config, "STATUS_SCHEDULER_STALE_SECONDS", 120)
        ev = evaluate(_readings(scheduler_tick=NOW_EPOCH - age))
        assert ev.checks["scheduler"]["status"] == status
        assert _codes(ev).get("SCHEDULER_STALE") == alert

    def test_missing_tick_is_an_error(self):
        ev = evaluate(_readings(scheduler_tick=None))
        assert ev.checks["scheduler"]["status"] == "error"
        assert _codes(ev)["SCHEDULER_STALE"] == "error"

    def test_broker_down_makes_the_scheduler_unknown(self):
        ev = evaluate(_readings(broker=None))
        assert ev.checks["scheduler"]["status"] == "unknown"
        assert ev.components["api"] == "major_outage"


class TestBackups:
    @pytest.mark.parametrize(
        ("active", "interval"),
        [(True, timedelta(minutes=20)), (False, timedelta(hours=6))],
        ids=["active", "idle"],
    )
    @pytest.mark.parametrize(("factor", "status"), [(1.9, "ok"), (2.1, "warning"), (3.1, "error")])
    def test_database_backup_age(self, active, interval, factor, status):
        reading = _backups(last_auto=NOW - interval * factor, interval=interval, active=active)
        ev = evaluate(_readings(backups=reading))
        assert ev.checks["backups"]["status"] == status
        assert _codes(ev).get("BACKUP_OVERDUE") == (None if status == "ok" else status)

    def test_failure_marker_is_an_error(self):
        ev = evaluate(_readings(backups=_backups(failed_at=NOW - timedelta(minutes=1))))
        assert ev.checks["backups"]["status"] == "error"
        assert _codes(ev) == {"BACKUP_FAILED": "error"}

    def test_disk_below_the_backup_size_is_an_error(self):
        ev = evaluate(_readings(backups=_backups(free_bytes=GIB, required_bytes=3 * GIB)))
        alert = next(a for a in ev.alerts if a["code"] == "BACKUP_DISK_LOW")
        assert alert["params"] == {"free_gib": 1.0, "required_gib": 3.0}

    def test_no_backup_yet_is_an_error_only_during_a_competition(self):
        active = evaluate(_readings(backups=_backups(last_auto=None, active=True)))
        idle = evaluate(
            _readings(backups=_backups(last_auto=None, active=False, interval=timedelta(hours=6)))
        )
        assert active.checks["backups"]["status"] == "error"
        assert idle.checks["backups"]["status"] == "warning"


class TestWorkspaces:
    def test_off_season_has_no_workspaces_component(self):
        ev = evaluate(_readings(nanocolab=_nanocolab(), environments=[_env(in_window=False)]))
        assert ev.components["workspaces"] is None

    def test_nanocolab_off_has_no_workspaces_component(self):
        ev = evaluate(_readings(environments=[_env()]))
        assert ev.components["workspaces"] is None
        assert ev.checks["nanocolab"] is None

    def test_ready_environment_is_operational(self):
        ev = evaluate(_readings(nanocolab=_nanocolab(), environments=[_env()]))
        assert ev.components["workspaces"] == "operational"
        assert ev.checks["nanocolab"]["status"] == "ok"

    @pytest.mark.parametrize("env", [_env(state="unknown"), _env(state="preparing", alert=True)])
    def test_unknown_or_slow_preparation_is_degraded(self, env):
        ev = evaluate(_readings(nanocolab=_nanocolab(), environments=[env]))
        assert ev.components["workspaces"] == "degraded_performance"
        alert = next(a for a in ev.alerts if a["code"] == "ENVIRONMENT_SLOW")
        assert alert["link"] == {
            "section": "competition-mgmt",
            "challenge_id": "c-1",
            "task_id": None,
        }

    def test_preparing_within_its_lead_time_is_fine(self):
        ev = evaluate(_readings(nanocolab=_nanocolab(), environments=[_env(state="preparing")]))
        assert ev.components["workspaces"] == "operational"

    def test_problem_is_a_partial_outage(self):
        ev = evaluate(_readings(nanocolab=_nanocolab(), environments=[_env(state="problem")]))
        assert ev.components["workspaces"] == "partial_outage"
        assert _codes(ev)["ENVIRONMENT_PROBLEM"] == "error"

    def test_overdue_publication_is_a_partial_outage(self):
        env = _env(phase="overdue", state="ready")
        ev = evaluate(_readings(nanocolab=_nanocolab(), environments=[env]))
        assert ev.components["workspaces"] == "partial_outage"
        assert _codes(ev)["ENVIRONMENT_OVERDUE"] == "error"

    @pytest.mark.parametrize(("ok_age", "down"), [(170, False), (190, True)])
    def test_nanocolab_unreachable_after_three_minutes(self, ok_age, down, monkeypatch):
        monkeypatch.setattr(Config, "NANOCOLAB_SYNC_INTERVAL_SECONDS", 120)
        reading = _nanocolab(
            ok_at=NOW - timedelta(seconds=ok_age),
            unavailable_at=NOW - timedelta(seconds=5),
            unavailable_error="timeout",
        )
        ev = evaluate(_readings(nanocolab=reading, environments=[_env()]))
        assert ("NANOCOLAB_UNREACHABLE" in _codes(ev)) is down
        assert ev.components["workspaces"] == ("major_outage" if down else "operational")
        assert ev.checks["nanocolab"]["status"] == ("error" if down else "ok")


class TestWorkers:
    def test_version_mismatch_is_a_warning(self):
        workers = [
            _worker("cpu@w1", ["cpu_queue"], version="1.4.0", version_match=False),
            _scorer(),
            _worker("internal@srv", ["internal"]),
            _worker("long@srv", ["internal_long"]),
        ]
        ev = evaluate(_readings(workers=workers))
        alert = next(a for a in ev.alerts if a["code"] == "WORKER_VERSION_MISMATCH")
        assert alert["params"] == {
            "worker": "cpu@w1",
            "version": "1.4.0",
            "server_version": VERSION,
        }
        assert ev.checks["workers"]["status"] == "warning"
        assert ev.components["scoring"] == "operational"

    def test_worker_without_a_version_is_flagged(self):
        workers = [
            _worker("cpu@old", ["cpu_queue"], version=None, version_match=False),
            _scorer(),
            _worker("internal@srv", ["internal"]),
            _worker("long@srv", ["internal_long"]),
        ]
        alert = next(
            a for a in evaluate(_readings(workers=workers)).alerts if a["code"].endswith("MISMATCH")
        )
        assert alert["params"]["version"] is None

    @pytest.mark.parametrize(("free_gib", "level"), [(2.1, None), (1.9, "warning"), (0.9, "error")])
    def test_worker_disk_edges(self, free_gib, level):
        workers = [
            _worker("cpu@w1", ["cpu_queue"], disk_free_bytes=int(free_gib * GIB)),
            _scorer(),
            _worker("internal@srv", ["internal"]),
            _worker("long@srv", ["internal_long"]),
        ]
        ev = evaluate(_readings(workers=workers))
        assert _codes(ev).get("WORKER_DISK_LOW") == level
        assert ev.checks["workers"]["status"] == (level or "ok")

    def test_last_problem_is_reported_with_its_time(self):
        problem = {"code": "hf_cache", "at": "2026-12-03T11:50:00Z"}
        workers = [
            _worker("cpu@w1", ["cpu_queue"], last_problem=problem),
            _scorer(),
            _worker("internal@srv", ["internal"]),
            _worker("long@srv", ["internal_long"]),
        ]
        alert = next(a for a in evaluate(_readings(workers=workers)).alerts)
        assert alert["code"] == "WORKER_PROBLEM"
        assert alert["params"] == {"worker": "cpu@w1", "problem": "hf_cache"}
        assert alert["since"] == problem["at"]

    def test_lost_worker_raises_no_other_alert(self):
        workers = [
            _worker("cpu@w1", ["cpu_queue"]),
            _worker("cpu@gone", ["cpu_queue"], online=False, disk_free_bytes=0),
            _scorer(),
            _worker("internal@srv", ["internal"]),
            _worker("long@srv", ["internal_long"]),
        ]
        assert _codes(evaluate(_readings(workers=workers))) == {"WORKER_LOST": "warning"}


class TestApi:
    def test_slow_database_is_a_warning_check_only(self):
        ev = evaluate(_readings(database_ms=rules.DATABASE_SLOW_MS + 1))
        assert ev.checks["database"]["status"] == "warning"
        assert ev.components["api"] == "operational"

    def test_failing_aof_is_a_broker_error(self):
        ev = evaluate(_readings(broker=RedisReading(memory_percent=10.0, aof="failing")))
        assert ev.components["api"] == "major_outage"
        assert _codes(ev)["BROKER_REDIS_UNHEALTHY"] == "error"

    def test_server_disk_edges(self):
        low = evaluate(_readings(disks=[rules.DiskReading("logs", 4 * GIB, 20 * GIB)]))
        assert _codes(low) == {"SERVER_DISK_LOW": "warning"}
        full = evaluate(_readings(disks=[rules.DiskReading("logs", GIB - 1, 20 * GIB)]))
        assert _codes(full) == {"SERVER_DISK_LOW": "error"}


def _machine(**extra: Any) -> MachineReading:
    values: dict[str, Any] = {
        "environment_id": "env-1",
        "challenge_id": "c-1",
        "challenge_title": "Spring round",
        "stage_title": "Round 1",
        "cpu_cores": 2,
        "memory_gib": 8,
        "gpu_type": None,
        "in_window": True,
        **extra,
    }
    return MachineReading(**values)


def _size(memory_gib: int, cpu_cores: int) -> dict[str, int]:
    return {"memory_gib": memory_gib, "cpu_cores": cpu_cores}


class TestMachines:
    @pytest.mark.parametrize(
        ("worker", "served"),
        [
            (_worker("cpu@w1", ["cpu_queue"], cpu_sandbox=_size(8, 2)), True),
            (_worker("cpu@w1", ["cpu_queue"], cpu_sandbox=_size(4, 2)), False),
            (_worker("cpu@w1", ["cpu_queue"], cpu_sandbox=_size(8, 1)), False),
            (_worker("cpu@w1", ["cpu_queue"], cpu_sandbox=_size(8, 2), online=False), False),
            (_worker("gpu@w1", ["gpu_queue"], gpu_sandbox=_size(8, 2)), False),
            # A worker too old to report its run size serves nothing
            (_worker("cpu@w1", ["cpu_queue"]), False),
        ],
    )
    def test_a_cpu_stage_needs_a_live_worker_with_its_memory_and_cpus(self, worker, served):
        ev = evaluate(_readings(workers=[worker, _scorer()], machines=[_machine()]))
        alerts = [a for a in ev.alerts if a["code"] == "ENVIRONMENT_NO_WORKER"]
        assert bool(alerts) is not served
        if alerts:
            assert alerts[0]["severity"] == "error"
            assert alerts[0]["params"] == {
                "challenge": "Spring round",
                "stage": "Round 1",
                "memory_gib": 8,
                "cpu_cores": 2,
                "gpu_type": None,
            }
            assert alerts[0]["link"]["challenge_id"] == "c-1"

    @pytest.mark.parametrize(
        ("worker", "served"),
        [
            (_worker("g", ["gpu_queue"], gpu_type="nvidia-l4", gpu_sandbox=_size(8, 2)), True),
            (_worker("g", ["gpu_queue"], gpu_type="nvidia-t4", gpu_sandbox=_size(8, 2)), False),
            (_worker("g", ["gpu_queue"], gpu_type=None, gpu_sandbox=_size(8, 2)), False),
            (_worker("g", ["cpu_queue"], gpu_type="nvidia-l4", cpu_sandbox=_size(8, 2)), False),
        ],
    )
    def test_a_gpu_stage_needs_a_live_worker_of_its_gpu_type(self, worker, served):
        machine = _machine(gpu_type="nvidia-l4")
        ev = evaluate(_readings(workers=[worker, _scorer()], machines=[machine]))
        assert ("ENVIRONMENT_NO_WORKER" in _codes(ev)) is not served

    def test_a_stage_before_its_start_is_a_warning(self):
        ev = evaluate(_readings(machines=[_machine(in_window=False)]))
        assert _codes(ev)["ENVIRONMENT_NO_WORKER"] == "warning"

    def test_no_warning_without_workers_or_without_heartbeats(self):
        assert "ENVIRONMENT_NO_WORKER" not in _codes(
            evaluate(_readings(machines=[_machine()], uses_workers=False))
        )
        assert "ENVIRONMENT_NO_WORKER" not in _codes(
            evaluate(_readings(machines=[_machine()], broker=None))
        )


def test_task_problem_is_an_error_only_in_an_active_round():
    problem = TaskProblemReading("t-1", "Task", "c-1", "Round", ["ERR_X"], active_round=False)
    ev = evaluate(_readings(task_problems=[problem]))
    assert _codes(ev) == {"TASK_PROBLEM": "warning"}
    ev = evaluate(_readings(task_problems=[replace(problem, active_round=True)]))
    assert _codes(ev) == {"TASK_PROBLEM": "error"}
    assert ev.alerts[0]["link"] == {
        "section": "competition-mgmt",
        "challenge_id": "c-1",
        "task_id": "t-1",
    }


def test_task_problem_carries_the_fields_its_text_uses():
    fields = {"reason": "missing_ids", "detail": "2 ids are missing.", "count": 2, "ids": [1]}
    problem = TaskProblemReading(
        "t-1",
        "Task",
        "c-1",
        "Round",
        ["ERR_BASELINE_SUBMISSION_MISMATCH", "ERR_X"],
        active_round=False,
        fields={"ERR_BASELINE_SUBMISSION_MISMATCH": {**fields, "task": "not the title"}},
    )
    alerts = {
        a["params"]["problem"]: a["params"]
        for a in evaluate(_readings(task_problems=[problem])).alerts
    }
    # Scalar fields only, and never in place of the alert's own params
    assert alerts["ERR_BASELINE_SUBMISSION_MISMATCH"] == {
        "reason": "missing_ids",
        "detail": "2 ids are missing.",
        "count": 2,
        "task": "Task",
        "challenge": "Round",
        "problem": "ERR_BASELINE_SUBMISSION_MISMATCH",
    }
    assert alerts["ERR_X"] == {"task": "Task", "challenge": "Round", "problem": "ERR_X"}


def test_a_failing_evaluator_is_a_task_error_that_leaves_scoring_operational():
    failing = EvaluatorFailureReading("t-1", "Task", "c-1", "Round", count=4)
    ev = evaluate(_readings(evaluator_failures=[failing]))
    assert _codes(ev) == {"EVALUATOR_FAILING": "error"}
    alert = ev.alerts[0]
    assert alert["key"] == "EVALUATOR_FAILING:t-1"
    assert alert["params"] == {"task": "Task", "challenge": "Round", "count": 4}
    assert alert["link"] == {"section": "competition-mgmt", "challenge_id": "c-1", "task_id": "t-1"}
    assert ev.components["scoring"] == "operational"


def test_dead_letters_are_a_warning():
    ev = evaluate(_readings(dead_letters=(2, NOW - timedelta(hours=1))))
    alert = ev.alerts[0]
    assert (alert["code"], alert["params"]) == ("DEAD_LETTERS", {"count": 2})


def test_alerts_sort_errors_first_then_oldest():
    alerts = [
        rules._alert("B", "warning", "system-status", since="2026-12-03T10:00:00Z"),
        rules._alert("C", "error", "system-status", since=None),
        rules._alert("A", "error", "system-status", since="2026-12-03T11:00:00Z"),
        rules._alert("D", "warning", "system-status", since="2026-12-03T09:00:00Z"),
    ]
    assert [a["code"] for a in sort_alerts(alerts)] == ["A", "C", "D", "B"]


def test_jury_projection_keeps_scoring_and_its_own_competitions():
    alerts = [
        rules._alert("SCORING_NO_SCORER", "error", "system-status"),
        rules._alert("SCORING_STUCK", "error", "submission-queue"),
        rules._alert("WORKER_LOST", "warning", "system-status", params={"worker": "cpu@w1"}),
        rules._alert("BACKUP_FAILED", "error", "backups"),
        rules._alert("TASK_PROBLEM", "error", "competition-mgmt", challenge_id="mine"),
        rules._alert("EVALUATOR_FAILING", "error", "competition-mgmt", challenge_id="mine"),
        rules._alert("EVALUATOR_FAILING", "error", "competition-mgmt", challenge_id="theirs"),
        rules._alert("ENVIRONMENT_SLOW", "warning", "competition-mgmt", challenge_id="theirs"),
    ]
    snapshot = {
        "status": "partial_outage",
        "components": {"api": "operational", "scoring": "partial_outage", "workspaces": None},
        "reasons": {"scoring": ["stuck"]},
        "alerts": alerts,
        "submissions": _submissions(),
        "workspaces": [{"challenge_id": "mine"}, {"challenge_id": "theirs"}],
        "gpu_worker_online": False,
        "updated_at": "2026-12-03T12:00:00Z",
        "checks": {},
        "workers": [{"name": "cpu@w1"}],
        "queues": [],
        "server_version": VERSION,
    }
    view = jury_status(snapshot, {"mine"})
    assert [(a["code"], a["link"]["challenge_id"]) for a in view["alerts"]] == [
        ("SCORING_NO_SCORER", None),
        ("SCORING_STUCK", None),
        ("TASK_PROBLEM", "mine"),
        ("EVALUATOR_FAILING", "mine"),
    ]
    assert view["workspaces"] == [{"challenge_id": "mine"}]
    assert not {"checks", "workers", "queues", "server_version"} & set(view)
