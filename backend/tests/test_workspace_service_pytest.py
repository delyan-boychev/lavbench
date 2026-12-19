"""The live workspace list: its cache, the state precedence and the actions per viewer."""

from datetime import UTC, datetime, timedelta

import pytest

from config import Config
from services import workspace_service as ws
from tests.helpers.nanocolab_fake import install
from utils.cache_utils import delete_cached, get_redis_client


def _row(server="RUNNING", **extra):
    return {
        "workspace_id": "w1",
        "external_user_id": "u1",
        "state": "RUNNING",
        "server": {"state": server, "since": "2026-12-04T09:00:00Z"},
        "staff_sessions": [],
        **extra,
    }


OPERATION = {"kind": "RESTART", "state": "QUEUED", "requested_at": "2026-12-04T09:05:00Z"}
BLOCK = {"actor": "lavbench:user:abc", "reason": "Left the room", "since": "2026-12-04T09:06:00Z"}


@pytest.mark.parametrize(
    ("row", "opened", "ended", "fresh", "state"),
    [
        (_row(), True, True, True, "closed"),
        (_row(state="ARCHIVED"), True, False, True, "closed"),
        (_row(block=BLOCK, operation=OPERATION), True, False, True, "kept_closed"),
        (
            _row(operation=OPERATION, problem={"code": "SPAWN_FAILED"}),
            True,
            False,
            True,
            "restarting",
        ),
        (_row(operation={**OPERATION, "state": "SUCCEEDED"}), True, False, True, "running"),
        (_row(problem={"code": "SPAWN_FAILED", "detail": "x"}), True, False, True, "problem"),
        (_row("FAILED"), True, False, True, "problem"),
        (_row("STARTING"), True, False, True, "starting"),
        (_row("STOPPING"), True, False, True, "stopping"),
        (_row("STOPPED"), True, False, True, "stopped"),
        (_row("NONE"), True, False, True, "stopped"),
        (_row("NONE"), False, False, True, "not_opened"),
        (_row(), True, False, False, "unknown"),
        (_row(), False, False, False, "not_opened"),
        (None, True, False, True, "unknown"),
        (None, False, False, True, "not_opened"),
    ],
)
def test_state_follows_the_precedence(row, opened, ended, fresh, state):
    assert ws.workspace_state(row, opened=opened, ended=ended, fresh=fresh) == state


@pytest.mark.parametrize(
    ("state", "row", "role", "actions"),
    [
        ("running", _row(), "admin", ["open", "restart", "restore", "stop"]),
        ("stopped", _row("STOPPED"), "admin", ["restore", "stop"]),
        ("kept_closed", _row("STOPPED", block=BLOCK), "admin", ["release"]),
        ("kept_closed", _row(block=BLOCK), "admin", ["release", "stop"]),
        (
            "running",
            _row(staff_sessions=[{"session_id": "s"}]),
            "admin",
            ["open", "restart", "restore", "stop", "end_access"],
        ),
        ("closed", _row(staff_sessions=[{"session_id": "s"}]), "admin", []),
        ("not_opened", None, "admin", []),
        ("running", _row(), "jury", []),
        ("running", _row(), "competitor", ["restart", "restore"]),
        ("stopped", _row("STOPPED"), "competitor", ["restore"]),
        ("kept_closed", _row(block=BLOCK), "competitor", []),
    ],
)
def test_actions_per_viewer_and_state(state, row, role, actions):
    assert ws.workspace_actions(state, row, role) == actions


def test_jury_sees_no_problem_text_staff_or_block_and_admins_see_names():
    row = _row(
        "FAILED",
        problem={
            "code": "SPAWN_FAILED",
            "detail": "Image pull failed",
            "at": "2026-12-04T09:01:00Z",
        },
        block=None,
        staff_sessions=[
            {
                "session_id": "s1",
                "staff_external_id": "abc",
                "created_at": "2026-12-04T09:00:00Z",
                "expires_at": "2026-12-04T09:30:00Z",
            }
        ],
    )
    names = {"abc": "Ivan Petrov"}
    admin = ws.live_view(
        row,
        opened=True,
        ended=False,
        fresh=True,
        viewer=ws.Viewer(role="admin", staff_names=names),
        timezone="Europe/Sofia",
    )
    jury = ws.live_view(
        row, opened=True, ended=False, fresh=True, viewer=ws.Viewer(role="jury"), timezone="UTC"
    )
    assert admin["problem"] == {
        "code": "SPAWN_FAILED",
        "message": "Image pull failed",
        "at": "2026-12-04T11:01:00+02:00",
    }
    assert admin["staff_access"][0]["by"] == "Ivan Petrov"
    assert jury["problem"]["message"] is None
    assert (jury["staff_access"], jury["kept_closed"], jury["actions"]) == ([], None, [])


def test_waiting_for_capacity_and_usage_only_while_running():
    starting = _row("STARTING", usage={"disk_limit_bytes": 1, "sampled_at": None})
    starting["server"]["launch_phase"] = "WAITING_FOR_CAPACITY"
    view = ws.live_view(
        starting, opened=True, ended=False, fresh=True, viewer=ws.Viewer("admin"), timezone="UTC"
    )
    assert (view["state"], view["waiting_for_capacity"], view["usage"]) == ("starting", True, None)


@pytest.fixture
def fake(monkeypatch, tmp_path, redis_flush):
    fake = install(monkeypatch, tmp_path)
    external_id = "stage-00000000-0000-0000-0000-000000000001"
    fake.events[external_id] = {
        "name": "Round",
        "starts_at": "2026-01-01T00:00:00Z",
        "ends_at": "2099-01-01T00:00:00Z",
        "max_attendance": 5,
        "published_at": "2026-01-01T00:00:00Z",
    }
    fake._create(external_id, ["u1"])
    return fake, external_id


def test_one_list_call_per_fifteen_seconds_and_the_last_copy_when_down(app, fake, monkeypatch):
    fake, external_id = fake
    list_call = ("GET", "/v1/events/{external_id}/workspaces")
    with app.app_context():
        first = ws.live_workspaces(external_id)
        again = ws.live_workspaces(external_id)
        assert fake.calls.count(list_call) == 1
        assert (set(first.rows), first.stale, again.fresh_status) == ({"u1"}, False, True)
        monkeypatch.setattr(ws, "LIST_FRESH_SECONDS", -1)
        fake.fail(*list_call, status=503)
        down = ws.live_workspaces(external_id)
        assert (set(down.rows), down.stale) == ({"u1"}, True)


def test_two_thousand_students_are_two_pages_fetched_once(app, fake):
    fake, external_id = fake
    fake.events[external_id]["max_attendance"] = 2000
    fake._create(external_id, [f"student-{n:04d}" for n in range(1999)])
    list_call = ("GET", "/v1/events/{external_id}/workspaces")
    with app.app_context():
        live = ws.live_workspaces(external_id)
        again = ws.live_workspaces(external_id)
    assert (len(live.rows), len(again.rows), live.stale) == (2000, 2000, False)
    assert fake.calls.count(list_call) == 2


class _Spy:
    """A Redis client that records every command it is sent."""

    def __init__(self, real, sent):
        self._real, self._sent = real, sent

    def __getattr__(self, name):
        method = getattr(self._real, name)

        def call(*args, **kwargs):
            self._sent.append((name, *args))
            return method(*args, **kwargs)

        return call


def test_a_card_reads_only_the_head_and_its_own_row(app, fake, monkeypatch):
    fake, external_id = fake
    fake._create(external_id, ["u2", "u3"])
    with app.app_context():
        ws.live_workspaces(external_id)
        sent = []
        real = get_redis_client()
        monkeypatch.setattr(ws, "get_redis_client", lambda: _Spy(real, sent))
        card = ws.live_workspaces(external_id, ["u2"])
    assert (set(card.rows), card.stale, card.fresh_status) == ({"u2"}, False, True)
    assert sent == [("hmget", ws._list_key(external_id), ["head", "u:u2"])]


def test_an_action_rewrites_only_its_row_and_a_refresh_the_whole_list(app, fake, monkeypatch):
    fake, external_id = fake
    fake._create(external_id, ["u2", "u3"])
    key = ws._list_key(external_id)
    with app.app_context():
        ws.live_workspaces(external_id)
        r = get_redis_client()
        before = r.hgetall(key)
        changed = {**ws.live_workspaces(external_id, ["u2"]).rows["u2"], "restarted": True}
        ws._remember(external_id, {"u2": changed})
        after = r.hgetall(key)
        assert {k for k in after if after[k] != before[k]} == {b"u:u2"}
        # The next read lists u3 no more, and its field goes with the old copy
        gone = next(w for w, row in fake.workspaces.items() if row["external_user_id"] == "u3")
        del fake.workspaces[gone]
        monkeypatch.setattr(ws, "LIST_FRESH_SECONDS", -1)
        ws.live_workspaces(external_id)
        assert set(r.hkeys(key)) == {b"head", b"u:u1", b"u:u2"}
        assert 0 < r.ttl(key) <= ws.LIST_KEEP_SECONDS


def test_bulk_concurrency_never_exceeds_the_calls_of_one_process(monkeypatch):
    monkeypatch.setattr(Config, "NANOCOLAB_MAX_CONCURRENT_CALLS", 16)
    monkeypatch.setattr(Config, "NANOCOLAB_BULK_CONCURRENCY", 64)
    assert ws.bulk_concurrency() == 16
    monkeypatch.setattr(Config, "NANOCOLAB_BULK_CONCURRENCY", 0)
    assert ws.bulk_concurrency() == 1


def test_rows_are_unknown_once_the_controller_is_silent(app, fake):
    fake, external_id = fake
    old = datetime.now(UTC) - timedelta(seconds=ws.STATUS_STALE_SECONDS + 5)
    fake.status_observed_at = old.isoformat().replace("+00:00", "Z")
    with app.app_context():
        delete_cached(ws._list_key(external_id))
        live = ws.live_workspaces(external_id)
    assert live.fresh_status is False
    state = ws.workspace_state(live.rows["u1"], opened=True, ended=False, fresh=live.fresh_status)
    assert state == "unknown"


def test_an_operation_key_repeats_for_one_click_only():
    first = ws.operation_key("admin", "click-1", "w1")
    assert first == ws.operation_key("admin", "click-1", "w1")
    assert first != ws.operation_key("admin", "click-1", "w2")
    assert ws.operation_key("admin", None, "w1") != ws.operation_key("admin", None, "w1")
