"""Tests for GET /api/status and the admin and jury system status (heartbeat-based status)."""

from __future__ import annotations

import json
import time
from datetime import timedelta
from unittest.mock import patch

import pytest

from config import Config
from models import Challenge, Environment, Submission, Task
from services import status_service
from services.status_service import STATUS_CACHE_KEY, STATUS_LAST_KEY
from utils.auth_utils import generate_token
from utils.cache_utils import (
    EVALUATION_PRIORITY_STEPS,
    delete_cached,
    get_coordination_client,
    get_redis_client,
)
from utils.dates import utcnow
from utils.version import BUILD_VERSION


class _Pipeline:
    """Queues calls and runs them on the fake broker, as a Redis pipeline does."""

    def __init__(self, broker: FakeBroker) -> None:
        self.broker = broker
        self.calls: list[tuple[str, tuple, dict]] = []

    def __getattr__(self, name: str):
        def queue(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            return self

        return queue

    def execute(self) -> list:
        return [getattr(self.broker, name)(*args, **kwargs) for name, args, kwargs in self.calls]


class FakeBroker:
    """Broker Redis double: heartbeats, markers, the alert hash and INFO."""

    def __init__(
        self,
        specs: dict[str, dict] | None = None,
        healthy: bool = True,
        clock: float | None = None,
        tick: bool = True,
    ) -> None:
        self.specs = {name: {**spec, "name": name} for name, spec in (specs or {}).items()}
        self.healthy = healthy
        self.clock = clock
        self.values: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.lists: dict[str, list[str]] = {}
        self.aof = "ok"
        if tick:
            self.values["system:scheduler_tick"] = str(self._now())

    def _now(self) -> float:
        return self.clock if self.clock is not None else time.time()

    def ping(self) -> bool:
        if not self.healthy:
            raise ConnectionError("broker down")
        return True

    def time(self) -> tuple[int, int]:
        """The broker's clock, as Redis TIME returns it (seconds, microseconds)."""
        now = self._now()
        return int(now), int((now % 1) * 1_000_000)

    def info(self, section: str) -> dict:
        if section == "persistence":
            return {"aof_enabled": 1, "aof_last_write_status": self.aof, "loading": 0}
        return {"used_memory": 10, "maxmemory": 100}

    def set(self, key: str, value: str, ex: int | None = None) -> bool:
        if key.startswith("worker_spec:"):
            self.specs[key.removeprefix("worker_spec:")] = json.loads(value)
        else:
            self.values[key] = value
        return True

    def scan_iter(self, match: str | None = None, count: int | None = None):
        return [f"worker_spec:{name}".encode() for name in self.specs]

    def get(self, key):
        key = key.decode() if isinstance(key, bytes) else key
        if key.startswith("worker_spec:"):
            spec = self.specs.get(key.removeprefix("worker_spec:"))
            return json.dumps(spec) if spec is not None else None
        return self.values.get(key)

    def mget(self, keys):
        return [self.get(key) for key in keys]

    def hgetall(self, key: str) -> dict:
        return dict(self.hashes.get(key, {}))

    def hset(self, key: str, mapping: dict) -> int:
        self.hashes.setdefault(key, {}).update(mapping)
        return len(mapping)

    def hdel(self, key: str, *fields: str) -> int:
        for name in fields:
            self.hashes.get(key, {}).pop(name, None)
        return len(fields)

    def lrange(self, key: str, start: int, end: int) -> list:
        return self.lists.get(key, [])[start : end + 1]

    def pipeline(self, transaction: bool = True) -> _Pipeline:
        return _Pipeline(self)


def _spec(queues: list[str], age_seconds: float = 0, kind: str = "CPU", **extra) -> dict:
    return {
        "type": kind,
        "queues": queues,
        "last_seen": time.time() - age_seconds,
        "concurrency": 2,
        "cpu_cores": 8,
        "ram_gb": 16.0,
        "gpu_type": None,
        "vram_gb": "N/A",
        "version": BUILD_VERSION,
        "disk_free_bytes": 50 * 1024**3,
        "priority_steps": list(EVALUATION_PRIORITY_STEPS),
        **extra,
    }


def _healthy(**specs: dict) -> FakeBroker:
    """An evaluation worker, the scorer, both internal workers and a fresh scheduler tick."""
    return FakeBroker(
        {
            "cpu@w1": _spec(["cpu_queue", "host_maintenance"]),
            "score@srv": _spec(["score"]),
            "internal@srv": _spec(["celery", "internal"]),
            "long@srv": _spec(["internal_long"]),
            **specs,
        }
    )


@pytest.fixture
def status_env(db_session, redis_flush):
    """Patch the broker and queue depths; returns a mutable environment."""
    env = {"broker": FakeBroker(), "depths": {}}

    def _broker():
        return env["broker"]

    def _depths(names) -> dict[str, int]:
        return {name: env["depths"].get(name, 0) for name in names}

    delete_cached(STATUS_CACHE_KEY)
    delete_cached(STATUS_LAST_KEY)
    _forget_local_snapshot()
    with (
        patch.object(status_service, "get_coordination_client", _broker),
        patch.object(status_service, "get_queue_depths", _depths),
    ):
        yield env
    delete_cached(STATUS_CACHE_KEY)
    delete_cached(STATUS_LAST_KEY)
    _forget_local_snapshot()
    broker = get_coordination_client()
    if broker is not None:
        broker.delete("lock:status:system")


def _forget_local_snapshot() -> None:
    """Drop this process's first-level copy, as a fresh process would start."""
    status_service._local_snapshot = None
    status_service._local_expires_at = 0.0


def _forget_snapshots() -> None:
    """Expire every cached snapshot except the previous one kept for lock losers."""
    delete_cached(STATUS_CACHE_KEY)
    _forget_local_snapshot()


def _cache_redis():
    r = get_redis_client()
    if r is None:
        pytest.skip("Redis unavailable")
    return r


def _hold_status_lock() -> None:
    """Hold the compute lock as another process would."""
    r = get_coordination_client()
    if r is None:
        pytest.skip("Redis unavailable")
    r.set("lock:status:system", "another-process", ex=30)


def _queued_submission(db_session, sample_challenge, sample_task, sample_competitor, age):
    sub = Submission(
        user_id=sample_competitor.id,
        challenge_id=sample_challenge.id,
        task_id=sample_task.id,
        status="queued",
        created_at=utcnow() - age,
    )
    db_session.add(sub)
    db_session.commit()
    return sub


def _jury_token(create_user, challenges=()):
    jury = create_user(username="status_jury", role="jury", jury_challenges=list(challenges))
    return generate_token(jury.id, "jury")


def _codes(body: dict) -> set[str]:
    return {alert["code"] for alert in body["alerts"]}


class TestPublicStatus:
    def test_needs_no_auth_and_reports_coarse_words_only(self, client, status_env):
        status_env["broker"] = _healthy()
        res = client.get("/api/status")
        assert res.status_code == 200
        body = res.get_json()
        assert body["status"] == "operational"
        assert body["components"] == {
            "api": "operational",
            "scoring": "operational",
            "workspaces": None,
        }
        assert body["updated_at"].endswith("Z")
        assert set(body) == {"status", "components", "updated_at", "server_time"}
        assert res.headers["Cache-Control"] == "no-store"

    def test_server_time_is_read_per_request_within_one_snapshot(self, client, status_env):
        status_env["broker"] = _healthy()
        first_now = utcnow()
        with patch.object(status_service, "utcnow", return_value=first_now):
            first = client.get("/api/status").get_json()
        later = first_now + timedelta(seconds=3, milliseconds=250)
        with patch.object(status_service, "utcnow", return_value=later):
            second = client.get("/api/status").get_json()
        assert second["updated_at"] == first["updated_at"]
        assert second["server_time"] != first["server_time"]
        assert second["server_time"] == later.isoformat(timespec="milliseconds") + "Z"

    @pytest.mark.parametrize(
        ("name", "queue", "outage"),
        [("cpu@w1", "cpu_queue", "partial_outage"), ("score@srv", "score", "major_outage")],
    )
    def test_stale_heartbeat_means_no_consumer(self, client, status_env, name, queue, outage):
        stale = Config.WORKER_HEARTBEAT_STALE_SECONDS + 5
        status_env["broker"] = _healthy(**{name: _spec([queue], age_seconds=stale)})
        body = client.get("/api/status").get_json()
        assert body["components"]["scoring"] == outage
        assert body["status"] == outage

    def test_broker_down_is_major_outage_for_api_and_scoring(self, client, status_env):
        status_env["broker"] = _healthy()
        status_env["broker"].healthy = False
        body = client.get("/api/status").get_json()
        assert body["components"]["api"] == "major_outage"
        assert body["components"]["scoring"] == "major_outage"

    def test_database_down_is_api_major_outage(self, client, status_env):
        status_env["broker"] = _healthy()
        with patch.object(status_service, "_database_ms", return_value=None):
            body = client.get("/api/status").get_json()
        assert body["components"]["api"] == "major_outage"
        assert body["components"]["scoring"] == "operational"
        assert body["status"] == "major_outage"

    def test_gpu_backlog_without_consumer_is_partial_outage(self, client, status_env):
        status_env["broker"] = _healthy()
        status_env["depths"] = {"gpu_queue": 2}
        body = client.get("/api/status").get_json()
        assert body["components"]["scoring"] == "partial_outage"
        assert body["status"] == "partial_outage"

    def test_empty_gpu_queue_without_consumer_is_operational(self, client, status_env):
        status_env["broker"] = _healthy()
        status_env["depths"] = {"gpu_queue": 0}
        assert client.get("/api/status").get_json()["components"]["scoring"] == "operational"

    def test_old_queued_submission_is_degraded(
        self, client, status_env, db_session, sample_challenge, sample_task, sample_competitor
    ):
        status_env["broker"] = _healthy()
        age = timedelta(seconds=Config.STATUS_QUEUE_DEGRADED_SECONDS + 60)
        _queued_submission(db_session, sample_challenge, sample_task, sample_competitor, age)
        # A finished run in the window: the queue is busy, not stuck
        db_session.add(
            Submission(
                user_id=sample_competitor.id,
                challenge_id=sample_challenge.id,
                task_id=sample_task.id,
                status="completed",
                created_at=utcnow() - timedelta(minutes=1),
            )
        )
        db_session.commit()
        body = client.get("/api/status").get_json()
        assert body["components"]["scoring"] == "degraded_performance"
        assert body["status"] == "degraded_performance"

    def test_result_is_cached_for_status_cache_seconds(self, client, status_env):
        status_env["broker"] = _healthy()
        first = client.get("/api/status").get_json()
        assert first["status"] == "operational"

        status_env["broker"] = FakeBroker({})
        again = client.get("/api/status").get_json()
        assert again["updated_at"] == first["updated_at"]
        assert again["status"] == "operational"

        _forget_snapshots()
        assert client.get("/api/status").get_json()["status"] == "major_outage"

    def test_cache_uses_status_cache_seconds(self, status_env):
        r = _cache_redis()
        status_service.system_status()
        assert 0 < r.ttl(STATUS_CACHE_KEY) <= Config.STATUS_CACHE_SECONDS
        # The previous snapshot outlives the fresh one, so lock losers can still answer
        assert r.ttl(STATUS_LAST_KEY) > Config.STATUS_CACHE_SECONDS


class TestStatusSingleFlight:
    """Only one process computes a snapshot; the others never stampede the database."""

    def test_lock_miss_serves_the_previous_snapshot(self, client, status_env):
        status_env["broker"] = _healthy()
        previous = client.get("/api/status").get_json()
        assert previous["status"] == "operational"

        # The fresh snapshot expired and another process is computing the next one
        _forget_snapshots()
        _hold_status_lock()
        status_env["broker"] = FakeBroker({})
        with patch.object(
            status_service, "compute_system_status", side_effect=AssertionError("computed")
        ):
            again = client.get("/api/status").get_json()
        assert again["updated_at"] == previous["updated_at"]
        assert again["status"] == previous["status"]

    def test_lock_miss_without_a_previous_snapshot_computes_anyway(self, client, status_env):
        status_env["broker"] = _healthy()
        _hold_status_lock()
        res = client.get("/api/status")
        assert res.status_code == 200
        assert res.get_json()["status"] == "operational"

    def test_lock_holder_uses_a_snapshot_stored_after_its_miss(self, status_env):
        stored = {"status": "operational", "stored": True}
        reads = iter([None, stored])
        with (
            patch.object(status_service, "get_cached", side_effect=lambda _key: next(reads)),
            patch.object(
                status_service, "compute_system_status", side_effect=AssertionError("computed")
            ),
        ):
            assert status_service.system_status() == stored

    def test_admin_system_status_shares_the_single_flight(
        self, client, status_env, tokens, auth_headers
    ):
        status_env["broker"] = _healthy()
        first = client.get("/api/admin/system-status", headers=auth_headers(tokens.admin))
        _forget_snapshots()
        _hold_status_lock()
        with patch.object(
            status_service, "compute_system_status", side_effect=AssertionError("computed")
        ):
            again = client.get("/api/admin/system-status", headers=auth_headers(tokens.admin))
        assert again.get_json() == first.get_json()


class TestProcessLocalSnapshot:
    """The first-level copy in each process answers even while the cache Redis is down."""

    def test_cache_redis_down_computes_once_per_window(self, status_env):
        status_env["broker"] = _healthy()
        with (
            patch("utils.cache_utils.get_redis_client", return_value=None),
            patch.object(
                status_service,
                "compute_system_status",
                wraps=status_service.compute_system_status,
            ) as compute,
        ):
            first = status_service.system_status()
            assert status_service.system_status() is first
            assert compute.call_count == 1

            # Once the window has passed, the next request computes again
            status_service._local_expires_at = 0.0
            status_service.system_status()
            assert compute.call_count == 2

    def test_cache_redis_down_is_a_cache_warning(self, status_env):
        status_env["broker"] = _healthy()
        with patch.object(status_service, "get_redis_client", return_value=None):
            snapshot = status_service.compute_system_status()
        assert snapshot["checks"]["cache_redis"]["status"] == "warning"
        assert snapshot["components"]["api"] == "degraded_performance"
        assert "CACHE_REDIS_DOWN" in _codes(snapshot)

    def test_local_copy_lives_only_for_the_rest_of_the_snapshot_window(self, status_env):
        recent = {"updated_at": status_service.iso(utcnow() - timedelta(seconds=25))}
        status_service._local_put(recent)
        remaining = status_service._local_expires_at - time.monotonic()
        assert 0 < remaining <= Config.STATUS_CACHE_SECONDS - 24
        assert status_service._local_get() is recent

    def test_previous_snapshot_served_to_lock_losers_is_not_kept_locally(self, status_env):
        _forget_local_snapshot()
        stale = {"updated_at": status_service.iso(utcnow() - timedelta(minutes=3))}
        status_service._local_put(stale)
        assert status_service._local_get() is None


class TestBrokerClock:
    """Liveness compares two readings of the broker's clock, never machine clocks."""

    def test_worker_clock_five_minutes_behind_still_counts_as_online(
        self, client, status_env, tokens, auth_headers
    ):
        from tasks.task_modules import submission_runner as sr

        broker = _healthy()
        broker.clock = time.time()
        # The worker's own clock runs 5 min behind when it writes its heartbeat
        with patch.object(sr.time, "time", return_value=broker.clock - 300):
            sr._write_worker_spec(broker, "cpu@w1", {"type": "CPU", "queues": ["cpu_queue"]})
        status_env["broker"] = broker

        res = client.get("/api/admin/system-status", headers=auth_headers(tokens.admin))
        workers = {w["name"]: w for w in res.get_json()["workers"]}
        assert workers["cpu@w1"]["online"] is True
        assert res.get_json()["components"]["scoring"] == "operational"

    def test_server_clock_drift_does_not_mark_a_live_worker_stale(self, status_env):
        broker_now = time.time()
        spec = {**_spec(["cpu_queue"]), "last_seen": broker_now - 5}
        status_env["broker"] = FakeBroker({"cpu@w1": spec}, clock=broker_now)
        with patch.object(status_service.time, "time", return_value=broker_now + 300):
            snapshot = status_service.compute_system_status()
        assert snapshot["workers"][0]["online"] is True


class TestSystemStatus:
    def test_requires_login(self, client, status_env):
        assert client.get("/api/admin/system-status").status_code == 401
        assert client.get("/api/jury/system-status").status_code == 401

    def test_competitor_is_forbidden(self, client, status_env, tokens, auth_headers):
        headers = auth_headers(tokens.competitor)
        assert client.get("/api/admin/system-status", headers=headers).status_code == 403
        assert client.get("/api/jury/system-status", headers=headers).status_code == 403

    def test_jury_cannot_read_the_admin_status(self, client, status_env, create_user, auth_headers):
        token = _jury_token(create_user)
        res = client.get("/api/admin/system-status", headers=auth_headers(token))
        assert res.status_code == 403

    def test_admin_gets_queues_workers_checks_and_counts(
        self,
        client,
        status_env,
        tokens,
        auth_headers,
        db_session,
        sample_challenge,
        sample_task,
        sample_competitor,
    ):
        stale = Config.WORKER_HEARTBEAT_STALE_SECONDS + 30
        status_env["broker"] = _healthy(**{"cpu@w2": _spec(["cpu_queue"], age_seconds=stale)})
        status_env["depths"] = {"cpu_queue": 5}
        _queued_submission(
            db_session, sample_challenge, sample_task, sample_competitor, timedelta(seconds=90)
        )
        for status, detail in (
            ("running", None),
            ("completed", None),
            ("failed", "failed"),
            ("failed", "failed_infra"),
            # A refused file is no failure (decision 20): it shows only Refused
            ("failed", "refused"),
        ):
            db_session.add(
                Submission(
                    user_id=sample_competitor.id,
                    challenge_id=sample_challenge.id,
                    task_id=sample_task.id,
                    status=status,
                    detailed_status=detail,
                    created_at=utcnow() - timedelta(minutes=2),
                )
            )
        db_session.add(
            Submission(
                user_id=sample_competitor.id,
                challenge_id=sample_challenge.id,
                task_id=sample_task.id,
                status="completed",
                created_at=utcnow() - timedelta(hours=2),
            )
        )
        db_session.commit()

        res = client.get("/api/admin/system-status", headers=auth_headers(tokens.admin))
        assert res.status_code == 200
        body = res.get_json()

        assert body["status"] == "operational"
        queues = {q["name"]: q for q in body["queues"]}
        assert [q["name"] for q in body["queues"]][:3] == ["score", "cpu_queue", "gpu_queue"]
        assert queues["score"] == {"name": "score", "consumers": 1, "queued": 0}
        assert queues["cpu_queue"] == {"name": "cpu_queue", "consumers": 1, "queued": 5}
        assert queues["gpu_queue"]["consumers"] == 0
        assert {"celery", "internal", "internal_long", "host_maintenance"} <= set(queues)

        workers = {w["name"]: w for w in body["workers"]}
        assert set(workers) == {"cpu@w1", "cpu@w2", "score@srv", "internal@srv", "long@srv"}
        assert workers["cpu@w1"]["online"] is True
        assert workers["cpu@w2"]["online"] is False
        assert workers["cpu@w1"]["type"] == "cpu"
        assert workers["cpu@w1"]["last_seen"].endswith("Z")
        assert workers["cpu@w1"]["gpu_type"] is None
        assert workers["cpu@w1"]["version"] == BUILD_VERSION
        assert workers["cpu@w1"]["version_match"] is True
        assert workers["cpu@w1"]["disk_free_bytes"] == 50 * 1024**3

        counts = body["submissions"]
        assert counts["queued"] == 1
        assert counts["running"] == 1
        assert 80 <= counts["oldest_queued_seconds"] <= 200
        assert counts["completed_last_15m"] == 1
        assert counts["failed_last_15m"] == 2
        assert counts["failed_infra_last_15m"] == 1
        # The online CPU worker and the scorer; the stale cpu@w2 does not count
        assert counts["slots"] == 4

        assert body["checks"]["scheduler"]["status"] == "ok"
        assert body["checks"]["workers"]["status"] == "warning"
        assert "WORKER_LOST" in _codes(body)
        lost = next(a for a in body["alerts"] if a["code"] == "WORKER_LOST")
        assert lost["params"] == {"worker": "cpu@w2"}
        assert lost["link"] == {"section": "system-status", "challenge_id": None, "task_id": None}
        assert body["server_version"] == BUILD_VERSION
        assert body["updated_at"].endswith("Z")

    def test_a_stage_no_live_worker_can_serve_is_flagged(
        self, client, db_session, status_env, sample_challenge, sample_stage, tokens, auth_headers
    ):
        db_session.add_all(
            [
                Task(title="Notebook", challenge_id=sample_challenge.id, stage_id=sample_stage.id),
                Environment(stage_id=sample_stage.id, cpu_cores=4, memory_gib=16),
                # The competition's own environment runs no notebook: only a file task is stage-less
                Task(title="File", challenge_id=sample_challenge.id, evaluation_mode="file"),
                Environment(challenge_id=sample_challenge.id, cpu_cores=64, memory_gib=512),
            ]
        )
        db_session.flush()
        small = {"memory_gib": 8, "cpu_cores": 8}
        status_env["broker"] = _healthy(**{"cpu@w1": _spec(["cpu_queue"], cpu_sandbox=small)})
        body = client.get("/api/admin/system-status", headers=auth_headers(tokens.admin)).get_json()
        flagged = [a for a in body["alerts"] if a["code"] == "ENVIRONMENT_NO_WORKER"]
        assert [(a["severity"], a["params"]) for a in flagged] == [
            (
                "error",
                {
                    "challenge": sample_challenge.title,
                    "stage": sample_stage.title,
                    "memory_gib": 16,
                    "cpu_cores": 4,
                    "gpu_type": None,
                },
            )
        ]
        assert flagged[0]["link"]["challenge_id"] == str(sample_challenge.id)

        _forget_local_snapshot()
        delete_cached(STATUS_CACHE_KEY)
        large = {"memory_gib": 16, "cpu_cores": 8}
        status_env["broker"] = _healthy(**{"cpu@w1": _spec(["cpu_queue"], cpu_sandbox=large)})
        body = client.get("/api/admin/system-status", headers=auth_headers(tokens.admin)).get_json()
        assert "ENVIRONMENT_NO_WORKER" not in _codes(body)

    def test_a_machine_nanocolab_has_not_confirmed_is_not_checked(
        self, client, db_session, status_env, sample_challenge, sample_stage, tokens, auth_headers
    ):
        db_session.add_all(
            [
                Task(title="Notebook", challenge_id=sample_challenge.id, stage_id=sample_stage.id),
                Environment(stage_id=sample_stage.id),
            ]
        )
        db_session.flush()
        small = {"memory_gib": 8, "cpu_cores": 8}
        status_env["broker"] = _healthy(**{"cpu@w1": _spec(["cpu_queue"], cpu_sandbox=small)})
        response = client.get("/api/admin/system-status", headers=auth_headers(tokens.admin))
        assert response.status_code == 200
        assert "ENVIRONMENT_NO_WORKER" not in _codes(response.get_json())

    def test_broker_down_reports_queues_as_unknown(self, client, status_env, tokens, auth_headers):
        status_env["broker"] = FakeBroker({}, healthy=False)
        body = client.get("/api/admin/system-status", headers=auth_headers(tokens.admin)).get_json()
        assert {q["queued"] for q in body["queues"]} == {None}
        assert body["checks"]["broker_redis"]["status"] == "error"
        assert body["checks"]["scheduler"]["status"] == "unknown"
        assert body["checks"]["backups"]["status"] == "unknown"

    def test_workers_report_their_gpu_type_and_run_size(
        self, client, status_env, tokens, auth_headers
    ):
        size = {"memory_gib": 16, "cpu_cores": 4}
        status_env["broker"] = _healthy(
            **{
                "gpu@w1": _spec(["gpu_queue"], kind="GPU", gpu_type="nvidia-l4", gpu_sandbox=size),
                "gpu@w2": _spec(["gpu_queue"], age_seconds=600, kind="GPU", gpu_type="nvidia-h100"),
                "gpu@w3": _spec(["cpu_queue"], kind="GPU", gpu_type="nvidia-t4"),
            }
        )
        body = client.get("/api/admin/system-status", headers=auth_headers(tokens.admin)).get_json()
        worker = next(w for w in body["workers"] if w["name"] == "gpu@w1")
        assert (worker["gpu_type"], worker["gpu_sandbox"], worker["cpu_sandbox"]) == (
            "nvidia-l4",
            size,
            None,
        )
        # Only a live worker on the GPU queue serves a GPU stage
        assert status_service.live_gpu_types() == {"nvidia-l4"}

    def test_slots_count_online_cpu_workers_and_scorers_once_each(self, status_env):
        stale = Config.WORKER_HEARTBEAT_STALE_SECONDS + 30
        status_env["broker"] = FakeBroker(
            {
                "cpu@w1": _spec(["cpu_queue"], concurrency=2),
                "score@srv": _spec(["score"], concurrency=4),
                "both@srv": _spec(["cpu_queue", "score"], concurrency=3),
                "score@gone": _spec(["score"], age_seconds=stale, concurrency=8),
                "gpu@w1": _spec(["gpu_queue"], kind="GPU", concurrency=1),
                "internal@srv": _spec(["celery", "internal"], concurrency=5),
            }
        )
        snapshot = status_service.compute_system_status()
        assert snapshot["submissions"]["slots"] == 2 + 4 + 3


class TestNotebookRunner:
    """Evaluation workers are watched only on a platform whose notebooks they run."""

    @staticmethod
    def _server_only(scorer: bool = True) -> FakeBroker:
        specs = {
            "internal@srv": _spec(["celery", "internal"]),
            "long@srv": _spec(["internal_long"]),
        }
        return FakeBroker({"score@srv": _spec(["score"]), **specs} if scorer else specs)

    def test_with_workers_a_missing_cpu_worker_is_a_partial_outage(
        self, client, status_env, tokens, auth_headers, monkeypatch
    ):
        monkeypatch.setattr(Config, "NOTEBOOK_RUNNER", "workers")
        status_env["broker"] = self._server_only()
        body = client.get("/api/admin/system-status", headers=auth_headers(tokens.admin)).get_json()
        assert body["components"]["scoring"] == "partial_outage"
        assert body["reasons"]["scoring"] == ["no_cpu_worker"]
        assert "SCORING_NO_CPU_WORKER" in _codes(body)
        assert "SCORING_NO_SCORER" not in _codes(body)
        assert [q["name"] for q in body["queues"]][:3] == ["score", "cpu_queue", "gpu_queue"]

    def test_without_workers_the_scorer_alone_is_operational(
        self, client, status_env, tokens, auth_headers, monkeypatch
    ):
        monkeypatch.setattr(Config, "NOTEBOOK_RUNNER", "none")
        status_env["broker"] = self._server_only()
        status_env["depths"] = {"cpu_queue": 3, "gpu_queue": 2}
        body = client.get("/api/admin/system-status", headers=auth_headers(tokens.admin)).get_json()
        assert body["components"]["scoring"] == "operational"
        assert "scoring" not in body["reasons"]
        assert not {"SCORING_NO_CPU_WORKER", "QUEUE_NO_CONSUMER"} & _codes(body)
        assert [q["name"] for q in body["queues"]] == [
            "score",
            "celery",
            "internal",
            "internal_long",
        ]
        assert body["submissions"]["slots"] == 2
        assert client.get("/api/status").get_json()["components"]["scoring"] == "operational"

    def test_without_workers_a_missing_scorer_is_a_major_outage(
        self, client, status_env, create_user, auth_headers, monkeypatch
    ):
        monkeypatch.setattr(Config, "NOTEBOOK_RUNNER", "none")
        status_env["broker"] = self._server_only(scorer=False)
        body = client.get(
            "/api/jury/system-status", headers=auth_headers(_jury_token(create_user))
        ).get_json()
        assert body["components"]["scoring"] == "major_outage"
        assert body["reasons"]["scoring"] == ["no_scorer"]
        assert _codes(body) == {"SCORING_NO_SCORER"}


class TestNoLiveCalls:
    """The snapshot reads only stored evidence; nothing reaches Celery or nanoColab."""

    def test_status_never_calls_celery_control_or_nanocolab(
        self, client, status_env, tokens, auth_headers, create_user, monkeypatch
    ):
        from services import nanocolab_client

        monkeypatch.setattr(Config, "NANOCOLAB_API_URL", "https://nanocolab.invalid")
        status_env["broker"] = _healthy()

        def refuse(*_args, **_kwargs):
            raise AssertionError("live call")

        with (
            patch("tasks.celery.control.inspect", side_effect=refuse) as inspect,
            patch("tasks.celery.control.broadcast", side_effect=refuse),
            patch("tasks.celery.control.ping", side_effect=refuse),
            patch.object(nanocolab_client.NanoColabClient, "from_config", side_effect=refuse),
            patch.object(nanocolab_client.NanoColabClient, "__init__", side_effect=refuse),
        ):
            assert client.get("/api/status").status_code == 200
            _forget_snapshots()
            res = client.get("/api/admin/system-status", headers=auth_headers(tokens.admin))
            assert res.status_code == 200
            assert res.get_json()["checks"]["nanocolab"]["status"] == "ok"
            _forget_snapshots()
            jury = auth_headers(_jury_token(create_user))
            assert client.get("/api/jury/system-status", headers=jury).status_code == 200
        inspect.assert_not_called()


class TestJuryProjection:
    @staticmethod
    def _task_problems(db_session, sample_challenge):
        other = Challenge(
            title="Other competition",
            description="x",
            max_eval_requests=5,
            start_time=utcnow() - timedelta(hours=1),
            end_time=utcnow() + timedelta(hours=1),
        )
        db_session.add(other)
        db_session.flush()
        for challenge, title in ((sample_challenge, "Mine"), (other, "Theirs")):
            db_session.add(
                Task(challenge_id=challenge.id, title=title, problem_codes=["ERR_X_MISSING"])
            )
        db_session.commit()
        return other

    def test_jury_sees_symptoms_and_only_its_competitions(
        self, client, status_env, create_user, auth_headers, db_session, sample_challenge
    ):
        other = self._task_problems(db_session, sample_challenge)
        stale = Config.WORKER_HEARTBEAT_STALE_SECONDS + 30
        status_env["broker"] = _healthy(**{"cpu@lost": _spec(["cpu_queue"], age_seconds=stale)})
        token = _jury_token(create_user, [sample_challenge])

        res = client.get("/api/jury/system-status", headers=auth_headers(token))
        assert res.status_code == 200
        body = res.get_json()
        assert set(body) == {
            "status",
            "components",
            "reasons",
            "alerts",
            "submissions",
            "workspaces",
            "updated_at",
        }
        alerts = {(a["code"], a["link"]["challenge_id"]) for a in body["alerts"]}
        assert alerts == {("TASK_PROBLEM", str(sample_challenge.id))}
        assert str(other.id) not in json.dumps(body)
        assert "cpu@lost" not in json.dumps(body)

    def test_admin_sees_every_alert(
        self, client, status_env, tokens, auth_headers, db_session, sample_challenge
    ):
        other = self._task_problems(db_session, sample_challenge)
        status_env["broker"] = _healthy()
        body = client.get("/api/admin/system-status", headers=auth_headers(tokens.admin)).get_json()
        challenges = {
            a["link"]["challenge_id"] for a in body["alerts"] if a["code"] == "TASK_PROBLEM"
        }
        assert challenges == {str(sample_challenge.id), str(other.id)}

    def test_task_problem_alert_has_the_stored_fields(
        self, client, status_env, tokens, auth_headers, db_session, sample_challenge
    ):
        code = "ERR_BASELINE_SUBMISSION_MISMATCH"
        db_session.add(
            Task(
                challenge_id=sample_challenge.id,
                title="Mismatch",
                problem_codes=[code],
                problem_fields={code: {"reason": "missing_ids", "detail": "Ids differ."}},
            )
        )
        db_session.commit()
        status_env["broker"] = _healthy()
        body = client.get("/api/admin/system-status", headers=auth_headers(tokens.admin)).get_json()
        (params,) = [a["params"] for a in body["alerts"] if a["code"] == "TASK_PROBLEM"]
        assert params["reason"] == "missing_ids"
        assert params["detail"] == "Ids differ."
        assert params["problem"] == code

    def test_jury_sees_scoring_alerts_but_not_infrastructure(
        self, client, status_env, create_user, auth_headers
    ):
        status_env["broker"] = FakeBroker({"internal@srv": _spec(["internal"])})
        token = _jury_token(create_user)
        body = client.get("/api/jury/system-status", headers=auth_headers(token)).get_json()
        assert {"SCORING_NO_SCORER", "SCORING_NO_CPU_WORKER"} <= _codes(body)
        assert "LONG_WORKER_DOWN" not in _codes(body)


class TestEvaluatorFailures:
    @staticmethod
    def _evaluator_errors(db_session, challenge, task, user, count):
        for _ in range(count):
            db_session.add(
                Submission(
                    user_id=user.id,
                    challenge_id=challenge.id,
                    task_id=task.id,
                    status="failed",
                    detailed_status="failed_infra",
                    failure_code="evaluator_error",
                    created_at=utcnow() - timedelta(minutes=2),
                )
            )
        db_session.commit()

    def test_a_failing_evaluator_alerts_staff_but_is_no_platform_failure(
        self,
        client,
        status_env,
        tokens,
        auth_headers,
        create_user,
        db_session,
        sample_challenge,
        sample_task,
        sample_competitor,
    ):
        status_env["broker"] = _healthy()
        # Enough runs that PLATFORM_FAILURES would fire if they counted
        self._evaluator_errors(db_session, sample_challenge, sample_task, sample_competitor, 5)

        body = client.get("/api/admin/system-status", headers=auth_headers(tokens.admin)).get_json()
        assert body["submissions"]["failed_last_15m"] == 5
        assert body["submissions"]["failed_infra_last_15m"] == 0
        failing = [a for a in body["alerts"] if a["code"] == "EVALUATOR_FAILING"]
        assert [(a["severity"], a["params"], a["link"]) for a in failing] == [
            (
                "error",
                {"task": sample_task.title, "challenge": sample_challenge.title, "count": 5},
                {
                    "section": "competition-mgmt",
                    "challenge_id": str(sample_challenge.id),
                    "task_id": str(sample_task.id),
                },
            )
        ]
        assert "PLATFORM_FAILURES" not in _codes(body)
        assert client.get("/api/status").get_json()["components"]["scoring"] == "operational"

        assigned = auth_headers(_jury_token(create_user, [sample_challenge]))
        body = client.get("/api/jury/system-status", headers=assigned).get_json()
        assert "EVALUATOR_FAILING" in _codes(body)
        other = create_user(username="other_jury", role="jury")
        unassigned = auth_headers(generate_token(other.id, "jury"))
        body = client.get("/api/jury/system-status", headers=unassigned).get_json()
        assert "EVALUATOR_FAILING" not in _codes(body)


class TestAlertTracking:
    def test_since_is_kept_across_snapshots(self, status_env):
        status_env["broker"] = _healthy(**{"cpu@w1": _spec(["cpu_queue"], disk_free_bytes=0)})
        first = status_service.compute_system_status()
        alert = next(a for a in first["alerts"] if a["code"] == "WORKER_DISK_LOW")
        later = utcnow() + timedelta(minutes=5)
        with patch.object(status_service, "utcnow", return_value=later):
            second = status_service.compute_system_status()
        again = next(a for a in second["alerts"] if a["code"] == "WORKER_DISK_LOW")
        assert again["since"] == alert["since"]

    def test_a_cleared_alert_shows_once_more_then_goes(self, status_env):
        broker = _healthy(**{"cpu@w1": _spec(["cpu_queue"], disk_free_bytes=0)})
        status_env["broker"] = broker
        assert "WORKER_DISK_LOW" in _codes(status_service.compute_system_status())
        broker.specs["cpu@w1"]["disk_free_bytes"] = 50 * 1024**3
        assert "WORKER_DISK_LOW" in _codes(status_service.compute_system_status())
        assert "WORKER_DISK_LOW" not in _codes(status_service.compute_system_status())
        assert not any(
            key.startswith("WORKER_DISK_LOW")
            for key in broker.hgetall(status_service.ALERTS_SINCE_KEY)
        )


class TestMarkers:
    def test_leaderboard_beat_stamps_the_scheduler_tick(self, app, db_session, redis_flush):
        import tasks

        r = get_coordination_client()
        if r is None:
            pytest.skip("Redis unavailable")
        r.delete("system:scheduler_tick")
        tasks.app = app
        with patch.object(tasks, "RUNS_INTERNAL", True):
            tasks.recalculate_dirty_leaderboards()
        assert float(r.get("system:scheduler_tick")) > 0
        assert 0 < r.ttl("system:scheduler_tick") <= 3600

    def test_backup_failure_and_stale_tick_reach_the_checks(
        self, client, status_env, tokens, auth_headers
    ):
        broker = _healthy()
        broker.values["backup:last_failure"] = json.dumps(
            {"at": utcnow().isoformat(), "kind": "full", "error": "disk"}
        )
        broker.values["system:scheduler_tick"] = str(time.time() - 11 * 60)
        status_env["broker"] = broker
        body = client.get("/api/admin/system-status", headers=auth_headers(tokens.admin)).get_json()
        assert body["checks"]["backups"]["status"] == "error"
        assert body["checks"]["scheduler"]["status"] == "error"
        alerts = {a["code"]: a for a in body["alerts"]}
        assert alerts["BACKUP_FAILED"]["severity"] == "error"
        assert alerts["SCHEDULER_STALE"]["severity"] == "error"
        assert body["components"]["scoring"] == "degraded_performance"

    def test_uncollected_files_and_a_fetch_needing_an_operator_alert_the_staff(
        self,
        client,
        status_env,
        tokens,
        auth_headers,
        db_session,
        sample_challenge,
        sample_task,
        sample_competitor,
    ):
        broker = _healthy()
        broker.values["fetch:platform_error"] = json.dumps(
            {"reason": "nanoColab refused the export: 410 WORKSPACE_PURGED", "at": "x"}
        )
        status_env["broker"] = broker
        db_session.add(
            Submission(
                user_id=sample_competitor.id,
                challenge_id=sample_challenge.id,
                task_id=sample_task.id,
                status="received",
                detailed_status="received",
                created_at=utcnow() - timedelta(minutes=20, seconds=5),
            )
        )
        db_session.commit()
        body = client.get("/api/admin/system-status", headers=auth_headers(tokens.admin)).get_json()
        assert body["submissions"]["received"] == 1
        assert body["submissions"]["oldest_received_seconds"] >= 20 * 60
        alerts = {a["code"]: a for a in body["alerts"]}
        assert alerts["FILES_NOT_COLLECTED"]["params"] == {"minutes": 20, "count": 1}
        assert "WORKSPACE_PURGED" in alerts["FETCH_PLATFORM_ERROR"]["params"]["reason"]
        assert body["components"]["scoring"] == "degraded_performance"

    def test_worker_problem_marker_reaches_the_worker_row(
        self, client, status_env, tokens, auth_headers
    ):
        broker = _healthy()
        broker.values["worker_problem:cpu@w1"] = json.dumps({"code": "hf_cache", "at": time.time()})
        status_env["broker"] = broker
        body = client.get("/api/admin/system-status", headers=auth_headers(tokens.admin)).get_json()
        worker = next(w for w in body["workers"] if w["name"] == "cpu@w1")
        assert worker["last_problem"]["code"] == "hf_cache"
        assert worker["last_problem"]["at"].endswith("Z")
        assert "WORKER_PROBLEM" in _codes(body)


def test_workers_on_other_queue_priorities_are_flagged(client, status_env, auth_headers, tokens):
    """A worker of another version consumes only the priority lists of its own steps."""
    older = _spec(["cpu_queue"])
    del older["priority_steps"]
    status_env["broker"].specs = {
        "cpu@new": _spec(["cpu_queue"]),
        "cpu@old": _spec(["cpu_queue"], priority_steps=[0, 3, 6, 9]),
        "cpu@older": older,
    }
    body = client.get("/api/admin/system-status", headers=auth_headers(tokens.admin)).get_json()
    flags = {w["name"]: w["priority_steps_match"] for w in body["workers"]}
    assert flags == {"cpu@new": True, "cpu@old": False, "cpu@older": False}
