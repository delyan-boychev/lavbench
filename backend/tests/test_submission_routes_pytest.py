"""Tests for the submission routes."""

import io
import json
import os
import sys
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest

from utils.dates import utcnow

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from models import Challenge, Stage, Submission, Task, User, db
from tests.helpers.task_files import LABELLED
from utils.auth_utils import generate_token


class TestSelectFinalSubmission:
    @pytest.fixture(autouse=True)
    def setup(self, db_session, client, auth_headers, csrf_headers, redis_flush):
        self.client = client
        self._auth = auth_headers
        self.csrf_headers = csrf_headers
        self.seed_basic_data()

    def seed_basic_data(self):
        self.challenge = Challenge(
            title="Final Sel Test",
            description="Test",
            max_eval_requests=5,
            start_time=utcnow() - timedelta(hours=48),
            end_time=utcnow() + timedelta(hours=48),
            is_frozen=False,
            scores_finalized=False,
        )
        db.session.add(self.challenge)
        db.session.flush()

        self.task = Task(
            title="T1",
            challenge_id=self.challenge.id,
            time_limit_sec=300,
            max_submissions_per_period=10,
            metrics_config='{"accuracy": {"weight": 1.0}}',
        )
        db.session.add(self.task)

        self.admin = User(username="admin", password_hash="x", role="admin", alias_id="A1")
        db.session.add(self.admin)

        self.competitor = User(
            username="comp1",
            password_hash="x",
            role="competitor",
            alias_id="C1",
            challenge_id=self.challenge.id,
        )
        db.session.add(self.competitor)

        self.other_comp = User(
            username="comp2",
            password_hash="x",
            role="competitor",
            alias_id="C2",
            challenge_id=self.challenge.id,
        )
        db.session.add(self.other_comp)
        db.session.flush()

        self.stage = Stage(
            title="Stage 1",
            challenge_id=self.challenge.id,
            stage_number=1,
            start_time=utcnow() - timedelta(hours=24),
            end_time=utcnow() + timedelta(hours=24),
        )
        db.session.add(self.stage)
        db.session.commit()

        self.task.stage_id = self.stage.id
        db.session.commit()

        self.submission = Submission(
            user_id=self.competitor.id,
            challenge_id=self.challenge.id,
            task_id=self.task.id,
            status="completed",
            code_cells="[]",
            created_at=utcnow() - timedelta(hours=12),
            executed_at=utcnow() - timedelta(hours=11),
        )
        db.session.add(self.submission)
        db.session.commit()

        self.admin_token = generate_token(self.admin.id, role="admin")
        self.comp_token = generate_token(self.competitor.id, role="competitor")
        self.other_token = generate_token(self.other_comp.id, role="competitor")

    @pytest.mark.parametrize("role", ["admin", "jury"])
    def test_staff_never_select_a_competitors_final(self, role):
        staff = self.admin
        if role == "jury":
            staff = User(username="staff_jury", password_hash="x", role=role, alias_id=role)
            db.session.add(staff)
            db.session.commit()
        resp = self.client.post(
            f"/api/submissions/{self.submission.id}/select-final",
            headers=self._auth(generate_token(staff.id, role=role)),
        )
        assert resp.status_code == 403
        assert resp.get_json()["code"] == "ERR_ROLE_REQUIRED"
        assert db.session.get(Submission, self.submission.id).is_final_selection is False

    def test_competitor_can_select_own_submission(self):
        resp = self.client.post(
            f"/api/submissions/{self.submission.id}/select-final",
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 200

    def test_competitor_cannot_select_others_submission(self):
        resp = self.client.post(
            f"/api/submissions/{self.submission.id}/select-final",
            headers=self._auth(self.other_token),
        )
        assert resp.status_code == 404

    def test_returns_404_for_missing_submission(self):
        resp = self.client.post(
            "/api/submissions/99999/select-final", headers=self._auth(self.comp_token)
        )
        assert resp.status_code == 404

    def test_select_sets_is_final_selection_true(self):
        self.client.post(
            f"/api/submissions/{self.submission.id}/select-final",
            headers=self._auth(self.comp_token),
        )
        updated = db.session.get(Submission, self.submission.id)
        assert updated.is_final_selection

    def test_select_clears_other_final_selections(self):
        sub2 = Submission(
            user_id=self.competitor.id,
            challenge_id=self.challenge.id,
            task_id=self.task.id,
            status="completed",
            code_cells="[]",
            created_at=utcnow() - timedelta(hours=10),
            is_final_selection=True,
        )
        db.session.add(sub2)
        db.session.commit()
        self.client.post(
            f"/api/submissions/{self.submission.id}/select-final",
            headers=self._auth(self.comp_token),
        )
        updated = db.session.get(Submission, sub2.id)
        assert updated.is_final_selection is False

    def test_blocked_when_scores_finalized(self):
        self.challenge.scores_finalized = True
        db.session.commit()
        resp = self.client.post(
            f"/api/submissions/{self.submission.id}/select-final",
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 403
        data = resp.get_json()
        assert data.get("code") == "ERR_COMPETITION_FINALIZED"

    def test_blocked_when_the_stage_is_finalized(self):
        self.stage.is_finalized = True
        db.session.commit()
        resp = self.client.post(
            f"/api/submissions/{self.submission.id}/select-final",
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 400
        assert resp.get_json()["code"] == "ERR_SELECTION_WINDOW_CLOSED"
        assert db.session.get(Submission, self.submission.id).is_final_selection is False

    def test_submission_after_stage_deadline_blocked(self):
        self.submission.created_at = self.stage.end_time + timedelta(hours=1)
        db.session.commit()
        resp = self.client.post(
            f"/api/submissions/{self.submission.id}/select-final",
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 400
        data = resp.get_json()
        assert data.get("code") == "ERR_SUBMISSION_LATE"

    def test_selection_window_closed(self):
        closed_stage = Stage(
            title="Closed",
            challenge_id=self.challenge.id,
            stage_number=2,
            start_time=utcnow() - timedelta(hours=48),
            end_time=utcnow() - timedelta(hours=2),
        )
        db.session.add(closed_stage)
        db.session.commit()
        self.task.stage_id = closed_stage.id
        db.session.commit()
        late_sub = Submission(
            user_id=self.competitor.id,
            challenge_id=self.challenge.id,
            task_id=self.task.id,
            status="completed",
            code_cells="[]",
            created_at=closed_stage.end_time - timedelta(hours=1),
            executed_at=closed_stage.end_time - timedelta(minutes=30),
        )
        db.session.add(late_sub)
        db.session.commit()
        resp = self.client.post(
            f"/api/submissions/{late_sub.id}/select-final",
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 400
        data = resp.get_json()
        assert data.get("code") == "ERR_SELECTION_WINDOW_CLOSED"

    def test_selection_window_open_within_grace_period(self):
        recent_stage = Stage(
            title="Recent",
            challenge_id=self.challenge.id,
            stage_number=2,
            start_time=utcnow() - timedelta(hours=48),
            end_time=utcnow() - timedelta(minutes=2),
        )
        db.session.add(recent_stage)
        db.session.commit()
        self.task.stage_id = recent_stage.id
        self.submission.created_at = recent_stage.end_time - timedelta(hours=1)
        self.submission.executed_at = recent_stage.end_time - timedelta(minutes=30)
        db.session.commit()
        resp = self.client.post(
            f"/api/submissions/{self.submission.id}/select-final",
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 200

    def test_sliding_window_extended_by_other_submissions(self):
        slide_stage = Stage(
            title="Slide",
            challenge_id=self.challenge.id,
            stage_number=2,
            start_time=utcnow() - timedelta(hours=48),
            end_time=utcnow() - timedelta(minutes=10),
        )
        db.session.add(slide_stage)
        db.session.commit()
        self.task.stage_id = slide_stage.id
        late_exec = Submission(
            user_id=self.competitor.id,
            challenge_id=self.challenge.id,
            task_id=self.task.id,
            status="completed",
            code_cells="[]",
            created_at=slide_stage.end_time - timedelta(seconds=10),
            executed_at=slide_stage.end_time,
            finished_at=utcnow() - timedelta(seconds=60),
        )
        db.session.add(late_exec)
        self.submission.created_at = slide_stage.end_time - timedelta(hours=1)
        self.submission.executed_at = slide_stage.end_time - timedelta(minutes=30)
        db.session.commit()
        resp = self.client.post(
            f"/api/submissions/{self.submission.id}/select-final",
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 200


class TestParseNotebook:
    @pytest.fixture(autouse=True)
    def setup(self, db_session, client, auth_headers, csrf_headers, redis_flush):
        self.client = client
        self._auth = auth_headers
        self.csrf_headers = csrf_headers
        self.seed_basic_data()

    def seed_basic_data(self):
        self.challenge = Challenge(
            title="Parse Test",
            description="Test",
            max_eval_requests=5,
            start_time=utcnow() - timedelta(hours=48),
            end_time=utcnow() + timedelta(hours=48),
            is_frozen=False,
            scores_finalized=False,
            is_active=True,
        )
        db.session.add(self.challenge)
        db.session.flush()

        self.competitor = User(
            username="comp_parse",
            password_hash="x",
            role="competitor",
            alias_id="CP",
            challenge_id=self.challenge.id,
        )
        db.session.add(self.competitor)

        self.admin = User(username="admin_parse", password_hash="x", role="admin", alias_id="AP")
        db.session.add(self.admin)
        db.session.commit()

        self.comp_token = generate_token(self.competitor.id, role="competitor")
        self.admin_token = generate_token(self.admin.id, role="admin")

    def _notebook_content(self):
        return {
            "cells": [
                {"cell_type": "code", "source": ["print('hello')"]},
                {"cell_type": "markdown", "source": ["# Title"]},
            ]
        }

    def test_successful_parse(self):
        nb = self._notebook_content()
        data = {"file": (io.BytesIO(json.dumps(nb).encode()), "test.ipynb")}
        resp = self.client.post(
            f"/api/challenges/{self.challenge.id}/parse-notebook",
            data=data,
            content_type="multipart/form-data",
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert len(body["cells"]) == 2
        assert body["cells"][0]["type"] == "code"
        assert body["cells"][0]["source"] == "print('hello')"
        assert body["filename"] == "test.ipynb"

    def test_no_file_uploaded(self):
        resp = self.client.post(
            f"/api/challenges/{self.challenge.id}/parse-notebook",
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 400
        assert resp.get_json()["code"] == "ERR_NO_FILE_UPLOADED"

    def test_invalid_file_type(self):
        data = {"file": (io.BytesIO(b"content"), "test.txt")}
        resp = self.client.post(
            f"/api/challenges/{self.challenge.id}/parse-notebook",
            data=data,
            content_type="multipart/form-data",
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 400
        assert resp.get_json()["code"] == "ERR_INVALID_FILE_TYPE"

    def test_notebook_with_outputs_under_the_limit_parses(self):
        # A notebook with saved plots is far larger than its code; 6 MB used to be rejected
        image = "x" * (6 * 1024 * 1024)
        notebook = {
            "cells": [
                {
                    "cell_type": "code",
                    "source": ["print(1)"],
                    "outputs": [{"output_type": "display_data", "data": {"image/png": image}}],
                }
            ],
            "metadata": {},
            "nbformat": 4,
            "nbformat_minor": 5,
        }
        data = {"file": (io.BytesIO(json.dumps(notebook).encode()), "plots.ipynb")}
        resp = self.client.post(
            f"/api/challenges/{self.challenge.id}/parse-notebook",
            data=data,
            content_type="multipart/form-data",
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 200
        assert resp.get_json()["cells"][0]["source"] == "print(1)"

    def test_file_too_large(self):
        from config import Config

        data = {"file": (io.BytesIO(b"x" * (Config.MAX_NOTEBOOK_BYTES + 1)), "test.ipynb")}
        resp = self.client.post(
            f"/api/challenges/{self.challenge.id}/parse-notebook",
            data=data,
            content_type="multipart/form-data",
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 413
        assert resp.get_json()["code"] == "ERR_FILE_TOO_LARGE"

    def test_not_registered_competitor(self):
        other = User(
            username="other_parse",
            password_hash="x",
            role="competitor",
            alias_id="OP",
            challenge_id=999,
        )
        db.session.add(other)
        db.session.commit()
        other_token = generate_token(other.id, role="competitor")
        data = {"file": (io.BytesIO(b"{}"), "test.ipynb")}
        resp = self.client.post(
            f"/api/challenges/{self.challenge.id}/parse-notebook",
            data=data,
            content_type="multipart/form-data",
            headers=self._auth(other_token),
        )
        assert resp.status_code == 403
        assert resp.get_json()["code"] == "ERR_NOT_REGISTERED"

    def test_admin_bypasses_registration_check(self):
        data = {"file": (io.BytesIO(b"{}"), "test.ipynb")}
        resp = self.client.post(
            f"/api/challenges/{self.challenge.id}/parse-notebook",
            data=data,
            content_type="multipart/form-data",
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 200
        assert len(resp.get_json()["cells"]) == 0

    def test_invalid_notebook_json(self):
        data = {"file": (io.BytesIO(b"not json"), "test.ipynb")}
        resp = self.client.post(
            f"/api/challenges/{self.challenge.id}/parse-notebook",
            data=data,
            content_type="multipart/form-data",
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 400
        assert resp.get_json()["code"] == "ERR_PARSING_FAILED"


class TestSubmitCode:
    @pytest.fixture(autouse=True)
    def setup(self, db_session, client, auth_headers, csrf_headers, redis_flush, app):
        self.client = client
        self._auth = auth_headers
        self.csrf_headers = csrf_headers
        self.app = app
        self.seed_basic_data()

    def seed_basic_data(self):
        self.challenge = Challenge(
            title="Submit Test",
            description="Test",
            max_eval_requests=5,
            start_time=utcnow() - timedelta(hours=48),
            end_time=utcnow() + timedelta(hours=48),
            is_frozen=False,
            scores_finalized=False,
            is_active=True,
        )
        db.session.add(self.challenge)
        db.session.flush()

        self.task = Task(
            title="Submit T1",
            challenge_id=self.challenge.id,
            time_limit_sec=300,
            max_submissions_per_period=10,
            metrics_config='{"accuracy": {"weight": 1.0}}',
            files=LABELLED,
        )
        db.session.add(self.task)

        self.competitor = User(
            username="comp_submit",
            password_hash="x",
            role="competitor",
            alias_id="CS",
            challenge_id=self.challenge.id,
        )
        db.session.add(self.competitor)

        self.admin = User(username="admin_submit", password_hash="x", role="admin", alias_id="AS")
        db.session.add(self.admin)
        db.session.commit()

        self.comp_token = generate_token(self.competitor.id, role="competitor")
        self.admin_token = generate_token(self.admin.id, role="admin")

        self.valid_cells = [{"source": "print('hello')", "cell_type": "code"}]

    @patch("tasks.execute_submission.apply_async")
    def test_successful_submit(self, mock_apply):
        mock_apply.return_value = None
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={"selected_cells": self.valid_cells},
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 202
        body = resp.get_json()
        assert "submission_id" in body
        assert body["status"] == "queued"

    @patch("tasks.execute_submission.apply_async")
    def test_notebook_submit_refused_without_a_notebook_runner(self, mock_apply, monkeypatch):
        from config import Config

        monkeypatch.setattr(Config, "NOTEBOOK_RUNNER", "none")
        for token in (self.comp_token, self.admin_token):
            resp = self.client.post(
                f"/api/tasks/{self.task.id}/submit",
                json={"selected_cells": self.valid_cells},
                headers=self._auth(token),
            )
            assert resp.status_code == 409
            assert resp.get_json()["code"] == "ERR_NOTEBOOK_RUNS_UNAVAILABLE"
        # Refused before any row exists, so it costs no quota
        assert Submission.query.filter_by(task_id=self.task.id).count() == 0
        mock_apply.assert_not_called()

    @patch("utils.cache_utils.get_queue_depth", return_value=5000)
    def test_submit_rejected_at_the_safety_ceiling(self, mock_depth):
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={"selected_cells": self.valid_cells},
            headers=self._auth(self.comp_token),
        )
        # Only the broker's safety ceiling refuses, as a temporary 503
        assert resp.status_code == 503
        assert resp.get_json()["code"] == "ERR_QUEUE_FULL"
        assert resp.headers["Retry-After"] == "5"
        assert Submission.query.filter_by(task_id=self.task.id).count() == 0

    def test_not_registered_competitor(self):
        other = User(
            username="other_submit",
            password_hash="x",
            role="competitor",
            alias_id="OS",
            challenge_id=999,
        )
        db.session.add(other)
        db.session.commit()
        other_token = generate_token(other.id, role="competitor")
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={"selected_cells": self.valid_cells},
            headers=self._auth(other_token),
        )
        assert resp.status_code == 403
        assert resp.get_json()["code"] == "ERR_NOT_REGISTERED"

    def test_challenge_inactive(self):
        self.challenge.is_active = False
        db.session.commit()
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={"selected_cells": self.valid_cells},
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 400
        assert resp.get_json()["code"] == "ERR_CHALLENGE_INACTIVE"

    def test_challenge_archived(self):
        self.challenge.is_archived = True
        db.session.commit()
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={"selected_cells": self.valid_cells},
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 400
        assert resp.get_json()["code"] == "ERR_CHALLENGE_ARCHIVED"

    def test_challenge_frozen(self):
        self.challenge.is_frozen = True
        db.session.commit()
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={"selected_cells": self.valid_cells},
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 403
        assert resp.get_json()["code"] == "ERR_COMPETITION_FROZEN"

    def test_scores_finalized(self):
        self.challenge.scores_finalized = True
        db.session.commit()
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={"selected_cells": self.valid_cells},
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 403
        assert resp.get_json()["code"] == "ERR_COMPETITION_FINALIZED"

    def test_stage_not_started(self):
        stage = Stage(
            title="Future",
            challenge_id=self.challenge.id,
            stage_number=1,
            start_time=utcnow() + timedelta(hours=24),
            end_time=utcnow() + timedelta(hours=48),
        )
        db.session.add(stage)
        db.session.commit()
        self.task.stage_id = stage.id
        db.session.commit()
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={"selected_cells": self.valid_cells},
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 400
        assert resp.get_json()["code"] == "ERR_STAGE_NOT_STARTED"

    def test_stage_deadline_passed(self):
        stage = Stage(
            title="Past",
            challenge_id=self.challenge.id,
            stage_number=2,
            start_time=utcnow() - timedelta(hours=48),
            end_time=utcnow() - timedelta(hours=24),
        )
        db.session.add(stage)
        db.session.commit()
        self.task.stage_id = stage.id
        db.session.commit()
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={"selected_cells": self.valid_cells},
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 400
        assert resp.get_json()["code"] == "ERR_STAGE_DEADLINE_PASSED"

    def test_competition_not_started(self):
        self.challenge.start_time = utcnow() + timedelta(hours=24)
        db.session.commit()
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={"selected_cells": self.valid_cells},
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 400
        assert resp.get_json()["code"] == "ERR_COMPETITION_NOT_STARTED"

    def test_competition_ended(self):
        self.challenge.end_time = utcnow() - timedelta(hours=24)
        db.session.commit()
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={"selected_cells": self.valid_cells},
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 400
        assert resp.get_json()["code"] == "ERR_COMPETITION_ENDED"

    def test_missing_selected_cells(self):
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={},
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 422
        assert resp.get_json()["code"] == "ERR_VALIDATION"

    def test_unknown_task_returns_404(self):
        resp = self.client.post(
            f"/api/tasks/{uuid.uuid4()}/submit",
            json={"selected_cells": self.valid_cells},
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 404

    def test_task_from_different_challenge(self):
        other_challenge = Challenge(
            title="Other",
            description="Test",
            max_eval_requests=5,
            start_time=utcnow() - timedelta(hours=48),
            end_time=utcnow() + timedelta(hours=48),
            is_frozen=False,
            scores_finalized=False,
            is_active=True,
        )
        db.session.add(other_challenge)
        db.session.commit()
        self.task.challenge_id = other_challenge.id
        db.session.commit()
        # The competitor is registered only in the original challenge
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={"selected_cells": self.valid_cells},
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 403
        assert resp.get_json()["code"] == "ERR_NOT_REGISTERED"

    def test_ast_rule_failed(self):
        self.task.banned_imports = "os"
        db.session.commit()
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={"selected_cells": [{"source": "import os.path"}]},
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 400
        body = resp.get_json()
        assert body["code"] == "ERR_AST_RULE_FAILED"
        # The client words the refusal from the reason; detail names what broke the rule
        assert (body["reason"], body["detail"]) == ("banned_import", "os.path")
        # A rejected notebook creates no row (Q21)
        assert Submission.query.filter_by(task_id=self.task.id).count() == 0

    @patch("tasks.execute_submission.apply_async")
    def test_rule_rejection_uses_no_quota(self, mock_apply):
        self.challenge.max_eval_requests = 1
        self.task.banned_imports = "os"
        db.session.commit()
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={"selected_cells": [{"source": "import os"}]},
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 400
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={"selected_cells": self.valid_cells},
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 202

    def _past_submission(self, user, detailed_status="completed", status="completed", **kw):
        sub = Submission(
            user_id=user.id,
            challenge_id=self.challenge.id,
            task_id=self.task.id,
            status=status,
            detailed_status=detailed_status,
            code_cells="[]",
            **kw,
        )
        db.session.add(sub)
        db.session.commit()
        return sub

    @patch("tasks.execute_submission.apply_async")
    def test_infrastructure_failures_do_not_count_toward_the_quota(self, mock_apply):
        self.challenge.max_eval_requests = 2
        db.session.commit()
        self._past_submission(self.competitor, detailed_status="failed_infra", status="failed")
        self._past_submission(self.competitor, detailed_status="failed_infra", status="failed")
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={"selected_cells": self.valid_cells},
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 202

    def test_ordinary_failures_count_toward_the_quota(self):
        self.challenge.max_eval_requests = 2
        db.session.commit()
        self._past_submission(self.competitor, detailed_status="failed", status="failed")
        self._past_submission(self.competitor, detailed_status="failed", status="failed")
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={"selected_cells": self.valid_cells},
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 429
        assert resp.get_json()["code"] == "ERR_DAILY_LIMIT_REACHED"

    @patch("tasks.execute_submission.apply_async")
    def test_baselines_do_not_count_toward_the_admin_quota(self, mock_apply):
        self.challenge.max_eval_requests = 1
        db.session.commit()
        self._past_submission(self.admin, is_baseline=True)
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={"selected_cells": self.valid_cells},
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 202

    def test_daily_quota_resets_at_midnight_in_the_challenge_timezone(self):
        # 23:30 UTC yesterday is already today in Sofia (UTC+2 in winter, UTC+3 in summer)
        self.challenge.timezone = "Europe/Sofia"
        self.challenge.max_eval_requests = 1
        db.session.commit()
        from utils.dates import local_day_start_utc

        day_start = local_day_start_utc("Europe/Sofia")
        self._past_submission(self.competitor, created_at=day_start + timedelta(minutes=30))
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={"selected_cells": self.valid_cells},
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 429
        assert resp.get_json()["code"] == "ERR_DAILY_LIMIT_REACHED"

    @patch("tasks.execute_submission.apply_async")
    def test_submission_from_before_the_local_midnight_does_not_count(self, mock_apply):
        self.challenge.timezone = "Europe/Sofia"
        self.challenge.max_eval_requests = 1
        db.session.commit()
        from utils.dates import local_day_start_utc

        day_start = local_day_start_utc("Europe/Sofia")
        self._past_submission(self.competitor, created_at=day_start - timedelta(minutes=1))
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={"selected_cells": self.valid_cells},
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 202

    def test_daily_limit_reached(self):
        self.challenge.max_eval_requests = 0
        db.session.commit()
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={"selected_cells": self.valid_cells},
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 429
        body = resp.get_json()
        assert body["code"] == "ERR_DAILY_LIMIT_REACHED"
        assert body["limit"] == 0
        assert body["error"] == "Daily limit for this task reached. Max 0 runs per task per day."

    @patch("tasks.execute_submission.apply_async")
    def test_each_task_gets_the_full_daily_limit(self, mock_apply):
        self.challenge.max_eval_requests = 1
        other = Task(
            title="Submit T2",
            challenge_id=self.challenge.id,
            metrics_config='{"accuracy": {"weight": 1.0}}',
            files=LABELLED,
        )
        db.session.add(other)
        db.session.commit()
        self._past_submission(self.competitor)
        resp = self.client.post(
            f"/api/tasks/{other.id}/submit",
            json={"selected_cells": self.valid_cells},
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 202
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={"selected_cells": self.valid_cells},
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 429

    def test_killed_runs_count_toward_the_quota(self):
        self.challenge.max_eval_requests = 1
        db.session.commit()
        self._past_submission(self.competitor, detailed_status="killed", status="failed")
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={"selected_cells": self.valid_cells},
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 429

    def test_daily_limit_retry_after_is_the_time_to_the_local_midnight(self):
        from utils.dates import next_local_midnight_utc

        self.challenge.timezone = "Europe/Sofia"
        self.challenge.max_eval_requests = 0
        db.session.commit()
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={"selected_cells": self.valid_cells},
            headers=self._auth(self.comp_token),
        )
        midnight = next_local_midnight_utc("Europe/Sofia")
        expected = (midnight - utcnow()).total_seconds()
        assert abs(int(resp.headers["Retry-After"]) - expected) <= 5
        assert resp.get_json()["resets_at"] == midnight.isoformat() + "Z"

    def test_rolling_task_limit_reports_when_a_run_frees(self):
        self.task.max_submissions_per_period = 1
        self.task.submission_period_hours = 2
        db.session.commit()
        sent = utcnow() - timedelta(minutes=30)
        self._past_submission(self.competitor, created_at=sent)
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={"selected_cells": self.valid_cells},
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 429
        body = resp.get_json()
        assert body["code"] == "ERR_TASK_LIMIT_REACHED"
        assert body["limit"] == 1
        assert body["resets_at"] == (sent + timedelta(hours=2)).isoformat() + "Z"
        assert 5390 <= int(resp.headers["Retry-After"]) <= 5401

    @patch("tasks.execute_submission.apply_async")
    def test_admin_submit_skips_time_checks(self, mock_apply):
        mock_apply.return_value = None
        self.challenge.start_time = utcnow() + timedelta(hours=24)
        db.session.commit()
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={"selected_cells": self.valid_cells},
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 202

    @patch("tasks.execute_submission.apply_async", side_effect=Exception("Queue down"))
    def test_submission_queue_unavailable(self, mock_apply):
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={"selected_cells": self.valid_cells},
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 503
        body = resp.get_json()
        assert "submission_id" in body
        sub = db.session.get(Submission, uuid.UUID(str(body["submission_id"])))
        assert sub.status == "failed"
        assert sub.detailed_status == "failed_infra"
        # No message was sent, so no attempt id is kept
        assert sub.celery_task_id is None

    def test_submit_blocked_by_problem_codes(self):
        self.task.problem_codes = ["ERR_HF_DOWNLOAD_FAILED", "ERR_BASELINE_FAILED"]
        db.session.flush()
        resp = self.client.post(
            f"/api/tasks/{self.task.id}/submit",
            json={"selected_cells": self.valid_cells},
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 403
        body = resp.get_json()
        assert body["code"] == "ERR_TASK_NOT_READY"
        assert sorted(p["code"] for p in body["problems"]) == [
            "ERR_BASELINE_FAILED",
            "ERR_HF_DOWNLOAD_FAILED",
        ]


class TestGetSubmissions:
    @pytest.fixture(autouse=True)
    def setup(self, db_session, client, auth_headers, csrf_headers, redis_flush):
        self.client = client
        self._auth = auth_headers
        self.csrf_headers = csrf_headers
        self.seed_basic_data()

    def seed_basic_data(self):
        self.challenge = Challenge(
            title="Get Subs Test",
            description="Test",
            max_eval_requests=5,
            start_time=utcnow() - timedelta(hours=48),
            end_time=utcnow() + timedelta(hours=48),
            is_frozen=False,
            scores_finalized=False,
            is_active=True,
        )
        db.session.add(self.challenge)
        db.session.flush()

        self.task = Task(
            title="Get Subs T1",
            challenge_id=self.challenge.id,
            time_limit_sec=300,
            max_submissions_per_period=10,
            metrics_config='{"accuracy": {"weight": 1.0}}',
        )
        db.session.add(self.task)
        db.session.flush()

        self.competitor = User(
            username="comp_getsubs",
            password_hash="x",
            role="competitor",
            alias_id="CG",
            challenge_id=self.challenge.id,
        )
        db.session.add(self.competitor)

        self.other_comp = User(
            username="other_getsubs",
            password_hash="x",
            role="competitor",
            alias_id="OG",
            challenge_id=self.challenge.id,
        )
        db.session.add(self.other_comp)

        self.admin = User(username="admin_getsubs", password_hash="x", role="admin", alias_id="AG")
        db.session.add(self.admin)
        db.session.commit()

        self.sub1 = Submission(
            user_id=self.competitor.id,
            challenge_id=self.challenge.id,
            task_id=self.task.id,
            status="completed",
            code_cells="[]",
        )
        db.session.add(self.sub1)

        self.sub2 = Submission(
            user_id=self.other_comp.id,
            challenge_id=self.challenge.id,
            task_id=self.task.id,
            status="completed",
            code_cells="[]",
        )
        db.session.add(self.sub2)
        db.session.commit()
        db.session.expire_all()

        self.comp_token = generate_token(self.competitor.id, role="competitor")
        self.other_token = generate_token(self.other_comp.id, role="competitor")
        self.admin_token = generate_token(self.admin.id, role="admin")

    def test_competitor_sees_only_own_submissions(self):
        resp = self.client.get(
            f"/api/challenges/{self.challenge.id}/submissions",
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert len(body["submissions"]) == 1
        assert body["submissions"][0]["id"] == self.sub1.id

    def test_other_competitor_sees_only_own_submissions(self):
        resp = self.client.get(
            f"/api/challenges/{self.challenge.id}/submissions",
            headers=self._auth(self.other_token),
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert len(body["submissions"]) == 1
        assert body["submissions"][0]["id"] == self.sub2.id

    def test_admin_sees_all_submissions(self):
        resp = self.client.get(
            f"/api/challenges/{self.challenge.id}/submissions",
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert len(body["submissions"]) == 2

    def test_not_registered_competitor(self):
        unreg = User(
            username="unreg",
            password_hash="x",
            role="competitor",
            alias_id="UR",
            challenge_id=999,
        )
        db.session.add(unreg)
        db.session.commit()
        token = generate_token(unreg.id, role="competitor")
        resp = self.client.get(
            f"/api/challenges/{self.challenge.id}/submissions",
            headers=self._auth(token),
        )
        assert resp.status_code == 403
        assert resp.get_json()["code"] == "ERR_NOT_REGISTERED"

    def test_pagination_returns_metadata(self):
        resp = self.client.get(
            f"/api/challenges/{self.challenge.id}/submissions?page=1&per_page=1",
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert "page" in body
        assert "per_page" in body
        assert "total" in body
        assert "pages" in body
        assert body["page"] == 1
        assert body["per_page"] == 1
        assert body["total"] == 2

    def test_empty_list_when_no_submissions(self):
        empty_challenge = Challenge(
            title="Empty",
            description="Test",
            max_eval_requests=5,
            start_time=utcnow() - timedelta(hours=48),
            end_time=utcnow() + timedelta(hours=48),
            is_frozen=False,
            scores_finalized=False,
            is_active=True,
        )
        db.session.add(empty_challenge)
        db.session.commit()
        resp = self.client.get(
            f"/api/challenges/{empty_challenge.id}/submissions",
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert len(body["submissions"]) == 0
        assert body["total"] == 0


class TestGetSubmissionDetail:
    @pytest.fixture(autouse=True)
    def setup(self, db_session, client, auth_headers, csrf_headers, redis_flush):
        self.client = client
        self._auth = auth_headers
        self.csrf_headers = csrf_headers
        self.seed_basic_data()

    def seed_basic_data(self):
        self.challenge = Challenge(
            title="Detail Test",
            description="Test",
            max_eval_requests=5,
            start_time=utcnow() - timedelta(hours=48),
            end_time=utcnow() + timedelta(hours=48),
            is_frozen=False,
            scores_finalized=False,
            is_active=True,
        )
        db.session.add(self.challenge)
        db.session.flush()

        self.task = Task(
            title="Detail T1",
            challenge_id=self.challenge.id,
            time_limit_sec=300,
            max_submissions_per_period=10,
            metrics_config='{"accuracy": {"weight": 1.0}}',
        )
        db.session.add(self.task)
        db.session.flush()

        self.owner = User(
            username="owner",
            password_hash="x",
            role="competitor",
            alias_id="OW",
            challenge_id=self.challenge.id,
        )
        db.session.add(self.owner)

        self.other = User(
            username="other_detail",
            password_hash="x",
            role="competitor",
            alias_id="OD",
            challenge_id=self.challenge.id,
        )
        db.session.add(self.other)

        self.admin = User(username="admin_detail", password_hash="x", role="admin", alias_id="AD")
        db.session.add(self.admin)
        db.session.commit()

        self.submission = Submission(
            user_id=self.owner.id,
            challenge_id=self.challenge.id,
            task_id=self.task.id,
            status="completed",
            code_cells="[]",
        )
        db.session.add(self.submission)
        db.session.commit()

        self.owner_token = generate_token(self.owner.id, role="competitor")
        self.other_token = generate_token(self.other.id, role="competitor")
        self.admin_token = generate_token(self.admin.id, role="admin")

    def test_owner_can_view_own_submission(self):
        resp = self.client.get(
            f"/api/submissions/{self.submission.id}",
            headers=self._auth(self.owner_token),
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["id"] == self.submission.id

    def test_admin_can_view_any_submission(self):
        resp = self.client.get(
            f"/api/submissions/{self.submission.id}",
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["id"] == self.submission.id

    def test_competitor_cannot_view_others_submission(self):
        resp = self.client.get(
            f"/api/submissions/{self.submission.id}",
            headers=self._auth(self.other_token),
        )
        assert resp.status_code == 404
        assert resp.get_json()["code"] == "ERR_NOT_FOUND"

    def test_returns_404_for_missing_submission(self):
        resp = self.client.get("/api/submissions/99999", headers=self._auth(self.admin_token))
        assert resp.status_code == 404

    def test_to_dict_includes_expected_fields(self):
        resp = self.client.get(
            f"/api/submissions/{self.submission.id}",
            headers=self._auth(self.owner_token),
        )
        body = resp.get_json()
        assert "id" in body
        assert "status" in body
        assert "task_id" in body
        assert "challenge_id" in body
        assert "created_at" in body
        assert "user" in body


class TestStreamSubmissionLogs:
    @pytest.fixture(autouse=True)
    def setup(self, db_session, client, auth_headers, csrf_headers, redis_flush):
        self.client = client
        self._auth = auth_headers
        self.csrf_headers = csrf_headers
        self.seed_basic_data()

    def seed_basic_data(self):
        self.challenge = Challenge(
            title="Logs Test",
            description="Test",
            max_eval_requests=5,
            start_time=utcnow() - timedelta(hours=48),
            end_time=utcnow() + timedelta(hours=48),
            is_frozen=False,
            scores_finalized=False,
            is_active=True,
        )
        db.session.add(self.challenge)
        db.session.flush()

        self.task = Task(
            title="Logs T1",
            challenge_id=self.challenge.id,
            time_limit_sec=300,
            max_submissions_per_period=10,
            metrics_config='{"accuracy": {"weight": 1.0}}',
        )
        db.session.add(self.task)
        db.session.flush()

        self.owner = User(
            username="logs_owner",
            password_hash="x",
            role="competitor",
            alias_id="LO",
            challenge_id=self.challenge.id,
        )
        db.session.add(self.owner)

        self.other = User(
            username="logs_other",
            password_hash="x",
            role="competitor",
            alias_id="LOT",
            challenge_id=self.challenge.id,
        )
        db.session.add(self.other)

        self.admin = User(username="logs_admin", password_hash="x", role="admin", alias_id="LA")
        db.session.add(self.admin)
        db.session.commit()

        self.submission = Submission(
            user_id=self.owner.id,
            challenge_id=self.challenge.id,
            task_id=self.task.id,
            status="queued",
            code_cells="[]",
        )
        db.session.add(self.submission)
        db.session.commit()

        self.owner_token = generate_token(self.owner.id, role="competitor")
        self.other_token = generate_token(self.other.id, role="competitor")
        self.admin_token = generate_token(self.admin.id, role="admin")

    def test_returns_404_for_missing_submission(self):
        resp = self.client.get(
            "/api/submissions/99999/logs/live", headers=self._auth(self.admin_token)
        )
        assert resp.status_code == 404

    def test_competitor_cannot_view_others_logs(self):
        resp = self.client.get(
            f"/api/submissions/{self.submission.id}/logs/live",
            headers=self._auth(self.other_token),
        )
        assert resp.status_code == 403

    def test_owner_can_stream_logs(self):
        self.submission.status = "completed"
        db.session.commit()
        resp = self.client.get(
            f"/api/submissions/{self.submission.id}/logs/live",
            headers=self._auth(self.owner_token),
        )
        try:
            assert resp.status_code == 200
            assert resp.mimetype == "text/event-stream"
        finally:
            resp.close()

    def test_admin_can_stream_logs(self):
        self.submission.status = "completed"
        db.session.commit()
        resp = self.client.get(
            f"/api/submissions/{self.submission.id}/logs/live",
            headers=self._auth(self.admin_token),
        )
        try:
            assert resp.status_code == 200
            assert resp.mimetype == "text/event-stream"
        finally:
            resp.close()

    def test_sse_response_contains_initial_event(self):
        self.submission.status = "completed"
        db.session.commit()
        resp = self.client.get(
            f"/api/submissions/{self.submission.id}/logs/live",
            headers=self._auth(self.owner_token),
        )
        data = resp.data.decode("utf-8")
        assert "data: " in data
        assert "info" in data


class TestGetUserBestSubmissions:
    @pytest.fixture(autouse=True)
    def setup(self, db_session, client, auth_headers):
        self.client = client
        self._auth = auth_headers
        self.challenge = Challenge(
            title="Best submissions",
            start_time=utcnow() - timedelta(hours=2),
            end_time=utcnow() + timedelta(hours=2),
        )
        db.session.add(self.challenge)
        db.session.flush()

        self.tasks = [
            Task(title="First", challenge_id=self.challenge.id),
            Task(title="Second", challenge_id=self.challenge.id),
        ]
        self.admin = User(username="best_admin", password_hash="x", role="admin", alias_id="BA")
        self.competitor = User(
            username="best_competitor",
            password_hash="x",
            role="competitor",
            alias_id="BC",
            challenge_id=self.challenge.id,
        )
        self.other_competitor = User(
            username="other_best_competitor",
            password_hash="x",
            role="competitor",
            alias_id="OB",
        )
        db.session.add_all([*self.tasks, self.admin, self.competitor, self.other_competitor])
        db.session.flush()

        for index in range(101):
            db.session.add(
                Submission(
                    user_id=self.competitor.id,
                    challenge_id=self.challenge.id,
                    task_id=self.tasks[0].id,
                    status="completed",
                    public_score=float(index),
                )
            )
        selected = Submission(
            user_id=self.competitor.id,
            challenge_id=self.challenge.id,
            task_id=self.tasks[1].id,
            status="completed",
            public_score=1.0,
            is_final_selection=True,
        )
        db.session.add(selected)
        db.session.commit()
        self.admin_token = generate_token(self.admin.id, role="admin")
        self.competitor_token = generate_token(self.competitor.id, role="competitor")

    def test_returns_one_canonical_result_per_task_without_pagination(self):
        response = self.client.get(
            f"/api/challenges/{self.challenge.id}/users/{self.competitor.id}/best-submissions",
            headers=self._auth(self.admin_token),
        )

        assert response.status_code == 200
        items = response.get_json()["items"]
        assert [item["task_id"] for item in items] == [str(task.id) for task in self.tasks]
        assert items[0]["public_score"] == 100.0
        assert items[1]["is_final_selection"] is True

    def test_rejects_competitors(self):
        response = self.client.get(
            f"/api/challenges/{self.challenge.id}/users/{self.competitor.id}/best-submissions",
            headers=self._auth(self.competitor_token),
        )

        assert response.status_code == 403

    def test_hides_users_outside_the_challenge(self):
        response = self.client.get(
            f"/api/challenges/{self.challenge.id}/users/{self.other_competitor.id}/best-submissions",
            headers=self._auth(self.admin_token),
        )

        assert response.status_code == 404
        assert response.get_json()["code"] == "ERR_USER_NOT_FOUND"


def test_only_staff_see_and_download_the_executed_notebook(
    client, tokens, csrf_headers, sample_submission, db_session, tmp_path
):
    path = tmp_path / "executed.ipynb"
    path.write_bytes(b'{"cells": []}')
    sample_submission.executed_notebook_path = str(path)
    db_session.commit()
    url = f"/api/submissions/{sample_submission.id}"
    admin = csrf_headers(tokens.admin)
    owner = csrf_headers(tokens.competitor)
    assert client.get(url, headers=admin).get_json()["has_executed_notebook"] is True
    assert client.get(url, headers=owner).get_json()["has_executed_notebook"] is False
    download = client.get(f"{url}/files/executed", headers=admin)
    assert download.status_code == 200
    assert download.data == b'{"cells": []}'
    assert ".executed.ipynb" in download.headers["Content-Disposition"]
    assert download.mimetype == "application/x-ipynb+json"
    assert client.get(f"{url}/files/executed", headers=owner).status_code == 403
