"""Contract tests: the client and the fake both follow the pinned nanoColab /v1 OpenAPI."""

import base64
import hashlib
import io
import threading

import pytest
import requests

from config import Config
from services import nanocolab_client
from services.nanocolab_client import (
    ExportIntegrityError,
    NanoColabBusyError,
    NanoColabClient,
    NanoColabError,
    NanoColabUnavailableError,
    backoff_delay,
    detail_message,
    repr_digest_sha256,
    url_allowed,
)
from tests.helpers.nanocolab_fake import (
    ROUTES,
    SPEC,
    SPEC_PATH,
    STORAGE_URL,
    install,
    schema_validator,
    validate_response,
)
from utils import cache_utils

# The spec is docs/api/nanocolab-v1.openapi.json of nano-colab fix/lavbench-integration
PINNED_COMMIT = "543ac6d2b1ead155f9deff4ffefc247dd2c9c4c7"
PINNED_SHA256 = "081a37e2aeefc8c8e8caa3386e21c2a18de7ba23e964f847718ff75ee23b6dbd"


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
    assert SPEC["info"]["version"] == "1.0.0"


def test_every_route_the_fake_serves_is_in_the_spec():
    for method, template in ROUTES:
        assert method.lower() in SPEC["paths"][template]


def test_full_client_flow_matches_the_spec(fake, client, tmp_path):
    catalog = client.catalog()
    assert catalog["images"][0]["image_id"] == "python-ml"
    assert [p["id"] for p in catalog["profiles"]] == ["cpu-compact", "cpu-standard"]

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
        "name": "Olympiad - Round 1",
        "starts_at": "2026-11-16T08:00:00+00:00",
        "ends_at": "2099-11-16T12:03:00+00:00",
        "profile": {
            "compute_kind": "CPU",
            "cpu_cores": 2,
            "memory_gib": 8,
            "disk_gib": 10,
            "gpu_type": None,
        },
        "image_id": "python-ml",
        "asset_version": "lb-abc-v1",
        "max_attendance": 3,
        "retention_days": 30,
        "published": True,
        "export_paths": ["image-classification/solution.ipynb"],
        "actor": "lavbench-sync",
    }
    event = client.put_event("stage-1", payload)
    assert event["environment_digest"].endswith("a" * 64)
    assert client.get_readiness("stage-1")["status"] == "READY"
    workspace = client.ensure_workspace("stage-1", "0192aaaa-bbbb-7ccc-8ddd-eeeeffff0000")
    launch = client.launch(workspace["workspace_id"], "0192aaaa-bbbb-7ccc-8ddd-eeeeffff0000")
    assert launch["launch_token"]
    path = "image-classification/solution.ipynb"
    fake.put_file(workspace["workspace_id"], path, b'{"cells": []}')
    meta = client.export_metadata(workspace["workspace_id"], USER, path)
    assert (meta["status"], meta["size"]) == ("OK", 13)
    target = io.BytesIO()
    exported = client.export_raw(workspace["workspace_id"], USER, path, target, 1024)
    assert target.getvalue() == b'{"cells": []}'
    assert (exported["sha256"], exported["source"]) == (meta["sha256"], "LIVE")
    assert [event["external_id"] for event in client.list_events()] == ["stage-1"]
    cancelled = client.cancel_event("stage-1", "lavbench-sync", "Stage deleted")
    assert cancelled["cancelled_at"]
    assert {call[1] for call in fake.calls} == {template for _, template in ROUTES}


USER = "0192aaaa-bbbb-7ccc-8ddd-eeeeffff0000"


def _exporting_workspace(fake, client):
    client.put_event("stage-1", {**_minimal_event(), "ends_at": "2099-11-16T12:00:00+00:00"})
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
    fake.fail("POST", template, 409, "The archive is not ready", {"Retry-After": "30"})
    with pytest.raises(NanoColabError) as raised:
        client.export_raw(workspace_id, USER, "task/submission.parquet", io.BytesIO(), 100)
    assert (raised.value.status, raised.value.retry_after) == (409, 30)


def test_a_cancelled_event_refuses_later_puts(fake, client):
    client.put_event("stage-1", _minimal_event())
    client.cancel_event("stage-1", "lavbench-sync", "Stage deleted")
    with pytest.raises(NanoColabError) as raised:
        client.put_event("stage-1", _minimal_event())
    assert raised.value.status == 409


def test_repr_digest_parsing():
    digest = hashlib.sha256(b"abc").hexdigest()
    encoded = base64.b64encode(bytes.fromhex(digest)).decode()
    assert repr_digest_sha256(f"sha-256=:{encoded}:") == digest
    assert repr_digest_sha256(f"sha-512=:AAAA:, sha-256=:{encoded}:") == digest
    assert repr_digest_sha256("sha-256=:AAAA:") is None
    assert repr_digest_sha256("") is None


@pytest.mark.parametrize(
    ("detail", "message"),
    [
        ("Unknown workspace image", "Unknown workspace image"),
        (
            {"message": "These fields cannot change after the event is published", "fields": ["x"]},
            "These fields cannot change after the event is published (x)",
        ),
        (
            [{"loc": ["body", "max_attendance"], "msg": "too small", "type": "x"}],
            "max_attendance: too small",
        ),
    ],
)
def test_the_three_error_shapes_map_to_one_message(fake, client, detail, message):
    template = "/v1/events/{external_id}"
    status = 422 if isinstance(detail, list) else 409
    validate_response(template, "PUT", status, {"detail": detail})
    fake.fail("PUT", template, status, detail)
    with pytest.raises(NanoColabError) as raised:
        client.put_event("stage-1", _minimal_event())
    assert raised.value.status == status
    assert raised.value.message == message
    assert detail_message(detail) == message


def test_retry_after_is_kept_and_not_slept_on(fake, client, monkeypatch):
    monkeypatch.setattr(nanocolab_client.time, "sleep", lambda _s: pytest.fail("slept"))
    fake.fail(
        "PUT",
        "/v1/events/{external_id}/workspaces/{external_user_id}",
        503,
        "Preparing",
        {"Retry-After": "30"},
    )
    with pytest.raises(NanoColabUnavailableError) as raised:
        client.ensure_workspace("stage-1", "user-1")
    assert raised.value.retry_after == 30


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
    fake.fail("GET", "/v1/events/{external_id}/readiness", 503, "busy")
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
    fake.fail("GET", "/v1/events/{external_id}/readiness", 503, "busy")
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
    fake.fail("POST", "/v1/workspaces/{workspace_id}/launch", 503, "busy")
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
    fake.fail("GET", "/v1/images", 404, "gone")
    with pytest.raises(NanoColabError):
        client.catalog()
    assert slots.acquire(blocking=False)


def test_the_circuit_opens_after_failures_in_a_row(fake, client, monkeypatch, redis_flush):
    if cache_utils.get_coordination_client() is None:
        pytest.skip("Redis unavailable")
    monkeypatch.setattr(Config, "NANOCOLAB_BREAKER_FAILURES", 2)
    monkeypatch.setattr(Config, "NANOCOLAB_BREAKER_COOLDOWN_SECONDS", 30)
    fake.fail("POST", "/v1/workspaces/{workspace_id}/launch", 503, "down")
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
    fake.fail("GET", "/v1/images", 409, "conflict")
    with pytest.raises(NanoColabError):
        client.catalog()
    fake.fail("GET", "/v1/images", 503, "preparing", {"Retry-After": "30"})
    with pytest.raises(NanoColabUnavailableError) as raised:
        client.catalog()
    assert not isinstance(raised.value, NanoColabBusyError)
    del fake.failures[("GET", "/v1/images")]
    client.catalog()


class _BrokenRedis:
    def eval(self, *args):
        raise ConnectionError("redis down")

    def delete(self, *keys):
        raise ConnectionError("redis down")


@pytest.mark.parametrize("redis", [None, _BrokenRedis()])
def test_the_circuit_fails_open_without_redis(fake, client, monkeypatch, redis):
    monkeypatch.setattr(cache_utils, "get_coordination_client", lambda: redis)
    monkeypatch.setattr(Config, "NANOCOLAB_BREAKER_FAILURES", 1)
    fake.fail("POST", "/v1/workspaces/{workspace_id}/launch", 503, "down")
    for _ in range(2):
        with pytest.raises(NanoColabUnavailableError) as raised:
            client.launch("a" * 64, "user-1")
        assert not isinstance(raised.value, NanoColabBusyError)
    assert len(fake.calls) == 2


def test_redirects_are_errors(fake, client):
    fake.fail("GET", "/v1/images", 302, "moved")
    with pytest.raises(NanoColabError):
        client.catalog()


@pytest.mark.parametrize(
    ("url", "insecure", "allowed"),
    [
        ("https://storage.example/upload?sig=1", False, True),
        ("http://storage.example/upload", False, False),
        ("http://storage.example/upload", True, False),
        ("http://localhost:8090/v1/objects/x", False, False),
        ("http://localhost:8090/v1/objects/x", True, True),
        ("http://127.0.0.1:8090/v1/objects/x", True, True),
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
    monkeypatch.setattr(nanocolab_client.time, "sleep", lambda _s: None)
    built = NanoColabClient.from_config()
    with pytest.raises(NanoColabUnavailableError):
        built.catalog()


def test_error_schema_accepts_every_detail_shape():
    validator = schema_validator("/components/schemas/ErrorResponse")
    for detail in ("text", {"message": "m"}, [{"loc": [], "msg": "m"}]):
        validator.validate({"detail": detail})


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
        "ends_at": "2026-11-16T12:00:00+00:00",
        "profile": {"compute_kind": "CPU", "cpu_cores": 2, "memory_gib": 8, "disk_gib": 10},
        "image_id": "python-ml",
        "asset_version": "lb-abc-v1",
        "max_attendance": 3,
        "actor": "lavbench-sync",
    }
