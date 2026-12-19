"""Contract tests: the client and the fake both follow the pinned nanoColab /v1 OpenAPI."""

import base64
import hashlib
import io
import threading
import time
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import pytest
import requests

from config import Config
from services import nanocolab_client
from services.environment_resolver import parse_requirements
from services.nanocolab_client import (
    REQUIRED_SCOPES,
    WORKSPACE_PAGE,
    CommitmentMismatchError,
    ExportIntegrityError,
    NanoColabBusyError,
    NanoColabClient,
    NanoColabError,
    NanoColabUnavailableError,
    backoff_delay,
    detail_message,
    idempotency_header,
    parse_retry_after,
    repr_digest_sha256,
    url_allowed,
)
from services.nanocolab_problems import PROBLEM_TO_ERR
from tests.helpers.environment import LIMITS, fake_lock
from tests.helpers.nanocolab_fake import (
    IMAGES,
    ROUTES,
    SPEC,
    SPEC_PATH,
    STORAGE_URL,
    install,
    schema_validator,
)
from utils import cache_utils

# docs/api/nanocolab-v1.openapi.json of nano-colab PR #41 (restore a task's files)
PINNED_COMMIT = "8ca986cc5c0716c9980cedfaff250918a6d1daf1"
PINNED_SHA256 = "cab14a6b4672e381dbf5e3bc8bf8a026ca49dbe3fcaa8aca41d6220c1027364d"
USER = "0192aaaa-bbbb-7ccc-8ddd-eeeeffff0000"
READINESS = "/v1/events/{external_id}/readiness"
LAUNCH = "/v1/workspaces/{workspace_id}/launch"
RESTART = "/v1/workspaces/{workspace_id}/restart"


@pytest.fixture
def fake(monkeypatch, tmp_path):
    return install(monkeypatch, tmp_path)


@pytest.fixture
def client(fake):
    built = NanoColabClient.from_config()
    assert built is not None
    return built


def test_vendored_spec_is_the_pinned_file():
    assert hashlib.sha256(SPEC_PATH.read_bytes()).hexdigest() == PINNED_SHA256
    assert SPEC["info"]["version"] == "2.4.0"


def test_every_route_the_fake_serves_is_in_the_spec_and_current():
    for method, template in ROUTES:
        assert not SPEC["paths"][template][method.lower()].get("deprecated")


def test_every_mapped_problem_code_is_in_the_catalogue():
    catalogue = set(SPEC["components"]["schemas"]["ProblemCode"]["enum"])
    assert set(PROBLEM_TO_ERR) <= catalogue


def test_the_key_needs_exactly_the_scopes_of_the_calls_it_makes():
    needed = set()
    for method, template in ROUTES:
        operation = SPEC["paths"][template][method.lower()]
        accepted = set(operation.get("x-accepted-scopes") or [])
        accepted |= {operation["x-required-scope"]} if operation.get("x-required-scope") else set()
        # A block needs manage, so stop's accepted pair resolves to the stronger scope
        if len(accepted) > 1:
            assert accepted & REQUIRED_SCOPES == accepted
        needed |= accepted
    assert needed == REQUIRED_SCOPES


def test_the_fake_limits_match_the_schema():
    schema_validator("/components/schemas/LimitsResponse").validate(LIMITS)


def test_full_client_flow_matches_the_spec(fake, client, tmp_path):
    limits, etag = client.limits()
    assert limits["roster"]["users_per_request_max"] == 200
    assert client.limits(etag) == (None, etag)
    catalog = client.catalog()
    assert [image["kind"] for image in catalog["images"]] == ["python", "python", "custom"]
    base = next(image for image in catalog["images"] if image["image_id"] == "python-3.12")
    required = [(p["name"], p["version"]) for p in base["required_packages"]]
    lock = fake_lock(parse_requirements("pandas==2.3.3"), required, "3.12")
    built = client.request_image("python-3.12", lock, "Olympiad", "lavbench:user:a")
    assert built["kind"] == "custom" and built["build_state"] == "READY"
    assert client.request_image("python-3.12", lock, "Olympiad", "lavbench:user:a") == built
    assert client.get_image(built["image_id"])["digest"] == built["digest"]

    package = tmp_path / "package.zip"
    package.write_bytes(b"PK" + b"\0" * 64)
    sha = hashlib.sha256(package.read_bytes()).hexdigest()
    sent = []
    started = client.start_asset_upload("lb-abc-v1", package.stat().st_size, sha)
    client.upload_asset(started["upload"], str(package), sent.append)
    assert sent[-1] == package.stat().st_size
    asset = client.complete_asset_upload("lb-abc-v1")
    assert asset["state"] == "READY"
    assert client.get_asset("lb-abc-v1")["state"] == "READY"

    payload = {
        **_minimal_event(),
        "name": "Olympiad - Round 1",
        "ends_at": "2099-11-16T12:03:00+00:00",
        "retention_days": 30,
        "idle_shutdown_seconds": 3600,
        "published": True,
        "export_paths": ["image-classification/solution.ipynb"],
    }
    event = client.put_event("stage-1", payload)
    assert event["environment_digest"].endswith("a" * 64)
    assert client.get_readiness("stage-1")["status"] == "READY"
    roster = client.ensure_roster("stage-1", ["user-2", "user-3"], "lavbench:job:sync")
    assert [row["external_user_id"] for row in roster["workspaces"]] == ["user-2", "user-3"]
    workspace = client.ensure_workspace("stage-1", USER)
    workspace_id = workspace["workspace_id"]
    assert len(client.list_workspaces("stage-1")["workspaces"]) == 3
    launch = client.launch(workspace_id, USER)
    assert launch["launch_token"] and launch["session_ends_at"]
    access = client.start_staff_session(
        workspace_id, USER, "admin-1", "Alias 7", "lavbench:user:admin-1", "Checking a bug"
    )
    assert access["launch_token"]
    ended = client.end_staff_session(workspace_id, access["session_id"], USER, "lavbench:user:a")
    assert ended["end_cause"] == "END"
    restarted = client.restart_workspace(workspace_id, USER, "lavbench:user:a", "STAFF", "k-1")
    assert restarted["operation"]["kind"] == "RESTART"
    fake.workspaces[workspace_id]["operation"]["state"] = "SUCCEEDED"
    restored = client.restore_workspace(
        workspace_id, USER, "lavbench:user:a", "STUDENT", "k-2", "image-classification"
    )
    assert (restored["operation"]["kind"], restored["operation"]["restarts"]) == ("RESTORE", False)
    assert fake.requests[-1][3]["folder"] == "image-classification"
    # A run's files are read from its own folder; the path names the file, run_id the folder
    run_id = "0123456789abcdef0123456789abcdef"
    path = "image-classification/.submission/solution.ipynb"
    stored = f"image-classification/.submission/{run_id}/solution.ipynb"
    fake.put_file(workspace_id, stored, b'{"cells": []}')
    described = client.export_describe(workspace_id, USER, [path], run_id)
    [meta] = described["files"]
    assert (meta["status"], meta["size"]) == ("OK", 13)
    target = io.BytesIO()
    committed = (13, meta["sha256"])
    exported = client.export_raw(workspace_id, USER, path, target, 1024, run_id, committed)
    assert target.getvalue() == b'{"cells": []}'
    assert (exported["sha256"], exported["source"]) == (meta["sha256"], "LIVE")
    # Headers that disagree with the commitment refuse the file before its body is read
    with pytest.raises(CommitmentMismatchError):
        client.export_raw(workspace_id, USER, path, io.BytesIO(), 1024, run_id, (14, committed[1]))
    latest = io.BytesIO()
    fake.put_file(workspace_id, "image-classification/.submission/latest.json", b"{}")
    client.export_raw(
        workspace_id, USER, "image-classification/.submission/latest.json", latest, 4096
    )
    assert latest.getvalue() == b"{}"
    stopped = client.stop_workspace(
        workspace_id, USER, "lavbench:user:a", "STAFF", "Copying from a phone", block=True
    )
    assert stopped["block"]["reason"] == "Copying from a phone"
    assert client.release_workspace(workspace_id, USER, "lavbench:user:a")["block"] is None
    assert [event["external_id"] for event in client.list_events()] == ["stage-1"]
    cancelled = client.cancel_event("stage-1", "lavbench:job:sync", "Stage deleted")
    assert cancelled["cancelled_at"]
    assert {call[1] for call in fake.calls} == {template for _, template in ROUTES}


def test_list_joins_every_page(fake, client):
    client.put_event("stage-1", {**_minimal_event(), "max_attendance": 5, "published": True})
    users = [f"user-{n}" for n in range(5)]
    client.ensure_roster("stage-1", users, "lavbench:job:sync")
    fake.page_size = 2
    listed = client.list_workspaces("stage-1")
    assert sorted(row["external_user_id"] for row in listed["workspaces"]) == users
    assert listed["next_cursor"] is None
    assert sum(1 for call in fake.calls if call[0] == "GET" and "workspaces" in call[1]) == 3


def test_the_list_asks_for_the_largest_page_nanocolab_serves():
    operation = SPEC["paths"]["/v1/events/{external_id}/workspaces"]["get"]
    limit = next(p for p in operation["parameters"] if p["name"] == "limit")
    assert limit["schema"]["maximum"] == WORKSPACE_PAGE


def test_restart_sends_one_quoted_key_on_every_attempt(fake, client, monkeypatch):
    monkeypatch.setattr(nanocolab_client.time, "sleep", lambda _s: None)
    monkeypatch.setattr(Config, "NANOCOLAB_MAX_ATTEMPTS", 3)
    fake.fail("POST", RESTART, status=503)
    with pytest.raises(NanoColabUnavailableError):
        client.restart_workspace("a" * 64, USER, "lavbench:user:a", "STUDENT", 'k"1')
    keys = [headers["Idempotency-Key"] for _m, _t, headers, _b in fake.requests]
    assert keys == ['"k\\"1"'] * 3
    with pytest.raises(ValueError):
        idempotency_header("é")


def test_a_key_still_in_progress_is_retried_once(fake, client, monkeypatch):
    slept = []
    monkeypatch.setattr(nanocolab_client.time, "sleep", slept.append)
    fake.fail("POST", RESTART, "IDEMPOTENCY_REQUEST_IN_PROGRESS", retry_after_seconds=1)
    with pytest.raises(NanoColabError) as raised:
        client.restart_workspace("a" * 64, USER, "lavbench:user:a", "STUDENT", "k-1")
    assert raised.value.code == "IDEMPOTENCY_REQUEST_IN_PROGRESS"
    assert (len(fake.calls), slept) == (2, [1.0])


def _exporting_workspace(fake, client):
    client.put_event("stage-1", {**_minimal_event(), "published": True})
    return client.ensure_workspace("stage-1", USER)["workspace_id"]


def test_raw_export_is_capped_and_verified(fake, client):
    workspace_id = _exporting_workspace(fake, client)
    fake.put_file(workspace_id, "task/submission.parquet", b"x" * 100)
    with pytest.raises(NanoColabError) as raised:
        client.export_raw(workspace_id, USER, "task/submission.parquet", io.BytesIO(), 99)
    assert raised.value.status == 413
    fake.raw_body = b"x" * 99
    with pytest.raises(ExportIntegrityError):
        client.export_raw(workspace_id, USER, "task/submission.parquet", io.BytesIO(), 100)
    fake.raw_body = b"y" * 100
    with pytest.raises(ExportIntegrityError):
        client.export_raw(workspace_id, USER, "task/submission.parquet", io.BytesIO(), 100)


def test_raw_export_errors_keep_their_status(fake, client):
    workspace_id = _exporting_workspace(fake, client)
    with pytest.raises(NanoColabError) as raised:
        client.export_raw(workspace_id, USER, "task/submission.parquet", io.BytesIO(), 100)
    assert raised.value.status == 404
    template = "/v1/workspaces/{workspace_id}/export/raw"
    fake.fail("POST", template, "ARCHIVE_NOT_READY", retry_after_seconds=30)
    with pytest.raises(NanoColabError) as raised:
        client.export_raw(workspace_id, USER, "task/submission.parquet", io.BytesIO(), 100)
    assert (raised.value.status, raised.value.retry_after) == (409, 30)
    assert raised.value.code == "ARCHIVE_NOT_READY"


def test_a_cancelled_event_refuses_later_puts(fake, client):
    client.put_event("stage-1", _minimal_event())
    client.cancel_event("stage-1", "lavbench:job:sync", "Stage deleted")
    with pytest.raises(NanoColabError) as raised:
        client.put_event("stage-1", _minimal_event())
    assert raised.value.status == 409


@pytest.mark.parametrize(
    ("image_id", "profile", "status", "code"),
    [
        ("python-3.12", {}, 422, "IMAGE_IS_PYTHON_BASE"),
        ("env-building", {}, 409, "IMAGE_NOT_READY"),
        ("env-ready", {"compute_kind": "GPU", "gpu_type": "nvidia-l4"}, 422, "PROFILE_NOT_ALLOWED"),
    ],
)
def test_an_event_runs_only_a_ready_environment_on_a_cpu(
    fake, client, image_id, profile, status, code
):
    building = {**IMAGES[2], "image_id": "env-building", "build_state": "BUILDING", "digest": None}
    fake.images.append(building)
    event = _minimal_event()
    event.update(image_id=image_id, profile={**event["profile"], **profile})
    with pytest.raises(NanoColabError) as raised:
        client.put_event("stage-1", event)
    assert (raised.value.status, raised.value.code) == (status, code)


def test_repr_digest_parsing():
    digest = hashlib.sha256(b"abc").hexdigest()
    encoded = base64.b64encode(bytes.fromhex(digest)).decode()
    assert repr_digest_sha256(f"sha-256=:{encoded}:") == digest
    assert repr_digest_sha256(f"sha-512=:AAAA:, sha-256=:{encoded}:") == digest
    assert repr_digest_sha256("sha-256=:AAAA:") is None
    assert repr_digest_sha256("") is None


def test_a_problem_gives_its_code_detail_and_fields(fake, client):
    template = "/v1/events/{external_id}"
    fake.fail("PUT", template, "EVENT_FIELDS_FROZEN", detail="Published", fields=["image_id"])
    with pytest.raises(NanoColabError) as raised:
        client.put_event("stage-1", _minimal_event())
    assert (raised.value.status, raised.value.code) == (409, "EVENT_FIELDS_FROZEN")
    assert raised.value.message == "Published (image_id)"
    assert raised.value.problem["fields"] == ["image_id"]
    assert detail_message({"detail": {"not": "a string"}}) == ""


def test_retry_after_is_kept_and_not_slept_on(fake, client, monkeypatch):
    monkeypatch.setattr(nanocolab_client.time, "sleep", lambda _s: pytest.fail("slept"))
    fake.fail(
        "PUT",
        "/v1/events/{external_id}/workspaces/{external_user_id}",
        "NOTEBOOK_SERVICE_PREPARING",
        retry_after_seconds=30,
    )
    with pytest.raises(NanoColabUnavailableError) as raised:
        client.ensure_workspace("stage-1", "user-1")
    assert (raised.value.retry_after, raised.value.code) == (30, "NOTEBOOK_SERVICE_PREPARING")


def test_retry_after_is_read_in_both_forms():
    now = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    assert parse_retry_after("120", now) == 120
    assert parse_retry_after(format_datetime(now + timedelta(seconds=90), usegmt=True), now) == 90
    assert parse_retry_after(format_datetime(now - timedelta(seconds=90), usegmt=True), now) == 1
    assert parse_retry_after("soon", now) is None


def test_the_edge_rate_limit_is_busy_without_a_body(fake, client, monkeypatch):
    monkeypatch.setattr(Config, "NANOCOLAB_BUSY_RETRY_SECONDS", 7)
    fake.fail("GET", READINESS, status=429)
    with pytest.raises(NanoColabUnavailableError) as raised:
        client.get_readiness("stage-1")
    assert (raised.value.status, raised.value.retry_after, raised.value.code) == (429, 7, None)
    when = format_datetime(datetime.now(UTC) + timedelta(seconds=40), usegmt=True)
    fake.fail("GET", READINESS, status=429, headers={"Retry-After": when})
    with pytest.raises(NanoColabUnavailableError) as raised:
        client.get_readiness("stage-1")
    assert 30 < raised.value.retry_after <= 41


def test_a_concurrent_update_is_retried_once(fake, client, monkeypatch):
    slept = []
    monkeypatch.setattr(nanocolab_client.time, "sleep", slept.append)
    fake.fail("PUT", "/v1/events/{external_id}", "CONCURRENT_UPDATE", retry_after_seconds=1)
    with pytest.raises(NanoColabError):
        client.put_event("stage-1", _minimal_event())
    assert (len(fake.calls), slept) == (2, [1.0])


def test_a_request_is_answered_busy_at_once_without_waiting(app, fake, client, monkeypatch):
    slept = []
    monkeypatch.setattr(nanocolab_client.time, "sleep", slept.append)
    fake.fail("PUT", "/v1/events/{external_id}", "CONCURRENT_UPDATE", retry_after_seconds=1)
    with app.test_request_context(), pytest.raises(NanoColabError) as raised:
        client.put_event("stage-1", _minimal_event())
    assert (len(fake.calls), slept, raised.value.retry_after) == (1, [], 1)


class _Clock:
    """Stands in for the client's time module: sleeping moves the clock, nothing waits."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class _LongestWait:
    """Stands in for the jitter source: records each range and waits its full length."""

    def __init__(self):
        self.ranges = []

    def uniform(self, low, high):
        self.ranges.append((low, high))
        return high


@pytest.fixture
def clock(monkeypatch):
    stand_in = _Clock()
    monkeypatch.setattr(nanocolab_client, "time", stand_in)
    return stand_in


def _timed(fake, monkeypatch, clock, seconds, error=None):
    """Record each attempt's timeout; every attempt takes ``seconds`` or raises ``error``."""
    timeouts = []
    send = fake.send

    def recording(request, **kwargs):
        timeouts.append(kwargs["timeout"])
        clock.now += seconds
        if error is not None:
            raise error
        return send(request, **kwargs)

    monkeypatch.setattr(fake, "send", recording)
    return timeouts


def test_5xx_without_retry_after_is_retried_with_full_jitter(fake, client, clock, monkeypatch):
    jitter = _LongestWait()
    monkeypatch.setattr(nanocolab_client, "_rng", jitter)
    monkeypatch.setattr(Config, "NANOCOLAB_MAX_ATTEMPTS", 3)
    monkeypatch.setattr(Config, "NANOCOLAB_RETRY_BASE_SECONDS", 0.5)
    fake.fail("GET", READINESS, status=503)
    with pytest.raises(NanoColabUnavailableError):
        client.get_readiness("stage-1")
    assert len(fake.calls) == 3
    assert jitter.ranges == [(0, 0.5), (0, 1.0)]
    assert clock.sleeps == [0.5, 1.0]


def test_backoff_is_random_up_to_the_exponential_bound(monkeypatch):
    monkeypatch.setattr(Config, "NANOCOLAB_RETRY_BASE_SECONDS", 0.5)
    delays = [backoff_delay(2) for _ in range(200)]
    assert all(0 <= delay <= 2.0 for delay in delays)
    assert len(set(delays)) > 1


def test_one_deadline_covers_every_attempt(fake, client, clock, monkeypatch):
    monkeypatch.setattr(nanocolab_client, "_rng", _LongestWait())
    monkeypatch.setattr(Config, "NANOCOLAB_MAX_ATTEMPTS", 5)
    monkeypatch.setattr(Config, "NANOCOLAB_RETRY_BASE_SECONDS", 2.0)
    client.timeout = 5.0
    timeouts = _timed(fake, monkeypatch, clock, 1.0)
    fake.fail("GET", READINESS, status=503)
    with pytest.raises(NanoColabUnavailableError):
        client.get_readiness("stage-1")
    # 1 s answer, 2 s wait, 1 s answer; the next 4 s wait would pass the 5 s deadline
    assert timeouts == [5.0, 2.0]
    assert clock.sleeps == [2.0]


def test_a_timeout_spends_the_budget_and_is_not_retried(fake, client, clock, monkeypatch):
    client.timeout = 5.0
    timeouts = _timed(fake, monkeypatch, clock, 5.0, requests.Timeout("slow"))
    with pytest.raises(NanoColabUnavailableError):
        client.get_readiness("stage-1")
    assert timeouts == [5.0]
    assert clock.sleeps == []


def test_launch_is_never_retried(fake, client, monkeypatch):
    monkeypatch.setattr(nanocolab_client.time, "sleep", lambda _s: pytest.fail("slept"))
    fake.fail("POST", LAUNCH, "NOTEBOOK_SERVICE_PREPARING")
    with pytest.raises(NanoColabUnavailableError):
        client.launch("a" * 64, "user-1")
    assert len(fake.calls) == 1


def test_a_full_process_refuses_at_once(fake, client, monkeypatch):
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(nanocolab_client, "_slots", slots)
    monkeypatch.setattr(Config, "NANOCOLAB_BUSY_RETRY_SECONDS", 7)
    assert slots.acquire(blocking=False)
    with pytest.raises(NanoColabBusyError) as raised:
        client.catalog()
    assert (raised.value.status, raised.value.retry_after) == (503, 7)
    assert fake.calls == []
    slots.release()
    client.catalog()
    # The call gave its slot back, failed or not
    fake.fail("GET", "/v1/images", "INSUFFICIENT_SCOPE")
    with pytest.raises(NanoColabError):
        client.catalog()
    assert slots.acquire(blocking=False)


def test_the_circuit_opens_after_failures_in_a_row(fake, client, monkeypatch, redis_flush):
    if cache_utils.get_coordination_client() is None:
        pytest.skip("Redis unavailable")
    monkeypatch.setattr(Config, "NANOCOLAB_BREAKER_FAILURES", 2)
    monkeypatch.setattr(Config, "NANOCOLAB_BREAKER_COOLDOWN_SECONDS", 30)
    fake.fail("POST", LAUNCH, status=503)
    for _ in range(2):
        with pytest.raises(NanoColabUnavailableError):
            client.launch("a" * 64, "user-1")
    calls = len(fake.calls)
    with pytest.raises(NanoColabBusyError) as raised:
        client.catalog()
    assert 0 < raised.value.retry_after <= 30
    assert len(fake.calls) == calls
    # Once the cool-down is over, a successful trial call closes the circuit
    redis = cache_utils.get_coordination_client()
    redis.hset(nanocolab_client.CIRCUIT_KEY, "opened", 1)
    client.catalog()
    assert not redis.exists(nanocolab_client.CIRCUIT_KEY)
    client.catalog()


def test_answers_and_retry_after_never_open_the_circuit(fake, client, monkeypatch, redis_flush):
    if cache_utils.get_coordination_client() is None:
        pytest.skip("Redis unavailable")
    monkeypatch.setattr(Config, "NANOCOLAB_BREAKER_FAILURES", 1)
    fake.fail("GET", "/v1/images", "INSUFFICIENT_SCOPE")
    with pytest.raises(NanoColabError):
        client.catalog()
    fake.fail("GET", "/v1/images", status=503, headers={"Retry-After": "30"})
    with pytest.raises(NanoColabUnavailableError) as raised:
        client.catalog()
    assert not isinstance(raised.value, NanoColabBusyError)
    del fake.failures[("GET", "/v1/images")]
    client.catalog()


def test_busy_answers_never_open_the_circuit(fake, client, monkeypatch, redis_flush):
    if cache_utils.get_coordination_client() is None:
        pytest.skip("Redis unavailable")
    monkeypatch.setattr(Config, "NANOCOLAB_BREAKER_FAILURES", 2)
    for status, headers in [(429, {"Retry-After": "5"}), (429, {}), (503, {"Retry-After": "5"})]:
        fake.fail("GET", "/v1/images", status=status, headers=headers)
        for _ in range(20):
            with pytest.raises(NanoColabUnavailableError) as raised:
                client.catalog()
            assert not isinstance(raised.value, NanoColabBusyError)
    del fake.failures[("GET", "/v1/images")]
    client.catalog()


def test_an_open_export_circuit_leaves_other_calls_working(fake, client, monkeypatch, redis_flush):
    redis = cache_utils.get_coordination_client()
    if redis is None:
        pytest.skip("Redis unavailable")
    monkeypatch.setattr(Config, "NANOCOLAB_BREAKER_COOLDOWN_SECONDS", 30)
    redis.hset(nanocolab_client.EXPORT_CIRCUIT_KEY, mapping={"opened": int(time.time())})
    calls = len(fake.calls)
    with pytest.raises(NanoColabBusyError):
        client.export_describe(
            "a" * 64, "user-1", ["task1/.submission/submission.parquet"], "0" * 32
        )
    with pytest.raises(NanoColabBusyError):
        client.export_raw("a" * 64, "user-1", "task1/x", io.BytesIO(), 10)
    assert len(fake.calls) == calls
    client.catalog()


def test_one_session_per_process(fake, monkeypatch):
    first, second = NanoColabClient.from_config(), NanoColabClient.from_config()
    assert first.session is second.session
    monkeypatch.setattr(nanocolab_client.os, "getpid", lambda: -1)
    assert NanoColabClient.from_config().session is not first.session


class _BrokenRedis:
    def eval(self, *args):
        raise ConnectionError("redis down")

    def delete(self, *keys):
        raise ConnectionError("redis down")


@pytest.mark.parametrize("redis", [None, _BrokenRedis()])
def test_the_circuit_fails_open_without_redis(fake, client, monkeypatch, redis):
    monkeypatch.setattr(cache_utils, "get_coordination_client", lambda: redis)
    monkeypatch.setattr(Config, "NANOCOLAB_BREAKER_FAILURES", 1)
    fake.fail("POST", LAUNCH, status=503)
    for _ in range(2):
        with pytest.raises(NanoColabUnavailableError) as raised:
            client.launch("a" * 64, "user-1")
        assert not isinstance(raised.value, NanoColabBusyError)
    assert len(fake.calls) == 2


def test_redirects_are_errors(fake, client):
    fake.fail("GET", "/v1/images", status=302)
    with pytest.raises(NanoColabError):
        client.catalog()


@pytest.mark.parametrize(
    ("url", "insecure", "allowed"),
    [
        ("https://storage.example/upload?sig=1", False, True),
        ("http://storage.example/upload", False, False),
        ("http://storage.example/upload", True, False),
        ("http://localhost:9000/nanocolab-uploads/x?X-Amz-Signature=1", False, False),
        ("http://localhost:9000/nanocolab-uploads/x?X-Amz-Signature=1", True, True),
        ("http://127.0.0.1:9000/nanocolab-uploads/x", True, True),
        ("https://user:pw@storage.example/x", False, False),
        ("ftp://storage.example/x", True, False),
    ],
)
def test_url_rules(url, insecure, allowed):
    assert url_allowed(url, insecure) is allowed


def test_upload_refuses_plain_http_and_credentials(client, tmp_path):
    package = tmp_path / "p.zip"
    package.write_bytes(b"x" * 30)
    with pytest.raises(NanoColabError):
        client.upload_asset({"url": "http://evil.example/x", "method": "PUT"}, str(package), print)
    with pytest.raises(NanoColabError):
        client.upload_asset(
            {"url": f"{STORAGE_URL}/x", "method": "PUT", "headers": {"Authorization": "x"}},
            str(package),
            print,
        )


def test_client_is_off_without_url_key_or_https(monkeypatch, tmp_path):
    install(monkeypatch, tmp_path)
    assert NanoColabClient.from_config() is not None
    monkeypatch.setattr(Config, "NANOCOLAB_API_KEY_FILE", str(tmp_path / "missing"))
    assert NanoColabClient.from_config() is None
    install(monkeypatch, tmp_path)
    monkeypatch.setattr(Config, "NANOCOLAB_API_URL", "http://nanocolab.example")
    assert NanoColabClient.from_config() is None
    monkeypatch.setattr(Config, "NANOCOLAB_API_URL", "")
    assert NanoColabClient.from_config() is None


def test_transport_errors_become_unavailable(monkeypatch, tmp_path):
    install(monkeypatch, tmp_path)

    class Broken(requests.adapters.BaseAdapter):
        def send(self, request, **kwargs):
            raise requests.ConnectionError("down")

        def close(self):
            return None

    def session():
        new = requests.Session()
        new.mount("https://", Broken())
        return new

    monkeypatch.setattr(nanocolab_client, "_new_session", session)
    monkeypatch.setattr(nanocolab_client, "_session", None)
    monkeypatch.setattr(nanocolab_client.time, "sleep", lambda _s: None)
    built = NanoColabClient.from_config()
    with pytest.raises(NanoColabUnavailableError):
        built.catalog()


def test_problem_schema_accepts_extension_members():
    validator = schema_validator("/components/schemas/Problem")
    body = {"type": "t", "title": "T", "status": 409, "detail": "d", "code": "EVENT_ENDED"}
    validator.validate({**body, "fields": ["x"], "retry_after_seconds": 3})


def test_upload_sends_the_signed_headers_and_accepts_a_stored_zip(fake, client, tmp_path):
    package = tmp_path / "p.zip"
    package.write_bytes(b"z" * 40)
    sha = hashlib.sha256(package.read_bytes()).hexdigest()
    target = client.start_asset_upload("lb-ghi-v1", 40, sha)["upload"]
    assert target["headers"]["If-None-Match"] == "*"
    client.upload_asset(target, str(package), lambda _n: None)
    # A retry after a lost answer finds the ZIP stored and moves on to complete
    client.upload_asset(target, str(package), lambda _n: None)
    assert fake.uploads["lb-ghi-v1"] == package.read_bytes()
    unsigned = {**target, "headers": {"Content-Type": "application/zip"}}
    with pytest.raises(AssertionError):
        client.upload_asset(unsigned, str(package), lambda _n: None)


def test_fake_storage_checks_hash(fake, client, tmp_path):
    package = tmp_path / "p.zip"
    package.write_bytes(b"y" * 40)
    started = client.start_asset_upload("lb-def-v1", 40, "0" * 64)
    with pytest.raises(AssertionError):
        client.upload_asset(started["upload"], str(package), lambda _n: None)
    assert "lb-def-v1" not in fake.uploads


def _minimal_event():
    return {
        "name": "Round",
        "starts_at": "2026-11-16T08:00:00+00:00",
        "ends_at": "2099-11-16T12:00:00+00:00",
        "profile": {"compute_kind": "CPU", "cpu_cores": 2, "memory_gib": 8, "disk_gib": 10},
        "image_id": "env-ready",
        "asset_version": "lb-abc-v1",
        "max_attendance": 3,
        "actor": "lavbench:job:sync",
        "actor_role": "SYSTEM",
    }
