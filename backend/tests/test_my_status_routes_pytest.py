"""Tests for GET /api/challenges/<id>/my-status: runs left, active runs and queue places."""

from datetime import timedelta

import pytest

from models import Challenge, Submission, Task, db
from services.submission_service import QUEUE_POSITIONS_KEY
from utils.auth_utils import generate_token
from utils.cache_utils import delete_cached
from utils.dates import iso_z, next_local_midnight_utc, utcnow


@pytest.fixture
def status_task(db_session, sample_task, redis_flush):
    sample_task.max_submissions_per_period = None
    sample_task.challenge.max_eval_requests = 5
    db_session.commit()
    return sample_task


def _row(user, task, status="completed", **fields):
    submission = Submission(
        user_id=user.id,
        challenge_id=task.challenge_id,
        task_id=task.id,
        status=status,
        detailed_status=fields.pop("detailed_status", status),
        **fields,
    )
    db.session.add(submission)
    db.session.commit()
    return submission


def _status(client, challenge_id, token):
    return client.get(
        f"/api/challenges/{challenge_id}/my-status",
        headers={"Authorization": f"Bearer {token}"},
    )


def test_counts_runs_left_per_task_and_when_they_reset(
    client, tokens, sample_competitor, status_task
):
    _row(sample_competitor, status_task, public_score=0.5)
    _row(sample_competitor, status_task, public_score=None)
    _row(sample_competitor, status_task, "failed", detailed_status="failed_infra")
    _row(sample_competitor, status_task, created_at=utcnow() - timedelta(days=2))

    body = _status(client, status_task.challenge_id, tokens.competitor).get_json()

    (row,) = body["tasks"]
    assert row["task_id"] == str(status_task.id)
    # A platform failure and yesterday's run do not count today
    assert (row["runs_used_today"], row["daily_limit"], row["runs_left_today"]) == (2, 5, 3)
    challenge = status_task.challenge
    assert row["resets_at"] == iso_z(next_local_midnight_utc(challenge.timezone, utcnow()))
    assert row["period_limit"] is None and row["period_used"] is None
    # Only completed runs with a public score are selectable
    assert row["scored_runs"] == 1
    assert row["submit_paths"] == ["upload"]
    assert body["max_active_runs"] >= 1
    assert body["grace_seconds"] >= 0
    assert body["final_selection_window_seconds"] == 300
    assert body["server_time"].endswith("Z")


def test_rolling_quota_and_queued_runs(client, tokens, sample_competitor, status_task):
    status_task.max_submissions_per_period = 3
    status_task.submission_period_hours = 1
    db.session.commit()
    queued = _row(sample_competitor, status_task, "queued", queue_name="cpu_queue")
    _row(sample_competitor, status_task, "running", queue_name="cpu_queue")
    delete_cached(QUEUE_POSITIONS_KEY)

    body = _status(client, status_task.challenge_id, tokens.competitor).get_json()

    (row,) = body["tasks"]
    assert (row["period_limit"], row["period_used"]) == (3, 2)
    assert row["period_resets_at"].endswith("Z")
    assert body["active_runs"] == 2
    assert body["queued"] == [
        {"submission_id": str(queued.id), "task_id": str(status_task.id), "queue_position": 1}
    ]


def test_other_competitions_are_ignored(client, tokens, sample_competitor, status_task, db_session):
    other = Challenge(
        title="Other",
        start_time=utcnow() - timedelta(hours=1),
        end_time=utcnow() + timedelta(hours=1),
    )
    db_session.add(other)
    db_session.flush()
    other_task = Task(title="Elsewhere", challenge_id=other.id)
    db_session.add(other_task)
    db_session.commit()
    _row(sample_competitor, other_task)

    body = _status(client, status_task.challenge_id, tokens.competitor).get_json()

    assert [row["runs_used_today"] for row in body["tasks"]] == [0]
    # The other competition refuses a competitor registered here
    refused = _status(client, other.id, tokens.competitor)
    assert refused.status_code == 403
    assert refused.get_json()["code"] == "ERR_NOT_REGISTERED"


def test_staff_are_refused(client, tokens, create_user, status_task):
    jury = create_user(username="status_jury", role="jury", jury_challenges=[status_task.challenge])
    db.session.commit()
    for token in (tokens.admin, generate_token(jury.id, "jury")):
        response = _status(client, status_task.challenge_id, token)
        assert response.status_code == 403
        assert response.get_json()["code"] == "ERR_ACCESS_DENIED"


def test_anonymous_is_refused(client, status_task):
    assert client.get(f"/api/challenges/{status_task.challenge_id}/my-status").status_code == 401


def test_query_count_does_not_grow_with_runs_or_tasks(
    client, tokens, sample_competitor, status_task, count_queries
):
    def queries():
        delete_cached(QUEUE_POSITIONS_KEY)
        db.session.expire_all()
        with count_queries() as statements:
            assert _status(client, status_task.challenge_id, tokens.competitor).status_code == 200
        return len(statements)

    _row(sample_competitor, status_task, "queued", queue_name="cpu_queue")
    before = queries()
    for index in range(4):
        task = Task(title=f"More {index}", challenge_id=status_task.challenge_id)
        db.session.add(task)
        db.session.commit()
        for _ in range(3):
            _row(sample_competitor, task, public_score=0.1)
        _row(sample_competitor, task, "queued", queue_name="cpu_queue")
    assert queries() == before
    assert before <= 13


def test_open_task_can_submit(client, tokens, sample_competitor, status_task):
    (row,) = _status(client, status_task.challenge_id, tokens.competitor).get_json()["tasks"]
    assert row["can_submit"] is True
    assert row["blocked"] is None


def test_full_daily_limit_blocks_until_midnight(client, tokens, sample_competitor, status_task):
    for _ in range(5):
        _row(sample_competitor, status_task)

    (row,) = _status(client, status_task.challenge_id, tokens.competitor).get_json()["tasks"]

    assert row["can_submit"] is False
    assert row["blocked"] == {
        "code": "ERR_DAILY_LIMIT_REACHED",
        "limit": 5,
        "resets_at": row["resets_at"],
    }


def test_full_rolling_quota_blocks_while_daily_runs_remain(
    client, tokens, sample_competitor, status_task
):
    status_task.max_submissions_per_period = 2
    status_task.submission_period_hours = 3
    db.session.commit()
    _row(sample_competitor, status_task)
    _row(sample_competitor, status_task)

    (row,) = _status(client, status_task.challenge_id, tokens.competitor).get_json()["tasks"]

    assert row["runs_left_today"] == 3
    assert row["can_submit"] is False
    assert row["blocked"] == {
        "code": "ERR_TASK_LIMIT_REACHED",
        "limit": 2,
        "resets_at": row["period_resets_at"],
    }


def test_active_runs_block_every_task(client, tokens, sample_competitor, status_task, monkeypatch):
    monkeypatch.setattr("config.Config.MAX_ACTIVE_RUNS_PER_USER", 1)
    _row(sample_competitor, status_task, "queued", queue_name="cpu_queue")

    (row,) = _status(client, status_task.challenge_id, tokens.competitor).get_json()["tasks"]

    assert row["can_submit"] is False
    assert row["blocked"] == {"code": "ERR_TOO_MANY_ACTIVE_RUNS", "limit": 1, "resets_at": None}
