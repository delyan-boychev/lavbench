"""Tests for the watchdog task."""

import json
import time
from datetime import timedelta
from unittest.mock import patch

import pytest
import redis

from models import Challenge, Submission, Task, User, db
from services.scoring import MAX_SCORE_RESENDS, resend_score_job, score_time_limits
from tasks import CLAIM_OVERRUN_SECONDS, LOST_MESSAGE_CHECK_SECONDS, watchdog_stuck_submissions
from utils.cache_utils import (
    attempt_claimed_key,
    get_coordination_client,
    record_attempt_claimed,
    score_resends,
)
from utils.dates import utcnow
from utils.metadata import HANDOFF_SECONDS


class TestWatchdogStuckSubmissions:
    @pytest.fixture(autouse=True)
    def setup(self, app, db_session, app_ctx, redis_flush):
        import tasks

        tasks.app = app
        self.seed_basic_data()

    def seed_basic_data(self):
        self.challenge = Challenge(
            title="Watchdog Test",
            description="Test",
            max_eval_requests=5,
            start_time=utcnow() - timedelta(hours=2),
            end_time=utcnow() + timedelta(hours=2),
            is_frozen=False,
        )
        db.session.add(self.challenge)
        db.session.commit()

        self.task = Task(
            title="Task 1",
            challenge_id=self.challenge.id,
            time_limit_sec=300,
            max_submissions_per_period=10,
            metrics_config={"accuracy": {"weight": 1.0, "higher_is_better": True}},
        )
        db.session.add(self.task)

        self.competitor = User(
            username="test_comp",
            password_hash="pbkdf2:sha256:...",
            role="competitor",
            alias_id="Comp-001",
            challenge_id=self.challenge.id,
        )
        self.competitor.set_demographics("Jane", "Doe", "12", "School", "City")
        db.session.add(self.competitor)
        db.session.commit()

    def _create_submission(self, status, executed_at=None, created_at=None, time_limit=300):
        kwargs = {
            "challenge_id": self.challenge.id,
            "task_id": self.task.id,
            "user_id": self.competitor.id,
            "status": status,
            "code_cells": "[]",
            # Dispatch records the limit on every run
            "time_limit_snapshot": time_limit,
        }
        if executed_at is not None:
            kwargs["executed_at"] = executed_at
        if created_at is not None:
            kwargs["created_at"] = created_at
        sub = Submission(**kwargs)
        sub.celery_task_id = f"attempt-{sub.id or 'pending'}-{status}"
        db.session.add(sub)
        db.session.commit()
        return sub

    def test_no_stuck_submissions(self):
        sub = self._create_submission("completed")
        sub.executed_at = utcnow()
        db.session.commit()

        result = watchdog_stuck_submissions()
        assert result.get("timed_out", 0) == 0

    def test_times_out_stuck_queued_submission(self):
        self._create_submission(
            "queued",
            created_at=utcnow() - timedelta(seconds=LOST_MESSAGE_CHECK_SECONDS + 60),
        )
        with patch("utils.cache_utils.invalidate_leaderboard_cache") as invalidate:
            result = watchdog_stuck_submissions()
        assert result.get("timed_out", 0) >= 1
        invalidate.assert_called_once_with(self.challenge.id)
        sub = Submission.query.first()
        assert sub.status == "failed"
        # Never picked up is the platform's fault, so it costs no quota
        assert sub.detailed_status == "failed_infra"
        assert "WATCHDOG" in sub.logs

    def test_does_not_time_out_recent_queued_submission(self):
        self._create_submission("queued", created_at=utcnow())
        result = watchdog_stuck_submissions()
        assert result.get("timed_out", 0) == 0

    def test_times_out_running_submission_exceeded_time_limit(self):
        self._create_submission("running", executed_at=utcnow() - timedelta(seconds=1000))
        result = watchdog_stuck_submissions()
        assert result.get("timed_out", 0) >= 1
        # The runner enforces the limit itself, so this means the worker was lost
        sub = Submission.query.first()
        assert sub.detailed_status == "failed_infra"
        assert "worker lost" in sub.logs

    def test_does_not_time_out_running_within_limit(self):
        self._create_submission("running", executed_at=utcnow() - timedelta(seconds=10))
        result = watchdog_stuck_submissions()
        assert result.get("timed_out", 0) == 0

    def test_uses_dispatch_time_limit_snapshot_not_current(self):
        # Task limit shrank from 900s (dispatch time) to 60s after the run
        # started. The watchdog must keep the dispatch-time budget: 1.5 * 900
        # > 1000s elapsed, so the run must NOT be killed
        self.task.time_limit_sec = 60
        db.session.commit()
        sub = self._create_submission("running", executed_at=utcnow() - timedelta(seconds=1000))
        sub.time_limit_snapshot = 900
        db.session.commit()
        result = watchdog_stuck_submissions()
        assert result.get("timed_out", 0) == 0

    def test_a_running_submission_without_a_snapshot_is_a_platform_failure(self):
        # A generous task limit must not be read in its place
        self.task.time_limit_sec = 3600
        db.session.commit()
        self._create_submission(
            "running", executed_at=utcnow() - timedelta(seconds=10), time_limit=None
        )
        assert watchdog_stuck_submissions().get("timed_out", 0) == 1
        sub = Submission.query.first()
        assert (sub.status, sub.detailed_status) == ("failed", "failed_infra")
        assert "no time limit recorded" in sub.logs

    def test_respects_snapshot_when_shrunk_below_runtime(self):
        sub = self._create_submission("running", executed_at=utcnow() - timedelta(seconds=1000))
        sub.time_limit_snapshot = 60
        db.session.commit()
        result = watchdog_stuck_submissions()
        assert result.get("timed_out", 0) >= 1

    def test_spares_a_run_within_its_time_and_hand_off(self):
        allowance = int(300 * 1.5) + HANDOFF_SECONDS
        sub = self._create_submission(
            "running", executed_at=utcnow() - timedelta(seconds=allowance - 30)
        )
        sub.time_limit_snapshot = 300
        db.session.commit()
        assert watchdog_stuck_submissions().get("timed_out", 0) == 0

    def test_catches_a_run_past_its_time_and_hand_off_whatever_its_scoring(self):
        # Scoring is the score service's own job, so an evaluator adds no time here
        self.task.custom_eval_code = "def evaluate(a, b, c):\n    return {}\n"
        self.task.metrics_config = {"custom_score": {"weight": 1.0}}
        allowance = int(300 * 1.5) + HANDOFF_SECONDS
        sub = self._create_submission(
            "running", executed_at=utcnow() - timedelta(seconds=allowance + 30)
        )
        sub.time_limit_snapshot = 300
        db.session.commit()
        assert watchdog_stuck_submissions().get("timed_out", 0) >= 1
        assert "worker lost" in Submission.query.first().logs

    def test_a_fallback_never_writes_a_score(self):
        from utils.cache_utils import get_redis_client

        r = get_redis_client()
        if not r:
            pytest.skip("Redis unavailable")

        sub = self._create_submission("running")
        fallback_key = f"submission:{sub.id}:fallback"
        fallback_data = {
            "attempt_id": sub.celery_task_id,
            "worker_id": "worker-watchdog",
            "status": "completed",
            "detailed_status": "done",
            "public_score": 0.9,
            "private_score": 0.8,
            "metrics_payload_pub": {"accuracy": 0.9},
            "logs": "recovered via fallback",
        }
        r.set(f"worker:attempt:{sub.celery_task_id}", "worker-watchdog", ex=3600)
        r.set(fallback_key, json.dumps(fallback_data))

        with patch("utils.cache_utils.invalidate_leaderboard_cache") as invalidate:
            result = watchdog_stuck_submissions()
        assert result.get("recovered", 0) >= 1
        invalidate.assert_called_once_with(self.challenge.id)

        db.session.expire_all()
        updated = db.session.get(Submission, sub.id)
        # Only the server's score step completes a run
        assert updated.status == "failed"
        assert (updated.public_score, updated.private_score) == (None, None)
        assert updated.metrics_payload_public is None

    @pytest.mark.parametrize(
        ("detailed", "reported", "expected_detailed", "expected_code"),
        [
            ("failed", "runtime_error", "failed", "runtime_error"),
            # Scoring verdicts come only from the server
            ("failed", "metric_missing", "failed", None),
            # A platform failure carries no verdict of the student's code
            ("failed_infra", "timeout", "failed_infra", None),
            ("failed_infra", "gpu_unavailable", "failed_infra", "gpu_unavailable"),
            # A platform code never ends a run that counts
            ("failed", "gpu_unavailable", "failed", None),
            # A worker too small for the stage keeps its own platform verdict
            ("failed_infra", "worker_capacity", "failed_infra", "worker_capacity"),
            ("failed", "worker_capacity", "failed", None),
        ],
    )
    def test_fallback_keeps_only_a_worker_failure_code(
        self, detailed, reported, expected_detailed, expected_code
    ):
        from utils.cache_utils import get_redis_client

        r = get_redis_client()
        if not r:
            pytest.skip("Redis unavailable")

        sub = self._create_submission("running")
        fallback = {
            "attempt_id": sub.celery_task_id,
            "worker_id": "worker-watchdog",
            "status": "failed",
            "detailed_status": detailed,
            "failure_code": reported,
            "evaluator_env_sha256": "a" * 64,
        }
        r.set(f"worker:attempt:{sub.celery_task_id}", "worker-watchdog", ex=3600)
        r.set(f"submission:{sub.id}:fallback", json.dumps(fallback))

        with patch("utils.cache_utils.invalidate_leaderboard_cache"):
            assert watchdog_stuck_submissions().get("recovered", 0) >= 1

        db.session.expire_all()
        updated = db.session.get(Submission, sub.id)
        assert (updated.status, updated.detailed_status, updated.failure_code) == (
            "failed",
            expected_detailed,
            expected_code,
        )
        assert updated.evaluator_env_sha256 is None

    def test_fallback_clears_redis_key(self):
        from utils.cache_utils import get_redis_client

        r = get_redis_client()
        if not r:
            pytest.skip("Redis unavailable")

        sub = self._create_submission("running")
        fallback_key = f"submission:{sub.id}:fallback"
        r.set(
            fallback_key,
            json.dumps(
                {
                    "status": "completed",
                    "attempt_id": sub.celery_task_id,
                    "worker_id": "worker-watchdog",
                }
            ),
        )
        r.set(f"worker:attempt:{sub.celery_task_id}", "worker-watchdog", ex=3600)
        watchdog_stuck_submissions()
        assert r.get(fallback_key) is None

    def test_stale_fallback_cannot_overwrite_new_attempt(self):
        from utils.cache_utils import get_redis_client

        r = get_redis_client()
        if not r:
            pytest.skip("Redis unavailable")

        sub = self._create_submission("running")
        fallback_key = f"submission:{sub.id}:fallback"
        r.set(
            fallback_key,
            json.dumps(
                {
                    "status": "completed",
                    "attempt_id": "superseded-attempt",
                    "worker_id": "old-worker",
                    "public_score": 1.0,
                }
            ),
        )
        r.set(f"worker:attempt:{sub.celery_task_id}", "new-worker", ex=3600)

        watchdog_stuck_submissions()

        db.session.expire_all()
        assert db.session.get(Submission, sub.id).status == "running"
        assert r.get(fallback_key) is None

    def _fallback(self, sub, worker_id):
        return json.dumps(
            {
                "status": "failed",
                "detailed_status": "failed",
                "failure_code": "runtime_error",
                "attempt_id": sub.celery_task_id,
                "worker_id": worker_id,
            }
        )

    def test_fallback_recovered_after_lease_expired(self):
        from utils.cache_utils import get_coordination_client

        r = get_coordination_client()
        if not r:
            pytest.skip("Redis unavailable")

        sub = self._create_submission("running")
        # The worker lost contact longer than WORKER_ATTEMPT_LEASE_TTL: no binding left
        r.delete(f"worker:attempt:{sub.celery_task_id}")
        r.set(f"submission:{sub.id}:fallback", self._fallback(sub, "worker-a"))

        result = watchdog_stuck_submissions()

        assert result["recovered"] == 1
        db.session.expire_all()
        updated = db.session.get(Submission, sub.id)
        assert (updated.status, updated.failure_code) == ("failed", "runtime_error")

    def test_fallback_rejected_while_another_worker_holds_the_lease(self):
        from utils.cache_utils import get_coordination_client

        r = get_coordination_client()
        if not r:
            pytest.skip("Redis unavailable")

        sub = self._create_submission("running")
        r.set(f"worker:attempt:{sub.celery_task_id}", "worker-b", ex=3600)
        r.set(f"submission:{sub.id}:fallback", self._fallback(sub, "worker-a"))

        result = watchdog_stuck_submissions()

        assert result["recovered"] == 0
        db.session.expire_all()
        assert db.session.get(Submission, sub.id).status == "running"
        assert r.get(f"submission:{sub.id}:fallback") is None

    def test_fallback_without_worker_id_is_rejected(self):
        from utils.cache_utils import get_coordination_client

        r = get_coordination_client()
        if not r:
            pytest.skip("Redis unavailable")

        sub = self._create_submission("running")
        r.set(f"submission:{sub.id}:fallback", self._fallback(sub, ""))

        result = watchdog_stuck_submissions()

        assert result["recovered"] == 0
        db.session.expire_all()
        assert db.session.get(Submission, sub.id).status == "running"

    @pytest.mark.parametrize("detailed", ["building_env", "running_inference", "evaluating"])
    def test_times_out_a_running_run_in_any_phase(self, detailed):
        sub = self._create_submission("running", executed_at=utcnow() - timedelta(seconds=1000))
        sub.detailed_status = detailed
        db.session.commit()
        result = watchdog_stuck_submissions()
        assert result.get("timed_out", 0) >= 1

    def test_multiple_stuck_submissions(self):
        self._create_submission(
            "queued",
            created_at=utcnow() - timedelta(seconds=LOST_MESSAGE_CHECK_SECONDS + 60),
        )
        self._create_submission("running", executed_at=utcnow() - timedelta(seconds=600))
        result = watchdog_stuck_submissions()
        assert result.get("timed_out", 0) >= 2

    def test_revokes_celery_task_for_timed_out_submission(self, mocker):
        import tasks

        sub = self._create_submission("running", executed_at=utcnow() - timedelta(seconds=1000))
        sub.celery_task_id = "celery-task-abc"
        db.session.commit()
        mock_revoke = mocker.patch.object(tasks.celery.control, "revoke")
        result = watchdog_stuck_submissions()
        assert result.get("timed_out", 0) >= 1
        mock_revoke.assert_called_once_with("celery-task-abc", terminate=True)

    def test_revoke_failure_is_swallowed(self, mocker):
        import tasks

        sub = self._create_submission("running", executed_at=utcnow() - timedelta(seconds=1000))
        sub.celery_task_id = "celery-task-def"
        db.session.commit()
        mocker.patch.object(tasks.celery.control, "revoke", side_effect=Exception("broker down"))
        result = watchdog_stuck_submissions()
        assert result.get("timed_out", 0) >= 1

    # ── Runs in their score job ──

    def _score_row(self, status="running", sent_ago=LOST_MESSAGE_CHECK_SECONDS + 60, **fields):
        sub = self._create_submission(status, **fields)
        sub.queue_name = "score"
        sub.detailed_status = "evaluating" if status == "running" else status
        sent = (utcnow() - timedelta(seconds=sent_ago)).timestamp()
        sub.celery_task_id = f"score_{int(sent * 1000):016d}_{sub.id}"
        db.session.commit()
        return sub

    def _claim(self, sub, seconds_ago):
        get_coordination_client().set(
            attempt_claimed_key(sub.celery_task_id), str(time.time() - seconds_ago)
        )

    def _reload(self, sub):
        db.session.expire_all()
        return db.session.get(Submission, sub.id)

    @pytest.mark.parametrize("status", ["queued", "running"])
    def test_an_unclaimed_score_job_whose_message_is_lost_fails_as_platform(self, status):
        sub = self._score_row(status)
        assert watchdog_stuck_submissions()["timed_out"] == 1
        ended = self._reload(sub)
        assert (ended.status, ended.detailed_status) == ("failed", "failed_infra")
        assert "scoring message was lost" in ended.logs

    def _stored(self, sub, tmp_path):
        path = tmp_path / f"{sub.id}.parquet"
        path.write_bytes(b"PAR1")
        sub.artifact_path = str(path)
        db.session.commit()

    def test_a_lost_score_job_with_its_file_is_sent_again(self, tmp_path):
        sub = self._score_row()
        self._stored(sub, tmp_path)
        old_attempt = sub.celery_task_id
        with patch("tasks.score_submission.apply_async") as scored:
            result = watchdog_stuck_submissions()
        assert (result["timed_out"], result["rescored"]) == (0, 1)
        resent = self._reload(sub)
        assert (resent.status, resent.detailed_status) == ("running", "evaluating")
        assert resent.celery_task_id != old_attempt
        assert scored.call_args.kwargs["task_id"] == resent.celery_task_id
        assert "Scoring sent again" in resent.logs
        assert score_resends(sub.id) == 1

    def test_a_score_job_past_its_hard_limit_ends_instead_of_running_again(self, tmp_path):
        sub = self._score_row()
        self._stored(sub, tmp_path)
        _soft, hard = score_time_limits(self.task)
        self._claim(sub, hard + CLAIM_OVERRUN_SECONDS + 60)
        with patch("tasks.score_submission.apply_async") as scored:
            result = watchdog_stuck_submissions()
        assert (result["timed_out"], result["rescored"]) == (1, 0)
        scored.assert_not_called()
        ended = self._reload(sub)
        assert (ended.status, ended.detailed_status) == ("failed", "failed_infra")

    def test_a_lost_score_job_ends_when_redis_cannot_count_its_resends(self, tmp_path):
        sub = self._score_row()
        self._stored(sub, tmp_path)
        with (
            patch(
                "services.scoring.score_resends",
                side_effect=redis.exceptions.ConnectionError("down"),
            ),
            patch("tasks.score_submission.apply_async") as scored,
        ):
            assert watchdog_stuck_submissions()["timed_out"] == 1
        scored.assert_not_called()
        ended = self._reload(sub)
        assert (ended.status, ended.detailed_status) == ("failed", "failed_infra")

    def test_a_resend_that_finds_the_run_moved_on_uses_no_resend(self, tmp_path):
        sub = self._score_row()
        self._stored(sub, tmp_path)
        with patch("tasks.score_submission.apply_async") as scored:
            assert not resend_score_job(sub.id, sub.celery_task_id, "queued", "test")
        scored.assert_not_called()
        assert score_resends(sub.id) == 0

    def test_a_score_job_that_used_its_resends_fails(self, tmp_path):
        sub = self._score_row()
        self._stored(sub, tmp_path)
        get_coordination_client().set(f"score:resends:{sub.id}", MAX_SCORE_RESENDS)
        with patch("tasks.score_submission.apply_async") as scored:
            assert watchdog_stuck_submissions()["timed_out"] == 1
        scored.assert_not_called()
        ended = self._reload(sub)
        assert (ended.status, ended.detailed_status) == ("failed", "failed_infra")

    def test_a_recent_unclaimed_score_job_waits(self):
        recent = self._score_row(sent_ago=60)
        assert watchdog_stuck_submissions()["timed_out"] == 0
        assert self._reload(recent).status == "running"

    def test_a_claimed_score_job_past_its_limit_fails(self):
        sub = self._score_row()
        _soft, hard = score_time_limits(self.task)
        self._claim(sub, hard + CLAIM_OVERRUN_SECONDS + 60)
        assert watchdog_stuck_submissions()["timed_out"] == 1
        ended = self._reload(sub)
        assert (ended.status, ended.detailed_status) == ("failed", "failed_infra")
        assert "score service lost" in ended.logs

    def test_a_retried_score_job_gets_its_whole_limit_again(self):
        sub = self._score_row()
        _soft, hard = score_time_limits(self.task)
        self._claim(sub, hard + CLAIM_OVERRUN_SECONDS + 60)
        # The retry's delivery claims the same attempt again
        record_attempt_claimed(sub.celery_task_id)
        assert watchdog_stuck_submissions()["timed_out"] == 0
        assert self._reload(sub).status == "running"

    def test_a_claimed_score_job_within_its_limit_stays(self):
        # A notebook run executed long ago; its score job has its own limit
        sub = self._score_row(executed_at=utcnow() - timedelta(seconds=5000))
        self._claim(sub, 60)
        assert watchdog_stuck_submissions()["timed_out"] == 0
        assert self._reload(sub).status == "running"
