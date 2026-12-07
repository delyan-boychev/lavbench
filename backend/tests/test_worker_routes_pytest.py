"""Tests for the worker routes."""

import base64
import hashlib
import io
import json
import os
from datetime import timedelta
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from config import Config
from models import Challenge, Submission, Task, User, db
from services.submission_service import quota_counted
from services.submission_status import COMPLETED, FAILED, RUNNING, transition
from utils.auth_utils import generate_token
from utils.dates import utcnow
from utils.worker_auth import issue_worker_capability, sign_worker_token


class TestWorkerEndpoints:
    @pytest.fixture(autouse=True)
    def setup(self, client, db_session, app_ctx, redis_flush, monkeypatch):
        self.client = client
        self._monkeypatch = monkeypatch
        import tempfile

        upload_folder = tempfile.mkdtemp()
        from flask import current_app

        current_app.config["UPLOAD_FOLDER"] = upload_folder
        self.upload_folder = upload_folder
        self.seed_basic_data()
        yield
        import shutil

        shutil.rmtree(upload_folder, ignore_errors=True)

    def seed_basic_data(self):
        self.challenge = Challenge(
            title="Test Challenge",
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

        self.submission = Submission(
            challenge_id=self.challenge.id,
            task_id=self.task.id,
            user_id=self.competitor.id,
            status="running",
            celery_task_id="attempt-test-worker-routes",
            code_cells="[]",
        )
        db.session.add(self.submission)
        db.session.commit()

        # Generate test Ed25519 keypair and sign a nonce for worker auth
        self._worker_key = Ed25519PrivateKey.generate()
        self.worker_id = "test-worker"
        private_key = base64.urlsafe_b64encode(self._worker_key.private_bytes_raw()).decode()
        public_key = base64.urlsafe_b64encode(
            self._worker_key.public_key().public_bytes_raw()
        ).decode()
        self._monkeypatch.setenv("WORKER_ID", self.worker_id)
        self._monkeypatch.setenv("WORKER_PRIVATE_KEY", private_key)
        self._monkeypatch.setenv(
            "WORKER_PUBLIC_KEYS_JSON", json.dumps({self.worker_id: public_key})
        )
        self._monkeypatch.setenv("WORKER_CAPABILITY_SECRET", "test-worker-capability-secret")

        self.admin = User(
            username="test_admin",
            password_hash="pbkdf2:sha256:...",
            role="admin",
            alias_id="Admin-001",
        )
        db.session.add(self.admin)
        db.session.commit()
        self.admin_token = generate_token(self.admin.id, role="admin")

    def _worker_headers(
        self,
        operation="report_submission",
        resource_type="submission",
        resource_id=None,
        attempt_id=None,
        method=None,
    ):
        resource_id = resource_id or self.submission.id
        attempt_id = attempt_id or self.submission.celery_task_id
        method = method or ("POST" if operation.startswith("report") else "GET")
        capability = issue_worker_capability(
            worker_id=self.worker_id,
            method=method,
            operation=operation,
            resource_type=resource_type,
            resource_id=resource_id,
            attempt_id=attempt_id,
        )
        from utils.cache_utils import get_coordination_client

        coordination = get_coordination_client()
        assert coordination is not None
        coordination.set(f"worker:attempt:{attempt_id}", self.worker_id, ex=3600)
        return {
            "X-Worker-Token": sign_worker_token(),
            "X-Worker-Capability": capability,
            "Content-Type": "application/json",
        }

    def _auth_headers(self, token=None):
        t = token or self.admin_token
        return {"Authorization": f"Bearer {t}"}

    def test_report_progress_success(self):
        resp = self.client.post(
            f"/api/worker/report/{self.submission.id}",
            json={"status": "running", "detailed_status": "running_inference"},
            headers=self._worker_headers(),
        )
        assert resp.status_code == 200

    def test_report_progress_updates_submission(self):
        resp = self.client.post(
            f"/api/worker/report/{self.submission.id}",
            json={
                "status": "failed",
                "detailed_status": "failed",
                "failure_code": "runtime_error",
                "execution_time_ms": 1234,
                "logs": "run failed",
            },
            headers=self._worker_headers(),
        )
        assert resp.status_code == 200
        db.session.expire_all()
        sub = db.session.get(Submission, self.submission.id)
        assert (sub.status, sub.failure_code) == ("failed", "runtime_error")
        assert sub.execution_time_ms == 1234
        assert sub.logs == "run failed"

    def test_report_progress_invalid_token(self):
        resp = self.client.post(
            f"/api/worker/report/{self.submission.id}",
            json={"status": "completed", "detailed_status": "done"},
            headers={"X-Worker-Token": "invalid-token"},
        )
        assert resp.status_code == 401

    def test_report_progress_wrong_submission_id(self):
        resp = self.client.post(
            "/api/worker/report/99999",
            json={"status": "completed", "detailed_status": "done"},
            headers=self._worker_headers(),
        )
        assert resp.status_code == 404

    def test_report_progress_missing_token(self):
        resp = self.client.post(
            f"/api/worker/report/{self.submission.id}",
            json={"status": "completed", "detailed_status": "done"},
        )
        assert resp.status_code == 401

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("public_score", 0.9),
            ("private_score", 0.8),
            ("final_weighted_score_public", 0.9),
            ("final_weighted_score_private", 0.8),
            ("metrics_payload_public", {"accuracy": 0.9}),
            ("metrics_payload_private", {"accuracy": 0.8}),
            ("metrics_payload_pub", {"accuracy": 0.9}),
            ("metrics_payload_priv", {"accuracy": 0.8}),
            ("evaluation_time_ms", 1500),
            ("evaluator_env_sha256", "c" * 64),
        ],
    )
    def test_a_report_with_a_score_field_is_refused(self, field, value):
        # Only the server's score step scores a run
        resp = self.client.post(
            f"/api/worker/report/{self.submission.id}",
            json={"status": "running", "detailed_status": "evaluating", field: value},
            headers=self._worker_headers(),
        )
        assert resp.status_code == 400
        assert resp.get_json()["code"] == "ERR_INVALID_REQUEST_BODY"
        db.session.expire_all()
        sub = db.session.get(Submission, self.submission.id)
        assert (sub.status, sub.detailed_status) == (RUNNING, "queued")
        assert sub.public_score is None and sub.evaluation_time_ms is None

    def test_a_completed_report_is_refused(self):
        resp = self.client.post(
            f"/api/worker/report/{self.submission.id}",
            json={"status": "completed", "detailed_status": "completed"},
            headers=self._worker_headers(),
        )
        assert resp.status_code == 400
        assert resp.get_json()["code"] == "ERR_INVALID_STATUS"
        db.session.expire_all()
        sub = db.session.get(Submission, self.submission.id)
        assert (sub.status, sub.finished_at) == (RUNNING, None)

    def test_a_report_on_a_run_in_its_score_job_is_stale(self):
        self.submission.queue_name = "score"
        db.session.commit()
        resp = self.client.post(
            f"/api/worker/report/{self.submission.id}",
            json={"status": "failed", "detailed_status": "failed", "failure_code": "timeout"},
            headers=self._worker_headers(),
        )
        assert resp.status_code == 409
        assert resp.get_json()["code"] == "ERR_STALE_WORKER_ATTEMPT"
        db.session.expire_all()
        assert db.session.get(Submission, self.submission.id).status == RUNNING

    def test_report_stores_a_known_failure_code_on_a_failed_run_only(self):
        for body in (
            {"status": "failed", "failure_code": "made_up"},
            # Scoring verdicts come only from the server
            {"status": "failed", "failure_code": "invalid_output"},
            {"status": "failed", "failure_code": "evaluator_error"},
            {"status": "running", "failure_code": "timeout"},
            # A platform code goes only with failed_infra, a verdict of the code never
            {"status": "failed", "detailed_status": "failed", "failure_code": "gpu_unavailable"},
            {"status": "failed", "detailed_status": "failed_infra", "failure_code": "timeout"},
        ):
            bad = self.client.post(
                f"/api/worker/report/{self.submission.id}",
                json=body,
                headers=self._worker_headers(),
            )
            assert bad.status_code == 400
        resp = self.client.post(
            f"/api/worker/report/{self.submission.id}",
            json={"status": "failed", "detailed_status": "failed", "failure_code": "timeout"},
            headers=self._worker_headers(),
        )
        assert resp.status_code == 200
        db.session.refresh(self.submission)
        assert self.submission.failure_code == "timeout"
        assert self.submission.to_dict()["failure_code"] == "timeout"

    def test_a_gpu_no_worker_could_allocate_is_a_platform_failure(self):
        resp = self.client.post(
            f"/api/worker/report/{self.submission.id}",
            json={
                "status": "failed",
                "detailed_status": "failed_infra",
                "failure_code": "gpu_unavailable",
            },
            headers=self._worker_headers(),
        )
        assert resp.status_code == 200
        db.session.refresh(self.submission)
        assert (self.submission.detailed_status, self.submission.failure_code) == (
            "failed_infra",
            "gpu_unavailable",
        )
        assert self.submission.to_dict()["failure_code"] == "gpu_unavailable"

    def test_a_capacity_refusal_is_a_platform_failure_with_its_own_verdict(self):
        bad = self.client.post(
            f"/api/worker/report/{self.submission.id}",
            json={
                "status": "failed",
                "detailed_status": "failed",
                "failure_code": "worker_capacity",
            },
            headers=self._worker_headers(),
        )
        assert bad.status_code == 400
        resp = self.client.post(
            f"/api/worker/report/{self.submission.id}",
            json={
                "status": "failed",
                "detailed_status": "failed_infra",
                "failure_code": "worker_capacity",
            },
            headers=self._worker_headers(),
        )
        assert resp.status_code == 200
        db.session.refresh(self.submission)
        assert self.submission.detailed_status == "failed_infra"
        assert self.submission.to_dict()["failure_code"] == "worker_capacity"
        # A platform failure never uses the student's quota
        counted = quota_counted(Submission.query.filter_by(id=self.submission.id)).count()
        assert counted == 0

    def test_report_progress_rejects_non_numeric_execution_time(self):
        resp = self.client.post(
            f"/api/worker/report/{self.submission.id}",
            json={"status": "running", "execution_time_ms": "not-a-number"},
            headers=self._worker_headers(),
        )
        assert resp.status_code == 400
        assert resp.get_json()["code"] == "ERR_INVALID_EXECUTION_TIME"

    def test_report_progress_rejects_negative_execution_time(self):
        resp = self.client.post(
            f"/api/worker/report/{self.submission.id}",
            json={"status": "running", "execution_time_ms": -5},
            headers=self._worker_headers(),
        )
        assert resp.status_code == 400
        assert resp.get_json()["code"] == "ERR_INVALID_EXECUTION_TIME"

    def test_report_progress_rejected_for_killed_submission(self):
        killed = Submission(
            challenge_id=self.challenge.id,
            task_id=self.task.id,
            user_id=self.competitor.id,
            status="failed",
            detailed_status="killed",
            celery_task_id="attempt-killed",
            code_cells="[]",
        )
        db.session.add(killed)
        db.session.commit()
        headers = self._worker_headers(resource_id=killed.id, attempt_id=killed.celery_task_id)
        resp = self.client.post(
            f"/api/worker/report/{killed.id}",
            json={"status": "running", "detailed_status": "running_inference"},
            headers=headers,
        )
        assert resp.status_code == 409
        assert resp.get_json()["code"] == "ERR_SUBMISSION_KILLED"
        db.session.expire_all()
        sub = db.session.get(Submission, killed.id)
        assert (sub.status, sub.detailed_status) == ("failed", "killed")

    def test_report_without_status_never_writes_onto_a_terminal_run(self):
        assert transition(
            self.submission.id,
            COMPLETED,
            from_statuses=(RUNNING,),
            fields={"public_score": 0.9},
        )
        self.submission.logs = "scored"
        db.session.commit()
        resp = self.client.post(
            f"/api/worker/report/{self.submission.id}",
            json={"detailed_status": "evaluating", "logs": "late"},
            headers=self._worker_headers(),
        )
        assert resp.status_code == 409
        assert resp.get_json()["code"] == "ERR_STALE_WORKER_ATTEMPT"
        db.session.expire_all()
        sub = db.session.get(Submission, self.submission.id)
        assert (sub.status, sub.public_score, sub.logs) == (COMPLETED, 0.9, "scored")

    def test_report_without_status_updates_an_active_run(self):
        resp = self.client.post(
            f"/api/worker/report/{self.submission.id}",
            json={"detailed_status": "evaluating", "logs": "scoring"},
            headers=self._worker_headers(),
        )
        assert resp.status_code == 200
        db.session.expire_all()
        sub = db.session.get(Submission, self.submission.id)
        assert (sub.status, sub.detailed_status, sub.logs) == (RUNNING, "evaluating", "scoring")
        assert sub.finished_at is None

    @pytest.mark.parametrize("detailed", ["failed_infra", "killed"])
    def test_a_failure_detail_is_refused_without_the_failed_status(self, detailed):
        resp = self.client.post(
            f"/api/worker/report/{self.submission.id}",
            json={"status": "running", "detailed_status": detailed},
            headers=self._worker_headers(),
        )
        assert resp.status_code == 400
        db.session.expire_all()
        assert db.session.get(Submission, self.submission.id).status == RUNNING

    def test_a_failed_report_records_when_the_run_finished(self):
        before = utcnow()
        resp = self.client.post(
            f"/api/worker/report/{self.submission.id}",
            json={"status": "failed", "detailed_status": "failed", "failure_code": "memory"},
            headers=self._worker_headers(),
        )
        assert resp.status_code == 200
        db.session.expire_all()
        sub = db.session.get(Submission, self.submission.id)
        assert sub.status == FAILED
        assert sub.finished_at is not None and sub.finished_at >= before

    def test_report_progress_building_env_does_not_stamp_executed_at(self):
        # Pre-execution phase (image pull / GPU acquisition) must not start the
        # watchdog clock
        self.client.post(
            f"/api/worker/report/{self.submission.id}",
            json={"status": "running", "detailed_status": "building_env"},
            headers=self._worker_headers(),
        )
        sub = db.session.get(Submission, self.submission.id)
        assert sub.executed_at is None

    def test_report_progress_running_inference_stamps_executed_at(self):
        self.client.post(
            f"/api/worker/report/{self.submission.id}",
            json={"status": "running", "detailed_status": "running_inference"},
            headers=self._worker_headers(),
        )
        sub = db.session.get(Submission, self.submission.id)
        assert sub.executed_at is not None

    def test_report_progress_saves_gpu_node(self):
        resp = self.client.post(
            f"/api/worker/report/{self.submission.id}",
            json={
                "status": "running",
                "detailed_status": "running_inference",
                "gpu_node": "gpu-01",
            },
            headers=self._worker_headers(),
        )
        assert resp.status_code == 200
        db.session.expire_all()
        assert db.session.get(Submission, self.submission.id).gpu_node == "gpu-01"

    def test_report_progress_with_fallback_data(self):
        from utils.cache_utils import get_redis_client

        r = get_redis_client()
        if r:
            r.delete(f"submission:{self.submission.id}:fallback")
        resp = self.client.post(
            f"/api/worker/report/{self.submission.id}",
            json={
                "status": "running",
                "detailed_status": "running_inference",
                "fallback_data": {"test": True},
            },
            headers=self._worker_headers(),
        )
        assert resp.status_code == 200

    def test_download_task_file_success(self):
        os.makedirs(os.path.join(self.upload_folder, "task_" + str(self.task.id)), exist_ok=True)
        task_dir = os.path.join(self.upload_folder, "task_" + str(self.task.id))
        with open(os.path.join(task_dir, "data.csv"), "w") as f:
            f.write("col1,col2\n1,2")
        self.task.files = json.dumps([{"filename": "data.csv", "saved_name": "data.csv"}])
        db.session.commit()

        resp = self.client.get(
            f"/api/worker/tasks/{self.task.id}/files/data.csv",
            headers=self._worker_headers("task_file", "task", self.task.id),
        )
        assert resp.status_code == 200
        assert b"col1,col2" in resp.data

    def _write_task_file(self, body: bytes, **extra):
        task_dir = os.path.join(self.upload_folder, "task_" + str(self.task.id))
        os.makedirs(task_dir, exist_ok=True)
        with open(os.path.join(task_dir, "data.csv"), "wb") as f:
            f.write(body)
        entry = {"filename": "data.csv", "saved_name": "data.csv", **extra}
        self.task.files = json.dumps([entry])
        db.session.commit()

    def test_download_task_file_sends_length_and_sha256_etag(self):
        import hashlib

        body = b"col1,col2\n1,2"
        digest = hashlib.sha256(body).hexdigest()
        self._write_task_file(body, size_bytes=len(body), sha256=digest)
        resp = self.client.get(
            f"/api/worker/tasks/{self.task.id}/files/data.csv",
            headers=self._worker_headers("task_file", "task", self.task.id),
        )
        assert resp.status_code == 200
        assert resp.headers["Content-Length"] == str(len(body))
        assert resp.headers["ETag"] == f'"{digest}"'
        assert resp.data == body

    def test_download_task_file_without_sha256_has_no_etag(self):
        self._write_task_file(b"legacy")
        resp = self.client.get(
            f"/api/worker/tasks/{self.task.id}/files/data.csv",
            headers=self._worker_headers("task_file", "task", self.task.id),
        )
        assert resp.status_code == 200
        assert resp.headers["Content-Length"] == "6"
        assert "ETag" not in resp.headers

    def test_download_task_file_missing_on_disk_is_404(self):
        self.task.files = json.dumps([{"filename": "data.csv", "saved_name": "gone.csv"}])
        db.session.commit()
        resp = self.client.get(
            f"/api/worker/tasks/{self.task.id}/files/data.csv",
            headers=self._worker_headers("task_file", "task", self.task.id),
        )
        assert resp.status_code == 404
        assert resp.get_json()["code"] == "ERR_FILE_NOT_FOUND"

    def test_download_rate_limit_allows_syncing_many_files(self):
        self._write_task_file(b"x")
        url = f"/api/worker/tasks/{self.task.id}/files/data.csv"
        codes = [
            self.client.get(
                url, headers=self._worker_headers("task_file", "task", self.task.id)
            ).status_code
            for _ in range(30)
        ]
        assert codes == [200] * 30

    def test_download_task_file_wrong_task(self):
        resp = self.client.get(
            "/api/worker/tasks/99999/files/data.csv",
            headers=self._worker_headers("task_file", "task", self.task.id),
        )
        assert resp.status_code == 404

    def test_retired_hf_routes_are_gone(self):
        headers = self._worker_headers()
        assert self.client.get("/api/worker/active-datasets", headers=headers).status_code == 404
        hf_key = self.client.get(f"/api/worker/tasks/{self.task.id}/hf-key", headers=headers)
        assert hf_key.status_code == 404

    def test_hidden_task_files_are_not_found_for_workers(self):
        task_dir = os.path.join(self.upload_folder, "task_" + str(self.task.id))
        os.makedirs(task_dir, exist_ok=True)
        entries = []
        for name, visibility in (
            ("data.csv", "public"),
            ("labels.parquet", None),
            ("baseline_submission.parquet", None),
            ("answers.csv", "hidden"),
        ):
            with open(os.path.join(task_dir, name), "wb") as handle:
                handle.write(b"secret" if visibility != "public" else b"col1\n1")
            entries.append({"filename": name, "saved_name": name, "visibility": visibility})
        self.task.files = json.dumps(entries)
        db.session.commit()
        url = f"/api/worker/tasks/{self.task.id}/files"

        def get(name):
            headers = self._worker_headers("task_file", "task", self.task.id)
            return self.client.get(f"{url}/{name}", headers=headers)

        assert get("data.csv").status_code == 200
        for name in ("labels.parquet", "baseline_submission.parquet", "answers.csv"):
            resp = get(name)
            assert resp.status_code == 404, name
            assert resp.get_json()["code"] == "ERR_FILE_NOT_FOUND"

    # ── A notebook run hands its Parquet to the server, which scores it ──

    OUTPUT = b"PAR1 produced output PAR1"

    def _post_output(self, body=OUTPUT, sha256=None, attempt_id=None, **headers):
        sent = self._worker_headers(
            operation="submission_output", method="POST", attempt_id=attempt_id
        )
        sent["Content-Type"] = "application/octet-stream"
        sent["X-Content-SHA256"] = sha256 or hashlib.sha256(body).hexdigest()
        sent.update(headers)
        return self.client.post(
            f"/api/worker/submission-output/{self.submission.id}", data=body, headers=sent
        )

    def _incoming_files(self):
        root = os.path.join(self.upload_folder, "submission_files", ".incoming")
        return [name for _dirs, _sub, names in os.walk(root) for name in names]

    def test_accepted_output_starts_the_score_job(self):
        from utils.cache_utils import attempt_ended_key, get_coordination_client

        with patch("tasks.score_submission.apply_async") as scored:
            resp = self._post_output()
        assert resp.status_code == 200, resp.get_json()
        assert resp.get_json() == {"message": "accepted"}
        db.session.expire_all()
        sub = db.session.get(Submission, self.submission.id)
        assert (sub.status, sub.detailed_status, sub.queue_name) == (RUNNING, "evaluating", "score")
        assert sub.celery_task_id.startswith("score_")
        assert sub.celery_task_id.endswith(str(sub.id))
        assert sub.artifact_sha256 == hashlib.sha256(self.OUTPUT).hexdigest()
        assert sub.artifact_size == len(self.OUTPUT)
        with open(sub.artifact_path, "rb") as handle:
            assert handle.read() == self.OUTPUT
        kwargs = scored.call_args.kwargs
        assert (kwargs["args"], kwargs["queue"]) == ([str(sub.id)], "score")
        assert kwargs["task_id"] == sub.celery_task_id
        # The execute attempt is over for its worker
        assert get_coordination_client().exists(attempt_ended_key("attempt-test-worker-routes"))
        assert self._incoming_files() == []

    def test_output_of_a_stale_attempt_is_refused(self):
        with patch("tasks.score_submission.apply_async") as scored:
            resp = self._post_output(attempt_id="attempt-older")
            assert resp.status_code == 409
            assert resp.get_json()["code"] == "ERR_STALE_WORKER_ATTEMPT"
            # A run already handed over, or no longer running, takes no second file
            self.submission.queue_name = "score"
            db.session.commit()
            assert self._post_output().status_code == 409
            self.submission.queue_name = None
            self.submission.status = "queued"
            db.session.commit()
            assert self._post_output().status_code == 409
        scored.assert_not_called()

    def test_output_that_does_not_match_its_hash_is_refused(self):
        with patch("tasks.score_submission.apply_async") as scored:
            mismatch = self._post_output(sha256=hashlib.sha256(b"other").hexdigest())
            malformed = self._post_output(sha256="not-a-hash")
        assert mismatch.status_code == 400
        assert mismatch.get_json()["code"] == "ERR_UPLOAD_INTERRUPTED"
        assert malformed.status_code == 400
        assert malformed.get_json()["code"] == "ERR_INVALID_REQUEST_BODY"
        scored.assert_not_called()
        db.session.expire_all()
        sub = db.session.get(Submission, self.submission.id)
        assert (sub.status, sub.queue_name, sub.artifact_path) == (RUNNING, None, None)
        assert self._incoming_files() == []

    def test_output_the_server_cannot_store_is_retried_not_final(self):
        import errno

        full = OSError(errno.ENOSPC, "No space left on device")
        with (
            patch("services.scoring.copy_with_digest", side_effect=full),
            patch("tasks.score_submission.apply_async") as scored,
        ):
            resp = self._post_output()
        # 507 is not among the answers a worker treats as final, so it sends the file again
        assert resp.status_code == 507
        assert (resp.get_json()["code"], resp.get_json()["limit"]) == (
            "ERR_UPLOAD_NO_SPACE",
            "0 MB",
        )
        scored.assert_not_called()
        db.session.expire_all()
        sub = db.session.get(Submission, self.submission.id)
        assert (sub.status, sub.queue_name, sub.artifact_path) == (RUNNING, None, None)
        assert self._incoming_files() == []

    def test_output_cut_off_by_the_connection_is_answered_as_interrupted(self):
        reset = ConnectionResetError(104, "Connection reset by peer")
        with (
            patch("services.scoring.copy_with_digest", side_effect=reset),
            patch("tasks.score_submission.apply_async") as scored,
        ):
            resp = self._post_output()
        assert resp.status_code == 400
        assert resp.get_json()["code"] == "ERR_UPLOAD_INTERRUPTED"
        scored.assert_not_called()
        assert self._incoming_files() == []

    def test_output_write_error_is_not_reported_as_a_full_disk(self):
        import errno

        broken = OSError(errno.EIO, "Input/output error")
        with (
            patch("services.scoring.copy_with_digest", side_effect=broken),
            patch("tasks.score_submission.apply_async"),
            pytest.raises(OSError),
        ):
            self._post_output()
        # Flask answers it as a 500, which the worker retries
        assert self._incoming_files() == []

    def test_output_above_the_parquet_limit_ends_the_run(self):
        self._monkeypatch.setattr(Config, "MAX_PARQUET_FILE_BYTES", 8)
        with patch("tasks.score_submission.apply_async") as scored:
            resp = self._post_output()
        assert resp.status_code == 413
        body = resp.get_json()
        assert body["code"] == "ERR_FILE_TOO_LARGE"
        assert body["limit"]
        scored.assert_not_called()
        db.session.expire_all()
        sub = db.session.get(Submission, self.submission.id)
        # Too large to score is the student's output, so the run counts
        assert (sub.status, sub.detailed_status, sub.failure_code) == (
            FAILED,
            "failed",
            "invalid_output",
        )
        assert "larger than" in sub.logs

    def test_output_without_its_length_is_refused(self):
        sent = self._worker_headers(operation="submission_output", method="POST")
        sent["Content-Type"] = "application/octet-stream"
        sent["X-Content-SHA256"] = hashlib.sha256(self.OUTPUT).hexdigest()
        sent["Transfer-Encoding"] = "chunked"
        with patch("tasks.score_submission.apply_async") as scored:
            resp = self.client.post(
                f"/api/worker/submission-output/{self.submission.id}",
                input_stream=io.BytesIO(self.OUTPUT),
                headers=sent,
            )
        assert resp.status_code == 411
        assert resp.get_json()["code"] == "ERR_UPLOAD_LENGTH_REQUIRED"
        scored.assert_not_called()

    # ── A notebook run keeps its executed notebook for staff ──

    EXECUTED = json.dumps({"cells": [], "metadata": {}, "nbformat": 4}).encode()

    def _post_executed(self, body=EXECUTED, attempt_id=None):
        sent = self._worker_headers(
            operation="executed_notebook", method="POST", attempt_id=attempt_id
        )
        sent["Content-Type"] = "application/octet-stream"
        sent["X-Content-SHA256"] = hashlib.sha256(body).hexdigest()
        return self.client.post(
            f"/api/worker/executed-notebook/{self.submission.id}", data=body, headers=sent
        )

    def test_the_executed_notebook_is_kept_while_the_run_is_live(self):
        resp = self._post_executed()
        assert resp.status_code == 200, resp.get_json()
        db.session.expire_all()
        sub = db.session.get(Submission, self.submission.id)
        assert sub.executed_notebook_path.endswith("executed.ipynb")
        with open(sub.executed_notebook_path, "rb") as handle:
            assert handle.read() == self.EXECUTED
        # Keeping it does not end or change the run
        assert (sub.status, sub.queue_name) == (RUNNING, None)
        assert self._incoming_files() == []

    def test_an_executed_notebook_is_refused_when_stale_large_or_not_a_notebook(self):
        stale = self._post_executed(attempt_id="attempt-older")
        assert (stale.status_code, stale.get_json()["code"]) == (409, "ERR_STALE_WORKER_ATTEMPT")
        invalid = self._post_executed(body=b"not json")
        assert (invalid.status_code, invalid.get_json()["code"]) == (
            400,
            "ERR_INVALID_REQUEST_BODY",
        )
        self._monkeypatch.setattr(Config, "EXECUTED_NOTEBOOK_MAX_BYTES", 8)
        large = self._post_executed()
        assert (large.status_code, large.get_json()["code"]) == (413, "ERR_FILE_TOO_LARGE")
        assert large.get_json()["limit"]
        self._monkeypatch.setattr(Config, "EXECUTED_NOTEBOOK_MAX_BYTES", 1024)
        self.submission.status = COMPLETED
        db.session.commit()
        assert self._post_executed().status_code == 409
        db.session.expire_all()
        assert db.session.get(Submission, self.submission.id).executed_notebook_path is None
        assert self._incoming_files() == []

    # ── A worker fetches a task's HF ZIP only for a live attempt of that task ──

    def _store(self, data=b"PK zip bytes"):
        import hashlib

        sha256 = hashlib.sha256(data).hexdigest()
        os.makedirs(os.path.join(self.upload_folder, "hf"), exist_ok=True)
        with open(os.path.join(self.upload_folder, "hf", f"{sha256}.zip"), "wb") as handle:
            handle.write(data)
        self.task.hf_zip_sha256 = sha256
        # Dispatch records the task's ZIP on the run
        self.submission.hf_zip_sha256 = sha256
        db.session.commit()
        return sha256

    def _claim(self):
        resp = self.client.post(
            f"/api/worker/capabilities/{self.submission.id}",
            json={"attempt_id": self.submission.celery_task_id},
            headers={"X-Worker-Token": sign_worker_token()},
        )
        assert resp.status_code == 200, resp.get_json()
        return resp.get_json()["capabilities"]

    def test_no_capability_is_issued_for_a_run_in_its_score_job(self):
        # A score job belongs to the server's score service
        self.submission.queue_name = "score"
        db.session.commit()
        resp = self.client.post(
            f"/api/worker/capabilities/{self.submission.id}",
            json={"attempt_id": self.submission.celery_task_id},
            headers={"X-Worker-Token": sign_worker_token()},
        )
        assert resp.status_code == 409
        assert resp.get_json()["code"] == "ERR_STALE_WORKER_ATTEMPT"

    def test_the_capability_is_issued_only_for_a_run_that_recorded_a_zip(self):
        assert "hf_zip" not in self._claim()
        assert "task_hf_key" not in self._claim()
        self._store()
        assert "hf_zip" in self._claim()
        self.submission.hf_zip_sha256 = None
        db.session.commit()
        assert "hf_zip" not in self._claim()

    def test_dispatch_records_the_zip_of_notebook_runs_only(self):
        from utils.metadata import build_submission_metadata

        sha256 = self._store()
        self.submission.hf_zip_sha256 = None
        metadata = build_submission_metadata(self.task, self.challenge, self.submission, [], False)
        assert self.submission.hf_zip_sha256 == sha256 == metadata["hf_zip_sha256"]
        self.task.evaluation_mode = "file"
        metadata = build_submission_metadata(self.task, self.challenge, self.submission, [], False)
        assert self.submission.hf_zip_sha256 is None
        assert metadata["hf_zip_sha256"] is None

    def test_a_run_keeps_its_recorded_zip_after_the_task_replaces_it(self):
        sha256 = self._store()
        newer = self._store(b"PK newer bytes")
        self.submission.hf_zip_sha256 = sha256
        db.session.commit()
        assert self.task.hf_zip_sha256 == newer
        headers = self._worker_headers("hf_zip", "hf_zip", sha256)
        resp = self.client.get(f"/api/worker/hf-zip/{sha256}", headers=headers)
        assert resp.status_code == 200
        assert resp.data == b"PK zip bytes"
        stale = self._worker_headers("hf_zip", "hf_zip", newer)
        assert self.client.get(f"/api/worker/hf-zip/{newer}", headers=stale).status_code == 401

    def test_the_task_zip_streams_with_its_hash(self):
        sha256 = self._store()
        headers = self._worker_headers("hf_zip", "hf_zip", sha256)
        resp = self.client.get(f"/api/worker/hf-zip/{sha256}", headers=headers)
        assert resp.status_code == 200
        assert resp.data == b"PK zip bytes"
        assert resp.headers["ETag"] == f'"{sha256}"'
        assert resp.headers["Content-Disposition"] == f'attachment; filename="{sha256}.zip"'

    def test_another_zip_or_a_finished_attempt_is_refused(self):
        sha256 = self._store()
        other = "c" * 64
        with open(os.path.join(self.upload_folder, "hf", f"{other}.zip"), "wb") as handle:
            handle.write(b"other")
        headers = self._worker_headers("hf_zip", "hf_zip", other)
        assert self.client.get(f"/api/worker/hf-zip/{other}", headers=headers).status_code == 401
        headers = self._worker_headers("task_file", "task", self.task.id)
        assert self.client.get(f"/api/worker/hf-zip/{sha256}", headers=headers).status_code == 401
        headers = self._worker_headers("hf_zip", "hf_zip", sha256)
        assert transition(self.submission.id, COMPLETED, from_statuses=(RUNNING,))
        db.session.commit()
        assert self.client.get(f"/api/worker/hf-zip/{sha256}", headers=headers).status_code == 401

    def test_a_missing_or_malformed_zip_is_not_found(self):
        sha256 = self._store()
        os.remove(os.path.join(self.upload_folder, "hf", f"{sha256}.zip"))
        headers = self._worker_headers("hf_zip", "hf_zip", sha256)
        assert self.client.get(f"/api/worker/hf-zip/{sha256}", headers=headers).status_code == 404
        assert self.client.get("/api/worker/hf-zip/not-a-hash", headers=headers).status_code == 404
