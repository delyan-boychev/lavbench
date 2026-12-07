"""Tests for routes not covered by the per-blueprint suites."""

import json
import os

import pytest

# ── Area 1: Task File Download ──
from werkzeug.security import generate_password_hash

from models import JuryChallenge, Task, User


class TestTaskFileDownload:
    """GET /api/tasks/<task_id>/download/<filename>"""

    @pytest.fixture
    def task_with_files(self, db_session, sample_challenge, client):
        task = Task(
            title="Download Test Task",
            challenge_id=sample_challenge.id,
            time_limit_sec=300,
            max_submissions_per_period=10,
            files=json.dumps(
                [
                    {"filename": "data.csv", "saved_name": "abc_data.csv"},
                    {"filename": "labels.parquet", "saved_name": "xyz_labels.parquet"},
                ]
            ),
        )
        db_session.add(task)
        db_session.flush()
        # Downloads are streamed from disk — create the real files
        upload_dir = os.path.join(client.application.config["UPLOAD_FOLDER"], f"task_{task.id}")
        os.makedirs(upload_dir, exist_ok=True)
        for saved_name in ("abc_data.csv", "xyz_labels.parquet"):
            with open(os.path.join(upload_dir, saved_name), "wb") as f:
                f.write(b"test data")
        return task

    @pytest.fixture
    def task_no_files(self, db_session, sample_challenge):
        task = Task(
            title="No Files Task",
            challenge_id=sample_challenge.id,
            time_limit_sec=300,
            max_submissions_per_period=10,
            files="[]",
        )
        db_session.add(task)
        db_session.flush()
        return task

    # ── unauthenticated ──
    def test_unauthenticated_returns_401(self, client, task_with_files):
        resp = client.get(f"/api/tasks/{task_with_files.id}/download/data.csv")
        assert resp.status_code == 401
        assert resp.get_json()["code"] == "ERR_TOKEN_INVALID"

    # ── admin downloads ──
    def test_admin_downloads_regular_file(self, client, task_with_files, tokens, auth_headers):
        resp = client.get(
            f"/api/tasks/{task_with_files.id}/download/data.csv",
            headers=auth_headers(tokens.admin),
        )
        assert resp.status_code == 200

    def test_admin_downloads_labels_parquet(self, client, task_with_files, tokens, auth_headers):
        resp = client.get(
            f"/api/tasks/{task_with_files.id}/download/labels.parquet",
            headers=auth_headers(tokens.admin),
        )
        assert resp.status_code == 200

    # ── competitor downloads ──
    def test_competitor_downloads_regular_file(self, client, task_with_files, tokens, auth_headers):
        resp = client.get(
            f"/api/tasks/{task_with_files.id}/download/data.csv",
            headers=auth_headers(tokens.competitor),
        )
        assert resp.status_code == 200

    def test_competitor_blocked_from_labels_parquet(
        self, client, task_with_files, tokens, auth_headers
    ):
        resp = client.get(
            f"/api/tasks/{task_with_files.id}/download/labels.parquet",
            headers=auth_headers(tokens.competitor),
        )
        assert resp.status_code == 403
        data = resp.get_json()
        assert data.get("code") == "ERR_ACCESS_DENIED"

    def test_jury_reads_hidden_files_before_challenge_starts(
        self,
        client,
        db_session,
        sample_future_challenge,
        create_user,
        auth_headers,
    ):
        from utils.auth_utils import generate_token

        future_task = Task(
            title="Future Labels Task",
            challenge_id=sample_future_challenge.id,
            time_limit_sec=300,
            max_submissions_per_period=10,
            files=json.dumps([{"filename": "labels.parquet", "saved_name": "lbl.parquet"}]),
        )
        db_session.add(future_task)
        db_session.flush()

        # Only an assigned jury member passes the gate before the start
        jury = create_user(
            username="future_labels_jury", role="jury", jury_challenges=[sample_future_challenge]
        )
        db_session.commit()
        jury_token = generate_token(jury.id, "jury")

        resp = client.get(
            f"/api/tasks/{future_task.id}/download/labels.parquet",
            headers=auth_headers(jury_token),
        )
        # Plan J4 a: the assigned jury passes the gate before the start; the file is not on disk
        assert resp.status_code == 404
        assert resp.get_json()["code"] == "ERR_NOT_FOUND"

    def test_jury_allowed_labels_after_challenge_starts(
        self,
        client,
        db_session,
        task_with_files,
        sample_challenge,
        create_user,
        auth_headers,
    ):
        from utils.auth_utils import generate_token

        jury = create_user(
            username="active_labels_jury", role="jury", jury_challenges=[sample_challenge]
        )
        db_session.commit()
        jury_token = generate_token(jury.id, "jury")

        resp = client.get(
            f"/api/tasks/{task_with_files.id}/download/labels.parquet",
            headers=auth_headers(jury_token),
        )
        assert resp.status_code == 200

    # ── task not started ──
    def test_competitor_blocked_when_task_not_started(
        self,
        client,
        db_session,
        sample_future_challenge,
        tokens,
        auth_headers,
        create_user,
    ):
        future_task = Task(
            title="Future Task",
            challenge_id=sample_future_challenge.id,
            time_limit_sec=300,
            max_submissions_per_period=10,
            files=json.dumps([{"filename": "data.csv", "saved_name": "abc.csv"}]),
        )
        db_session.add(future_task)
        db_session.flush()

        comp = create_user(
            username="future_comp",
            role="competitor",
            alias_id="FutureComp",
            challenge_id=sample_future_challenge.id,
        )
        from utils.auth_utils import generate_token

        comp_token = generate_token(comp.id, "competitor")

        resp = client.get(
            f"/api/tasks/{future_task.id}/download/data.csv",
            headers=auth_headers(comp_token),
        )
        assert resp.status_code == 403
        data = resp.get_json()
        assert data.get("code") == "ERR_NOT_AVAILABLE"

    def test_missing_baseline_notebook_is_404(
        self, client, task_no_files, db_session, tokens, auth_headers
    ):
        task_no_files.baseline_notebook_path = "/nonexistent/baseline-x/baseline.ipynb"
        db_session.flush()
        resp = client.get(
            f"/api/tasks/{task_no_files.id}/download/baseline.ipynb",
            headers=auth_headers(tokens.admin),
        )
        assert resp.status_code == 404
        assert resp.get_json()["code"] == "ERR_NOT_FOUND"

    # ── file not found in metadata ──
    def test_file_not_found_in_metadata(self, client, task_with_files, tokens, auth_headers):
        resp = client.get(
            f"/api/tasks/{task_with_files.id}/download/nonexistent.ipynb",
            headers=auth_headers(tokens.competitor),
        )
        assert resp.status_code == 404
        data = resp.get_json()
        assert data.get("code") == "ERR_FILE_NOT_FOUND"

    # ── non-existent task ──
    def test_non_existent_task(self, client, tokens, auth_headers):
        resp = client.get(
            "/api/tasks/999999/download/data.csv",
            headers=auth_headers(tokens.admin),
        )
        assert resp.status_code == 404


# ── Area 3: Login Rate Limiting ──


@pytest.mark.xdist_group(name="rate_limiting")
class TestLoginRateLimiting:
    """Rate-limiting helpers in routes/auth.py + login endpoint 429."""

    @pytest.fixture(autouse=True)
    def clear_login_failures(self):
        """Flush login_failure keys between tests (safe under xdist_group)."""
        try:
            from utils.cache_utils import get_coordination_client

            r = get_coordination_client()
            if r:
                for key in r.scan_iter("login_*"):
                    r.delete(key)
        except Exception:  # noqa: S110
            pass

    def test_no_failures_not_locked(self, redis_flush):
        from routes.auth import _login_locked_for

        assert _login_locked_for("nonexistent_user", "1.2.3.4") is None

    def test_failures_from_any_address_lock_the_username_for_five_minutes(self, redis_flush):
        from routes.auth import (
            LOGIN_USER_LOCK_SECONDS,
            LOGIN_USER_MAX_FAILURES,
            _login_locked_for,
            _record_login_failure,
        )

        assert (LOGIN_USER_MAX_FAILURES, LOGIN_USER_LOCK_SECONDS) == (10, 300)
        for i in range(LOGIN_USER_MAX_FAILURES - 1):
            _record_login_failure("rate_test_user", f"10.0.0.{i}")
        assert _login_locked_for("rate_test_user", "10.0.0.50") is None
        _record_login_failure("rate_test_user", "10.0.0.99")
        assert _login_locked_for("rate_test_user", "10.0.0.50") == LOGIN_USER_LOCK_SECONDS
        assert _login_locked_for("another_user", "10.0.0.1") is None

    def test_a_success_clears_the_username_but_not_the_address(self, redis_flush):
        from routes.auth import (
            LOGIN_USER_MAX_FAILURES,
            _clear_user_failures,
            _ip_key,
            _login_locked_for,
            _record_login_failure,
        )
        from utils.cache_utils import get_coordination_client

        for _ in range(LOGIN_USER_MAX_FAILURES - 1):
            _record_login_failure("clear_test_user", "10.0.0.2")
        _clear_user_failures("clear_test_user")
        _record_login_failure("clear_test_user", "10.0.0.2")
        assert _login_locked_for("clear_test_user", "10.0.0.2") is None
        assert get_coordination_client().zcard(_ip_key("10.0.0.2")) == LOGIN_USER_MAX_FAILURES

    def test_an_address_is_locked_after_500_failures_in_10_minutes(self, redis_flush):
        from routes.auth import (
            LOGIN_IP_FAILURE_WINDOW_SECONDS,
            LOGIN_IP_MAX_FAILURES,
            _login_locked_for,
            _record_login_failure,
        )

        assert (LOGIN_IP_MAX_FAILURES, LOGIN_IP_FAILURE_WINDOW_SECONDS) == (500, 600)
        ip = "10.0.0.100"
        for i in range(LOGIN_IP_MAX_FAILURES - 1):
            _record_login_failure(f"user_{i}", ip)
        assert _login_locked_for("some_other_user", ip) is None
        _record_login_failure("one_more_user", ip)
        assert _login_locked_for("some_other_user", ip) == LOGIN_IP_FAILURE_WINDOW_SECONDS

    def test_failures_are_tracked_on_the_broker_redis(self, monkeypatch):
        from unittest.mock import MagicMock

        from routes.auth import _login_locked_for, _record_login_failure

        broker = MagicMock()
        broker.pipeline.return_value.execute.side_effect = [[1, 0, 1, 1, 1, 1], [-2, 0, 0]]
        cache = MagicMock()
        monkeypatch.setattr("utils.cache_utils.get_coordination_client", lambda: broker)
        monkeypatch.setattr("utils.cache_utils.get_redis_client", lambda: cache)
        _record_login_failure("broker_user", "10.0.0.7")
        assert _login_locked_for("broker_user", "10.0.0.7") is None
        assert broker.pipeline.return_value.zadd.called
        assert broker.pipeline.return_value.zcard.called
        cache.zadd.assert_not_called()

    def test_no_redis_refuses_the_login_instead_of_skipping_the_limit(
        self, client, db_session, monkeypatch
    ):
        monkeypatch.setattr("utils.cache_utils.get_coordination_client", lambda: None)
        res = client.post("/api/auth/login", json={"username": "x", "password": "y"})
        assert res.status_code == 503
        assert res.get_json()["code"] == "ERR_SERVICE_BUSY"

    def test_login_endpoint_returns_429(self, client, db_session, app_ctx, redis_flush):
        from routes.auth import LOGIN_USER_LOCK_SECONDS, LOGIN_USER_MAX_FAILURES
        from utils.cache_utils import get_coordination_client

        target_ip = "198.51.100.99"
        target_user = "ratelimitme"

        r = get_coordination_client()
        if r:
            r.delete(f"login_failures:user:{target_user}", f"login_failures:ip:{target_ip}")

        user = User(
            username=target_user,
            password_hash=generate_password_hash("correctpass", method="pbkdf2:sha256"),
            role="competitor",
        )
        db_session.add(user)
        db_session.commit()

        headers = {"X-Forwarded-For": target_ip}

        for _ in range(LOGIN_USER_MAX_FAILURES):
            client.post(
                "/api/auth/login",
                json={"username": target_user, "password": "wrongpass"},
                headers=headers,
            )

        resp = client.post(
            "/api/auth/login",
            json={"username": target_user, "password": "wrongpass"},
            headers=headers,
        )
        assert resp.status_code == 429
        # What is left of the lock, also sent in the body
        assert 0 < int(resp.headers["Retry-After"]) <= LOGIN_USER_LOCK_SECONDS
        data = resp.get_json()
        assert data.get("code") == "ERR_RATE_LIMIT_EXCEEDED"
        assert data["retry_after"] == int(resp.headers["Retry-After"])


# ── Area 4: Register Competitor ──


class TestRegisterCompetitor:
    """POST /api/admin/register-competitor"""

    COMP_PAYLOAD = {  # noqa: RUF012
        "name": "Ivan",
        "middle_name": "Georgiev",
        "surname": "Petrov",
        "birth_date": "2008-05-14",
        "grade": "10",
        "school": "Sofia High",
        "city": "Sofia",
    }

    def test_admin_registers_competitor_success(
        self, client, sample_challenge, tokens, auth_headers
    ):
        payload = {**self.COMP_PAYLOAD, "challenge_id": sample_challenge.id}
        resp = client.post(
            "/api/admin/register-competitor",
            headers=auth_headers(tokens.admin),
            json=payload,
        )
        assert resp.status_code == 201
        data = resp.get_json()
        assert data["message"] == "Competitor registered successfully."
        assert "generated_username" in data
        assert "generated_password" in data
        assert "user" in data

    def test_a_taken_generated_username_gets_a_new_suffix(
        self, client, db_session, sample_challenge, tokens, auth_headers, create_user, monkeypatch
    ):
        create_user(username="comp_iva_pet_aaaa")
        db_session.commit()
        suffixes = iter(["aaaa", "bbbb"])
        monkeypatch.setattr("routes.admin.random_suffix", lambda: next(suffixes))
        resp = client.post(
            "/api/admin/register-competitor",
            headers=auth_headers(tokens.admin),
            json={**self.COMP_PAYLOAD, "challenge_id": sample_challenge.id},
        )
        assert resp.status_code == 201
        assert resp.get_json()["generated_username"] == "comp_iva_pet_bbbb"

    def test_missing_challenge_id_returns_400(self, client, tokens, auth_headers):
        resp = client.post(
            "/api/admin/register-competitor",
            headers=auth_headers(tokens.admin),
            json={**self.COMP_PAYLOAD},
        )
        assert resp.status_code == 422
        assert resp.get_json()["code"] == "ERR_VALIDATION"

    def test_invalid_challenge_id_returns_400(self, client, tokens, auth_headers):
        payload = {**self.COMP_PAYLOAD, "challenge_id": "99999"}
        resp = client.post(
            "/api/admin/register-competitor",
            headers=auth_headers(tokens.admin),
            json=payload,
        )
        assert resp.status_code == 400
        assert "Invalid challenge_id" in resp.get_json()["error"]

    def test_missing_name_and_surname_returns_400(
        self, client, sample_challenge, tokens, auth_headers
    ):
        payload = {"challenge_id": sample_challenge.id}
        resp = client.post(
            "/api/admin/register-competitor",
            headers=auth_headers(tokens.admin),
            json=payload,
        )
        assert resp.status_code == 422
        assert resp.get_json()["code"] == "ERR_VALIDATION"

    def test_jury_registers_competitor_before_start(
        self, client, db_session, sample_future_challenge, auth_headers
    ):
        from utils.auth_utils import generate_token

        jury = User(
            username="jury_before",
            password_hash="x",
            role="jury",
            alias_id="JuryBefore",
        )
        db_session.add(jury)
        db_session.flush()
        db_session.add(JuryChallenge(jury_id=jury.id, challenge_id=sample_future_challenge.id))
        db_session.flush()
        jury_token = generate_token(jury.id, "jury")
        payload = {**self.COMP_PAYLOAD, "challenge_id": sample_future_challenge.id}
        resp = client.post(
            "/api/admin/register-competitor",
            headers=auth_headers(jury_token),
            json=payload,
        )
        assert resp.status_code == 201

    def test_jury_blocked_after_competition_started(
        self, client, db_session, sample_challenge, auth_headers
    ):
        from utils.auth_utils import generate_token

        jury = User(
            username="jury_after",
            password_hash="x",
            role="jury",
            alias_id="JuryAfter",
        )
        db_session.add(jury)
        db_session.flush()
        db_session.add(JuryChallenge(jury_id=jury.id, challenge_id=sample_challenge.id))
        db_session.flush()
        jury_token = generate_token(jury.id, "jury")
        payload = {**self.COMP_PAYLOAD, "challenge_id": sample_challenge.id}
        resp = client.post(
            "/api/admin/register-competitor",
            headers=auth_headers(jury_token),
            json=payload,
        )
        assert resp.status_code == 403
        assert "Jury members cannot register" in resp.get_json()["error"]

    def test_unauthenticated_returns_401(self, client, sample_challenge):
        payload = {**self.COMP_PAYLOAD, "challenge_id": sample_challenge.id}
        resp = client.post(
            "/api/admin/register-competitor",
            json=payload,
        )
        assert resp.status_code == 401
        assert resp.get_json()["code"] == "ERR_TOKEN_INVALID"
