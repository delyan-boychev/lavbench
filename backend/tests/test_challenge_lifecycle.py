"""pytest tests for challenge lifecycle endpoints: finalize, archive, test-competition.

Uses fixture-based patterns from conftest.py.
"""

import json

import pytest

from utils.dates import utcnow

# ── Finalize endpoint:  POST /challenges/<id>/finalize ──
# Requires role: jury


class TestFinalizeChallenge:
    """Tests for POST /challenges/<id>/finalize."""

    @pytest.fixture(autouse=True)
    def make_challenge_ended(self, db_session, sample_challenge):
        from datetime import timedelta

        # Past the deadline, its grace and the final-selection window
        sample_challenge.end_time = utcnow() - timedelta(minutes=10)
        db_session.commit()

    def test_finalize_as_jury_success(
        self,
        client,
        db_session,
        sample_challenge,
        sample_competitor,
        sample_task,
        create_user,
    ):
        jury = create_user(
            username="finalize-jury", role="jury", jury_challenges=[sample_challenge]
        )
        from utils.auth_utils import generate_token

        token = generate_token(jury.id, "jury")
        headers = {"Authorization": f"Bearer {token}"}

        sample_competitor.manual_points = {str(sample_task.id): 90}
        db_session.commit()

        res = client.post(
            f"/api/challenges/{sample_challenge.id}/finalize",
            data=json.dumps({}),
            content_type="application/json",
            headers=headers,
        )
        assert res.status_code == 200
        data = res.get_json()
        assert data["challenge"]["scores_finalized"] is True

        db_session.refresh(sample_challenge)
        assert sample_challenge.scores_finalized is True

    def test_finalize_admin_forbidden(self, client, db_session, sample_challenge, tokens):
        headers = {"Authorization": f"Bearer {tokens.admin}"}
        res = client.post(
            f"/api/challenges/{sample_challenge.id}/finalize",
            data=json.dumps({}),
            content_type="application/json",
            headers=headers,
        )
        assert res.status_code == 403

    def test_finalize_competitor_forbidden(self, client, sample_challenge, tokens):
        headers = {"Authorization": f"Bearer {tokens.competitor}"}
        res = client.post(
            f"/api/challenges/{sample_challenge.id}/finalize",
            data=json.dumps({}),
            content_type="application/json",
            headers=headers,
        )
        assert res.status_code == 403

    def test_finalize_challenge_not_found(self, client, create_user):
        jury = create_user(username="finalize-jury-nf", role="jury")
        from utils.auth_utils import generate_token

        token = generate_token(jury.id, "jury")
        headers = {"Authorization": f"Bearer {token}"}

        res = client.post(
            "/api/challenges/99999/finalize",
            data=json.dumps({}),
            content_type="application/json",
            headers=headers,
        )
        assert res.status_code == 404

    def test_finalize_missing_manual_points(
        self,
        client,
        db_session,
        sample_challenge,
        sample_competitor,
        sample_task,
        create_user,
    ):
        from models import Submission

        sub = Submission(
            user_id=sample_competitor.id,
            challenge_id=sample_challenge.id,
            task_id=sample_task.id,
            status="completed",
            public_score=0.85,
            code_cells="[]",
        )
        db_session.add(sub)
        db_session.commit()

        jury = create_user(
            username="finalize-jury-mp", role="jury", jury_challenges=[sample_challenge]
        )
        from utils.auth_utils import generate_token

        token = generate_token(jury.id, "jury")
        headers = {"Authorization": f"Bearer {token}"}

        sample_competitor.manual_points = None
        db_session.commit()

        res = client.post(
            f"/api/challenges/{sample_challenge.id}/finalize",
            data=json.dumps({}),
            content_type="application/json",
            headers=headers,
        )
        assert res.status_code == 400
        assert "missing manual points" in res.get_json()["error"].lower()

    def test_finalize_repeat_finalize(
        self,
        client,
        db_session,
        sample_challenge,
        sample_competitor,
        sample_task,
        create_user,
    ):
        jury = create_user(
            username="finalize-jury-rf", role="jury", jury_challenges=[sample_challenge]
        )
        from utils.auth_utils import generate_token

        token = generate_token(jury.id, "jury")
        headers = {"Authorization": f"Bearer {token}"}

        sample_competitor.manual_points = {str(sample_task.id): 85}
        db_session.commit()

        res1 = client.post(
            f"/api/challenges/{sample_challenge.id}/finalize",
            data=json.dumps({}),
            content_type="application/json",
            headers=headers,
        )
        assert res1.status_code == 200

        res2 = client.post(
            f"/api/challenges/{sample_challenge.id}/finalize",
            data=json.dumps({}),
            content_type="application/json",
            headers=headers,
        )
        assert res2.status_code == 400
        assert "already finalized" in res2.get_json()["error"].lower()

    def test_finalize_reveal_options(
        self,
        client,
        db_session,
        sample_challenge,
        sample_competitor,
        sample_task,
        create_user,
    ):
        jury = create_user(
            username="finalize-jury-ro", role="jury", jury_challenges=[sample_challenge]
        )
        from utils.auth_utils import generate_token

        token = generate_token(jury.id, "jury")
        headers = {"Authorization": f"Bearer {token}"}

        sample_competitor.manual_points = {str(sample_task.id): 75}
        db_session.commit()

        # Finalize first (no reveal options)
        res = client.post(
            f"/api/challenges/{sample_challenge.id}/finalize",
            data=json.dumps({}),
            content_type="application/json",
            headers=headers,
        )
        assert res.status_code == 200
        db_session.refresh(sample_challenge)
        assert sample_challenge.scores_finalized is True

        # Toggle reveal — turn off
        res2 = client.put(
            f"/api/challenges/{sample_challenge.id}/reveal-results",
            data=json.dumps({"reveal_results": False}),
            content_type="application/json",
            headers=headers,
        )
        assert res2.status_code == 200
        db_session.refresh(sample_challenge)
        assert sample_challenge.reveal_results is False

        # Toggle reveal — turn back on
        res3 = client.put(
            f"/api/challenges/{sample_challenge.id}/reveal-results",
            data=json.dumps({"reveal_results": True}),
            content_type="application/json",
            headers=headers,
        )
        assert res3.status_code == 200
        db_session.refresh(sample_challenge)
        assert sample_challenge.reveal_results is True

        # Toggle reveal as admin — turn off
        admin = create_user(username="finalize-admin-ro", role="admin")
        admin_token = generate_token(admin.id, "admin")
        admin_headers = {"Authorization": f"Bearer {admin_token}"}
        res_admin = client.put(
            f"/api/challenges/{sample_challenge.id}/reveal-results",
            data=json.dumps({"reveal_results": False}),
            content_type="application/json",
            headers=admin_headers,
        )
        assert res_admin.status_code == 200
        db_session.refresh(sample_challenge)
        assert sample_challenge.reveal_results is False

    def test_finalize_before_ended_returns_409(
        self,
        client,
        db_session,
        sample_challenge,
        sample_competitor,
        sample_task,
        create_user,
    ):
        from datetime import timedelta

        # Override end_time to be in the future
        sample_challenge.end_time = utcnow() + timedelta(hours=2)
        sample_competitor.manual_points = {str(sample_task.id): 90}
        db_session.commit()

        jury = create_user(
            username="finalize-jury-be", role="jury", jury_challenges=[sample_challenge]
        )
        from utils.auth_utils import generate_token

        token = generate_token(jury.id, "jury")
        headers = {"Authorization": f"Bearer {token}"}

        res = client.post(
            f"/api/challenges/{sample_challenge.id}/finalize",
            data=json.dumps({}),
            content_type="application/json",
            headers=headers,
        )
        assert res.status_code == 409
        body = res.get_json()
        assert body["code"] == "ERR_COMPETITION_NOT_ENDED"
        assert body["available_at"]


# ── Archive endpoint:  POST /challenges/<id>/archive ──
# (Basic toggle tested in TestArchiveChallenge — pytest-style coverage here)


class TestArchiveChallengePytest:
    """Additional archive edge-cases not covered by TestArchiveChallenge."""

    def test_archive_jury_can_toggle(self, client, db_session, sample_challenge, create_user):
        jury = create_user(username="archive-jury", role="jury", jury_challenges=[sample_challenge])
        from utils.auth_utils import generate_token

        token = generate_token(jury.id, "jury")
        headers = {"Authorization": f"Bearer {token}"}

        assert sample_challenge.is_archived is False
        res = client.post(
            f"/api/challenges/{sample_challenge.id}/archive",
            headers=headers,
        )
        assert res.status_code == 200
        db_session.refresh(sample_challenge)
        assert sample_challenge.is_archived is True

        res = client.post(
            f"/api/challenges/{sample_challenge.id}/archive",
            headers=headers,
        )
        assert res.status_code == 200
        db_session.refresh(sample_challenge)
        assert sample_challenge.is_archived is False

        from models import AuditLog

        logged = [
            (log.action_type, log.target_type)
            for log in AuditLog.query.filter_by(target_id=str(sample_challenge.id))
            .order_by(AuditLog.timestamp)
            .all()
        ]
        # Restoring is its own action on the same target, not "archive" on a "restore" target
        assert logged[-2:] == [("archive", "challenge"), ("unarchive", "challenge")]

    def test_archive_closes_the_window(self, client, db_session, sample_challenge, tokens):
        headers = {"Authorization": f"Bearer {tokens.admin}"}
        res = client.post(
            f"/api/challenges/{sample_challenge.id}/archive",
            headers=headers,
        )
        assert res.status_code == 200
        assert res.get_json()["challenge"]["window"]["state"] == "closed"

    def test_archive_challenge_persisted(self, client, db_session, sample_challenge, tokens):
        headers = {"Authorization": f"Bearer {tokens.admin}"}
        client.post(
            f"/api/challenges/{sample_challenge.id}/archive",
            headers=headers,
        )
        db_session.refresh(sample_challenge)
        assert sample_challenge.is_archived is True

        client.post(
            f"/api/challenges/{sample_challenge.id}/archive",
            headers=headers,
        )
        db_session.refresh(sample_challenge)
        assert sample_challenge.is_archived is False


# ── Test-Stage creation via competition create/update ──


class TestTestStageViaCompetitionCreate:
    """Test stage created via POST /challenges with test_stage_* fields."""

    def test_create_challenge_with_test_stage(self, client, db_session, tokens):
        from datetime import timedelta

        now = utcnow()
        start = now + timedelta(days=1)
        test_start = now + timedelta(hours=1)
        test_end = now + timedelta(hours=2)
        payload = {
            "title": "Comp With Test Stage",
            "start_time": start.isoformat() + "Z",
            "end_time": (start + timedelta(days=7)).isoformat() + "Z",
            "test_stage_start_time": test_start.isoformat() + "Z",
            "test_stage_end_time": test_end.isoformat() + "Z",
            "timezone": "UTC",
        }
        headers = {"Authorization": f"Bearer {tokens.admin}"}
        res = client.post(
            "/api/challenges",
            data=json.dumps(payload),
            content_type="application/json",
            headers=headers,
        )
        assert res.status_code == 201
        data = res.get_json()
        assert data["title"] == "Comp With Test Stage"

        from models import Stage, Task

        stages = Stage.query.filter_by(challenge_id=data["id"]).all()
        test_stages = [s for s in stages if s.is_test]
        assert len(test_stages) == 1
        assert test_stages[0].stage_number == 0

        tasks = Task.query.filter_by(stage_id=test_stages[0].id).all()
        assert len(tasks) == 1
        assert tasks[0].title == "Warm-up Test Task"

        import hashlib
        import os

        template = os.path.join(
            os.path.dirname(os.path.dirname(__file__)), "test_stage_templates", "labels.parquet"
        )
        with open(template, "rb") as fh:
            labels = fh.read()
        (entry,) = json.loads(tasks[0].files)
        assert entry["size_bytes"] == len(labels)
        assert entry["sha256"] == hashlib.sha256(labels).hexdigest()

    def test_update_challenge_adds_test_stage(
        self, client, db_session, sample_future_challenge, tokens
    ):
        from datetime import timedelta

        test_start = sample_future_challenge.start_time - timedelta(hours=4)
        test_end = sample_future_challenge.start_time - timedelta(hours=2)
        payload = {
            "test_stage_start_time": test_start.isoformat() + "Z",
            "test_stage_end_time": test_end.isoformat() + "Z",
        }
        headers = {"Authorization": f"Bearer {tokens.admin}"}
        res = client.put(
            f"/api/challenges/{sample_future_challenge.id}",
            data=json.dumps(payload),
            content_type="application/json",
            headers=headers,
        )
        assert res.status_code == 200

        from models import Stage

        stages = Stage.query.filter_by(challenge_id=sample_future_challenge.id, is_test=True).all()
        assert len(stages) == 1

    def test_update_challenge_removes_test_stage(
        self, client, db_session, sample_future_challenge, tokens
    ):
        from datetime import timedelta

        from models import Stage

        test_stage = Stage(
            challenge_id=sample_future_challenge.id,
            stage_number=0,
            title="Test Stage",
            start_time=sample_future_challenge.start_time - timedelta(hours=4),
            end_time=sample_future_challenge.start_time - timedelta(hours=2),
            is_test=True,
        )
        db_session.add(test_stage)
        db_session.commit()

        payload = {"test_stage_start_time": "", "test_stage_end_time": ""}
        headers = {"Authorization": f"Bearer {tokens.admin}"}
        res = client.put(
            f"/api/challenges/{sample_future_challenge.id}",
            data=json.dumps(payload),
            content_type="application/json",
            headers=headers,
        )
        assert res.status_code == 200

        remaining = Stage.query.filter_by(
            challenge_id=sample_future_challenge.id, is_test=True
        ).all()
        assert len(remaining) == 0


class TestTestStageMustEndBeforeTheStart:
    """A test stage ending after the competition start is refused before anything is saved."""

    def _send(self, client, tokens, method, url, payload):
        return getattr(client, method)(
            url,
            data=json.dumps(payload),
            content_type="application/json",
            headers={"Authorization": f"Bearer {tokens.admin}"},
        )

    def test_create_is_refused_and_saves_nothing(self, client, db_session, tokens):
        from datetime import timedelta

        from models import Challenge, Stage

        start = utcnow() + timedelta(days=1)
        payload = {
            "title": "Late Test Stage",
            "start_time": start.isoformat() + "Z",
            "end_time": (start + timedelta(days=7)).isoformat() + "Z",
            "test_stage_start_time": (start - timedelta(hours=1)).isoformat() + "Z",
            "test_stage_end_time": (start + timedelta(hours=1)).isoformat() + "Z",
            "timezone": "UTC",
        }
        res = self._send(client, tokens, "post", "/api/challenges", payload)
        assert res.status_code == 422
        assert res.get_json()["code"] == "ERR_TEST_STAGE_AFTER_START"
        assert res.get_json()["field"] == "test_stage_end_time"
        assert Challenge.query.filter_by(title="Late Test Stage").count() == 0
        assert Stage.query.count() == 0

    def test_update_is_refused_and_changes_nothing(
        self, client, db_session, sample_future_challenge, tokens
    ):
        from datetime import timedelta

        from models import Stage

        start = sample_future_challenge.start_time
        payload = {
            "title": "Renamed",
            "test_stage_start_time": (start - timedelta(hours=1)).isoformat() + "Z",
            "test_stage_end_time": (start + timedelta(minutes=1)).isoformat() + "Z",
        }
        url = f"/api/challenges/{sample_future_challenge.id}"
        res = self._send(client, tokens, "put", url, payload)
        assert res.status_code == 422
        assert res.get_json()["code"] == "ERR_TEST_STAGE_AFTER_START"
        db_session.expire_all()
        assert sample_future_challenge.title != "Renamed"
        assert Stage.query.filter_by(challenge_id=sample_future_challenge.id).count() == 0

    def test_moving_the_start_before_the_test_stage_end_is_refused(
        self, client, db_session, sample_future_challenge, tokens
    ):
        from datetime import timedelta

        from models import Stage

        start = sample_future_challenge.start_time
        db_session.add(
            Stage(
                challenge_id=sample_future_challenge.id,
                stage_number=0,
                title="Test Stage",
                start_time=start - timedelta(hours=4),
                end_time=start - timedelta(hours=2),
                is_test=True,
            )
        )
        db_session.commit()
        new_start = start - timedelta(hours=3)
        url = f"/api/challenges/{sample_future_challenge.id}"
        res = self._send(client, tokens, "put", url, {"start_time": new_start.isoformat() + "Z"})
        assert res.status_code == 422
        assert res.get_json()["code"] == "ERR_TEST_STAGE_AFTER_START"
        db_session.expire_all()
        assert sample_future_challenge.start_time == start


# ── Test-Stage scoring exclusion: test stage subs excluded from leaderboard ──


class TestTestStageScoring:
    """Test stage submissions are excluded from leaderboard."""

    def test_test_stage_submission_excluded_from_leaderboard(
        self, client, db_session, sample_future_challenge, sample_competitor, tokens
    ):
        from datetime import timedelta

        from models import Stage, Submission, Task

        now = utcnow()
        comp_start = sample_future_challenge.start_time

        test_stage = Stage(
            challenge_id=sample_future_challenge.id,
            stage_number=0,
            title="Test Stage",
            start_time=now,
            end_time=comp_start - timedelta(hours=1),
            is_test=True,
        )
        db_session.add(test_stage)
        db_session.commit()

        test_task = Task(
            challenge_id=sample_future_challenge.id,
            stage_id=test_stage.id,
            title="Warm-up Test Task",
            files="[]",
        )
        db_session.add(test_task)
        db_session.commit()

        sub = Submission(
            user_id=sample_competitor.id,
            challenge_id=sample_future_challenge.id,
            task_id=test_task.id,
            status="completed",
            public_score=0.95,
            private_score=0.95,
        )
        db_session.add(sub)
        db_session.commit()

        from services.leaderboard_service import build_and_cache_leaderboard

        lb = build_and_cache_leaderboard(sample_future_challenge.id)
        if lb:
            found = any(str(entry["user"]["id"]) == str(sample_competitor.id) for entry in lb)
            assert not found, "Test stage submission should not appear in leaderboard"

    def test_regular_stage_submission_still_counts(
        self,
        client,
        db_session,
        sample_challenge,
        sample_task,
        sample_competitor,
        tokens,
    ):
        from models import Stage, Submission

        regular_stage = Stage(
            challenge_id=sample_challenge.id,
            stage_number=1,
            title="Regular Stage",
            start_time=sample_challenge.start_time,
            end_time=sample_challenge.end_time,
            is_test=False,
        )
        db_session.add(regular_stage)
        db_session.commit()

        sample_task.stage_id = regular_stage.id
        db_session.commit()

        sub = Submission(
            user_id=sample_competitor.id,
            challenge_id=sample_challenge.id,
            task_id=sample_task.id,
            status="completed",
            public_score=0.85,
            private_score=0.85,
        )
        db_session.add(sub)
        db_session.commit()

        from services.leaderboard_service import build_and_cache_leaderboard

        lb = build_and_cache_leaderboard(sample_challenge.id)
        assert lb is not None
        found = any(str(entry["user"]["id"]) == str(sample_competitor.id) for entry in lb)
        assert found, "Regular stage submission should appear in leaderboard"


# ── Task stage assignment validation ──


class TestTaskStageAssignment:
    """Tasks must be assigned to a stage once the competition has any stage."""

    def test_task_requires_stage_id_when_stages_exist(
        self, client, db_session, sample_challenge, tokens
    ):
        from models import Stage

        stage = Stage(
            challenge_id=sample_challenge.id,
            stage_number=1,
            title="Regular Stage",
            start_time=sample_challenge.start_time,
            end_time=sample_challenge.end_time,
            is_test=False,
        )
        db_session.add(stage)
        db_session.commit()

        headers = {
            "Authorization": f"Bearer {tokens.admin}",
            "Content-Type": "multipart/form-data",
        }
        import io
        import json as json_mod

        data = {
            "title": "New Task No Stage",
            "stage_id": "",
        }
        data["baseline_notebook"] = (
            io.BytesIO(
                json_mod.dumps(
                    {"cells": [], "metadata": {}, "nbformat": 4, "nbformat_minor": 2}
                ).encode()
            ),
            "baseline.ipynb",
        )
        res = client.post(
            f"/api/challenges/{sample_challenge.id}/tasks",
            headers=headers,
            data=data,
        )
        assert res.status_code == 400
        err = res.get_json()["error"].lower()
        assert "must be assigned to a stage" in err

    def test_task_without_stage_id_allowed_when_no_stages(
        self, client, db_session, sample_challenge, tokens
    ):
        headers = {
            "Authorization": f"Bearer {tokens.admin}",
            "Content-Type": "multipart/form-data",
        }
        import io
        import json as json_mod

        data = {
            "title": "Stage-less Task",
            "stage_id": "",
        }
        data["baseline_notebook"] = (
            io.BytesIO(
                json_mod.dumps(
                    {"cells": [], "metadata": {}, "nbformat": 4, "nbformat_minor": 2}
                ).encode()
            ),
            "baseline.ipynb",
        )
        res = client.post(
            f"/api/challenges/{sample_challenge.id}/tasks",
            headers=headers,
            data=data,
        )
        # The request may fail for other reasons (missing evaluator etc.) but not for stage
        if res.status_code == 400:
            err = res.get_json()["error"].lower()
            assert "must be assigned to a stage" not in err

    def test_task_without_stage_id_refused_when_only_test_stage(
        self, client, db_session, sample_future_challenge, tokens
    ):
        from datetime import timedelta

        from models import Stage

        now = utcnow()
        test_stage = Stage(
            challenge_id=sample_future_challenge.id,
            stage_number=0,
            title="Test Stage",
            start_time=now,
            end_time=sample_future_challenge.start_time - timedelta(hours=1),
            is_test=True,
        )
        db_session.add(test_stage)
        db_session.commit()

        headers = {
            "Authorization": f"Bearer {tokens.admin}",
            "Content-Type": "multipart/form-data",
        }
        import io
        import json as json_mod

        data = {
            "title": "Stage-less Task",
            "stage_id": "",
        }
        data["baseline_notebook"] = (
            io.BytesIO(
                json_mod.dumps(
                    {"cells": [], "metadata": {}, "nbformat": 4, "nbformat_minor": 2}
                ).encode()
            ),
            "baseline.ipynb",
        )
        res = client.post(
            f"/api/challenges/{sample_future_challenge.id}/tasks",
            headers=headers,
            data=data,
        )
        assert res.status_code == 400
        assert (res.get_json()["code"], res.get_json()["field"]) == (
            "ERR_STAGE_REQUIRED",
            "stage_id",
        )


class TestResultSnapshots:
    """The official ranking is stored at each finalise and each later points change."""

    @pytest.fixture(autouse=True)
    def ended(self, db_session, sample_challenge, sample_task, create_user):
        from datetime import timedelta

        from models import Stage, Submission, Task
        from utils.auth_utils import generate_token

        sample_challenge.end_time = utcnow() - timedelta(minutes=10)
        self.stage_one = Stage(
            challenge_id=sample_challenge.id,
            stage_number=1,
            title="One",
            start_time=utcnow() - timedelta(hours=2),
            end_time=utcnow() - timedelta(minutes=10),
        )
        self.stage_two = Stage(
            challenge_id=sample_challenge.id,
            stage_number=2,
            title="Two",
            start_time=utcnow() - timedelta(hours=2),
            end_time=utcnow() - timedelta(minutes=10),
        )
        db_session.add_all([self.stage_one, self.stage_two])
        db_session.flush()
        sample_task.stage_id = self.stage_one.id
        self.other_task = Task(
            title="Other", challenge_id=sample_challenge.id, stage_id=self.stage_two.id
        )
        db_session.add(self.other_task)
        db_session.flush()
        self.alice = create_user(username="snap_alice", challenge_id=sample_challenge.id)
        self.bob = create_user(username="snap_bob", challenge_id=sample_challenge.id)
        for user, score in ((self.alice, 0.9), (self.bob, 0.5)):
            for task in (sample_task, self.other_task):
                db_session.add(
                    Submission(
                        user_id=user.id,
                        challenge_id=sample_challenge.id,
                        task_id=task.id,
                        status="completed",
                        public_score=score,
                        private_score=score,
                        created_at=utcnow() - timedelta(hours=1),
                    )
                )
        # Points decide the official order, not scores: Bob ranks first
        self.alice.manual_points = {str(sample_task.id): 10, str(self.other_task.id): 5}
        self.bob.manual_points = {str(sample_task.id): 30, str(self.other_task.id): 1}
        jury = create_user(username="snap_jury", role="jury", jury_challenges=[sample_challenge])
        db_session.commit()
        self.challenge = sample_challenge
        self.task = sample_task
        self.headers = {"Authorization": f"Bearer {generate_token(jury.id, 'jury')}"}

    def _snapshots(self, stage_id=None):
        from models import ResultSnapshot

        return (
            ResultSnapshot.query.filter_by(challenge_id=self.challenge.id, stage_id=stage_id)
            .order_by(ResultSnapshot.created_at)
            .all()
        )

    def _finalize(self, client, url):
        return client.post(url, json={}, headers=self.headers)

    def test_finalise_stores_the_ranking_by_points_without_names(self, client):
        from services.leaderboard_service import build_official_ranking

        res = self._finalize(client, f"/api/challenges/{self.challenge.id}/finalize")
        assert res.status_code == 200, res.get_json()
        (snapshot,) = self._snapshots()
        assert snapshot.ranked_by == "points"
        assert [(r["user_id"], r["rank"]) for r in snapshot.payload] == [
            (str(self.bob.id), 1),
            (str(self.alice.id), 2),
        ]
        assert snapshot.payload == build_official_ranking(self.challenge)
        assert not {"name", "surname", "username", "alias_id"} & set(snapshot.payload[0])

    def test_stage_snapshot_keeps_only_the_stage_tasks(self, client):
        url = f"/api/challenges/{self.challenge.id}/stages/{self.stage_two.id}/finalize"
        assert self._finalize(client, url).status_code == 200
        (snapshot,) = self._snapshots(self.stage_two.id)
        assert all(set(row["tasks"]) == {str(self.other_task.id)} for row in snapshot.payload)
        # On the second stage Alice leads on points
        assert snapshot.payload[0]["user_id"] == str(self.alice.id)
        assert self._snapshots() == []

    def test_a_refused_finalise_stores_nothing(self, client, db_session):
        self.alice.manual_points = {}
        db_session.commit()
        res = self._finalize(client, f"/api/challenges/{self.challenge.id}/finalize")
        assert res.status_code == 400
        assert self._snapshots() == []

    def test_points_changed_after_finalise_append_a_snapshot_the_csv_reads(self, client):
        import csv
        import io

        from services.challenge_service import generate_scores_csv

        self._finalize(client, f"/api/challenges/{self.challenge.id}/finalize")
        res = client.post(
            f"/api/challenges/{self.challenge.id}/manual-points",
            json={
                "user_id": str(self.alice.id),
                "points": {str(self.task.id): 40},
                "reason": "Appeal upheld",
            },
            headers=self.headers,
        )
        assert res.status_code == 200, res.get_json()
        first, latest = self._snapshots()
        assert first.payload[0]["user_id"] == str(self.bob.id)
        assert latest.payload[0]["user_id"] == str(self.alice.id)
        rows = list(csv.reader(io.StringIO(generate_scores_csv(self.challenge))))
        assert [row[0] for row in rows[1:]] == ["1", "2"]
        assert rows[1][rows[0].index("Username")] == "snap_alice"
        assert rows[1][rows[0].index("Total Points")] == "45.0000"
