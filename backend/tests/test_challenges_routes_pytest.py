"""Tests for the challenges routes."""

import json
import os
import sys
from datetime import timedelta

import pytest

from utils.dates import utcnow

os.environ["DATABASE_URL"] = "sqlite:///:memory:"

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from config import Config
from models import AuditLog, Challenge, Stage, User
from utils.auth_utils import generate_token


class TestCreateChallenge:
    @pytest.fixture(autouse=True)
    def _setup(self, db_session, redis_flush):
        self.admin = User(
            username="create_admin",
            password_hash="pbkdf2:sha256:...",
            role="admin",
            alias_id="Create-Admin-001",
        )
        db_session.add(self.admin)

        self.competitor = User(
            username="create_comp",
            password_hash="pbkdf2:sha256:...",
            role="competitor",
            alias_id="Create-Comp-001",
        )
        db_session.add(self.competitor)
        db_session.commit()

        self.admin_token = generate_token(self.admin.id, self.admin.role)
        self.competitor_token = generate_token(self.competitor.id, self.competitor.role)

    def _auth(self, token):
        return {"Authorization": f"Bearer {token}"}

    def _valid_payload(self):
        return {
            "title": "Test Challenge",
            "description": "A test challenge",
            "start_time": (utcnow() + timedelta(hours=1)).isoformat(),
            "end_time": (utcnow() + timedelta(hours=24)).isoformat(),
            "max_eval_requests": 10,
            "time_limit_sec": 300,
            "double_blind": True,
            "timezone": "UTC",
        }

    def test_create_challenge_success(self, client):
        payload = self._valid_payload()
        res = client.post(
            "/api/challenges",
            data=json.dumps(payload),
            content_type="application/json",
            headers=self._auth(self.admin_token),
        )
        assert res.status_code == 201
        data = res.get_json()
        assert data["title"] == "Test Challenge"
        assert data["description"] == "A test challenge"
        assert data["max_eval_requests"] == 10
        assert data["time_limit_sec"] == 300
        # Memory and GPU come from each stage's compute, not the competition
        assert "ram_limit_mb" not in data and "gpu_required" not in data
        assert data["double_blind"] is True
        assert data["timezone"] == "UTC"
        assert "id" in data

    def test_create_challenge_missing_title(self, client):
        payload = self._valid_payload()
        payload.pop("title")
        res = client.post(
            "/api/challenges",
            data=json.dumps(payload),
            content_type="application/json",
            headers=self._auth(self.admin_token),
        )
        assert res.status_code == 422
        assert res.get_json()["code"] == "ERR_VALIDATION"

    def test_create_challenge_missing_dates(self, client):
        payload = self._valid_payload()
        payload.pop("start_time")
        res = client.post(
            "/api/challenges",
            data=json.dumps(payload),
            content_type="application/json",
            headers=self._auth(self.admin_token),
        )
        assert res.status_code == 422
        assert res.get_json()["code"] == "ERR_VALIDATION"

    def test_create_challenge_end_before_start(self, client):
        payload = self._valid_payload()
        payload["start_time"] = (utcnow() + timedelta(hours=24)).isoformat()
        payload["end_time"] = (utcnow() + timedelta(hours=1)).isoformat()
        res = client.post(
            "/api/challenges",
            data=json.dumps(payload),
            content_type="application/json",
            headers=self._auth(self.admin_token),
        )
        assert res.status_code == 422
        assert res.get_json()["code"] == "ERR_INVALID_DATE_RANGE"

    def test_create_challenge_invalid_limits(self, client):
        payload = self._valid_payload()
        payload["max_eval_requests"] = 0
        res = client.post(
            "/api/challenges",
            data=json.dumps(payload),
            content_type="application/json",
            headers=self._auth(self.admin_token),
        )
        assert res.status_code == 422
        assert res.get_json()["code"] == "ERR_VALIDATION"

    def test_create_challenge_competitor_forbidden(self, client):
        payload = self._valid_payload()
        res = client.post(
            "/api/challenges",
            data=json.dumps(payload),
            content_type="application/json",
            headers=self._auth(self.competitor_token),
        )
        assert res.status_code == 403
        assert "requires role" in res.get_json()["error"].lower()


class TestUpdateChallenge:
    @pytest.fixture(autouse=True)
    def _setup(self, db_session, redis_flush):
        self.admin = User(
            username="upd_admin",
            password_hash="pbkdf2:sha256:...",
            role="admin",
            alias_id="Upd-Admin-001",
        )
        db_session.add(self.admin)

        self.competitor = User(
            username="upd_comp",
            password_hash="pbkdf2:sha256:...",
            role="competitor",
            alias_id="Upd-Comp-001",
        )
        db_session.add(self.competitor)

        self.challenge = Challenge(
            title="Original Title",
            description="Original description",
            max_eval_requests=5,
            time_limit_sec=300,
            start_time=utcnow() + timedelta(hours=1),
            end_time=utcnow() + timedelta(hours=24),
            double_blind=True,
            timezone="UTC",
        )
        db_session.add(self.challenge)
        db_session.commit()

        self.admin_token = generate_token(self.admin.id, self.admin.role)
        self.competitor_token = generate_token(self.competitor.id, self.competitor.role)

    def _auth(self, token):
        return {"Authorization": f"Bearer {token}"}

    def test_update_challenge_title(self, client):
        res = client.put(
            f"/api/challenges/{self.challenge.id}",
            data=json.dumps({"title": "Updated Title"}),
            content_type="application/json",
            headers=self._auth(self.admin_token),
        )
        assert res.status_code == 200
        assert res.get_json()["title"] == "Updated Title"

    def test_update_challenge_description(self, client):
        res = client.put(
            f"/api/challenges/{self.challenge.id}",
            data=json.dumps({"description": "New description"}),
            content_type="application/json",
            headers=self._auth(self.admin_token),
        )
        assert res.status_code == 200
        assert res.get_json()["description"] == "New description"

    def test_update_challenge_max_eval_requests(self, client):
        res = client.put(
            f"/api/challenges/{self.challenge.id}",
            data=json.dumps({"max_eval_requests": 20}),
            content_type="application/json",
            headers=self._auth(self.admin_token),
        )
        assert res.status_code == 200
        assert res.get_json()["max_eval_requests"] == 20

    def test_update_challenge_invalid_max_eval_requests(self, client):
        res = client.put(
            f"/api/challenges/{self.challenge.id}",
            data=json.dumps({"max_eval_requests": 0}),
            content_type="application/json",
            headers=self._auth(self.admin_token),
        )
        assert res.status_code == 422
        assert res.get_json()["code"] == "ERR_VALIDATION"

    def test_update_challenge_invalid_time_limit(self, client):
        res = client.put(
            f"/api/challenges/{self.challenge.id}",
            data=json.dumps({"time_limit_sec": 0}),
            content_type="application/json",
            headers=self._auth(self.admin_token),
        )
        assert res.status_code == 422
        assert res.get_json()["code"] == "ERR_VALIDATION"

    def test_update_challenge_dates_invalid_order(self, client):
        res = client.put(
            f"/api/challenges/{self.challenge.id}",
            data=json.dumps(
                {
                    "start_time": (utcnow() + timedelta(hours=10)).isoformat(),
                    "end_time": (utcnow() + timedelta(hours=5)).isoformat(),
                }
            ),
            content_type="application/json",
            headers=self._auth(self.admin_token),
        )
        assert res.status_code == 422
        assert res.get_json()["code"] == "ERR_INVALID_DATE_RANGE"

    def test_update_challenge_is_frozen_and_double_blind(self, client):
        res = client.put(
            f"/api/challenges/{self.challenge.id}",
            data=json.dumps({"is_frozen": True, "double_blind": False}),
            content_type="application/json",
            headers=self._auth(self.admin_token),
        )
        assert res.status_code == 200
        data = res.get_json()
        assert data["is_frozen"] is True
        assert data["double_blind"] is False

    def test_update_challenge_competitor_forbidden(self, client):
        res = client.put(
            f"/api/challenges/{self.challenge.id}",
            data=json.dumps({"title": "Hacked"}),
            content_type="application/json",
            headers=self._auth(self.competitor_token),
        )
        assert res.status_code == 403

    def test_update_challenge_not_found(self, client):
        res = client.put(
            "/api/challenges/99999",
            data=json.dumps({"title": "Nope"}),
            content_type="application/json",
            headers=self._auth(self.admin_token),
        )
        assert res.status_code == 404


class TestArchiveChallenge:
    @pytest.fixture(autouse=True)
    def _setup(self, db_session, redis_flush):
        self.admin = User(
            username="arch_admin",
            password_hash="pbkdf2:sha256:...",
            role="admin",
            alias_id="Arch-Admin-001",
        )
        db_session.add(self.admin)

        self.competitor = User(
            username="arch_comp",
            password_hash="pbkdf2:sha256:...",
            role="competitor",
            alias_id="Arch-Comp-001",
        )
        db_session.add(self.competitor)

        self.challenge = Challenge(
            title="Archivable Challenge",
            description="To be archived",
            is_archived=False,
            start_time=utcnow() + timedelta(hours=1),
            end_time=utcnow() + timedelta(hours=24),
        )
        db_session.add(self.challenge)
        db_session.commit()

        self.admin_token = generate_token(self.admin.id, self.admin.role)
        self.competitor_token = generate_token(self.competitor.id, self.competitor.role)

    def _auth(self, token):
        return {"Authorization": f"Bearer {token}"}

    def test_archive_challenge_toggle_on(self, client):
        assert self.challenge.is_archived is False
        res = client.post(
            f"/api/challenges/{self.challenge.id}/archive",
            headers=self._auth(self.admin_token),
        )
        assert res.status_code == 200
        data = res.get_json()
        assert "archived" in data["message"].lower()
        assert data["challenge"]["is_archived"] is True

    def test_archive_challenge_toggle_off(self, client, db_session):
        self.challenge.is_archived = True
        db_session.commit()
        res = client.post(
            f"/api/challenges/{self.challenge.id}/archive",
            headers=self._auth(self.admin_token),
        )
        assert res.status_code == 200
        data = res.get_json()
        assert "restored" in data["message"].lower()
        assert data["challenge"]["is_archived"] is False

    def test_archive_challenge_competitor_forbidden(self, client):
        res = client.post(
            f"/api/challenges/{self.challenge.id}/archive",
            headers=self._auth(self.competitor_token),
        )
        assert res.status_code == 403

    def test_archive_challenge_not_found(self, client):
        res = client.post("/api/challenges/99999/archive", headers=self._auth(self.admin_token))
        assert res.status_code == 404


class TestDeleteStage:
    @pytest.fixture(autouse=True)
    def _setup(self, db_session, redis_flush):
        self.admin = User(
            username="stage_del_admin",
            password_hash="pbkdf2:sha256:...",
            role="admin",
            alias_id="Stage-Del-Admin",
        )
        db_session.add(self.admin)

        self.competitor = User(
            username="stage_del_comp",
            password_hash="pbkdf2:sha256:...",
            role="competitor",
            alias_id="Stage-Del-Comp",
        )
        db_session.add(self.competitor)

        self.challenge = Challenge(
            title="Stage Delete Challenge",
            description="Has stages",
            start_time=utcnow() + timedelta(hours=1),
            end_time=utcnow() + timedelta(hours=24),
        )
        db_session.add(self.challenge)
        db_session.commit()

        self.stage = Stage(
            challenge_id=self.challenge.id,
            stage_number=1,
            title="Stage To Delete",
            start_time=utcnow() + timedelta(hours=2),
            end_time=utcnow() + timedelta(hours=20),
        )
        db_session.add(self.stage)
        db_session.commit()

        self.admin_token = generate_token(self.admin.id, self.admin.role)
        self.competitor_token = generate_token(self.competitor.id, self.competitor.role)

    def _auth(self, token):
        return {"Authorization": f"Bearer {token}"}

    def test_delete_stage_success(self, client, db_session):
        stage_id = self.stage.id
        res = client.delete(
            f"/api/challenges/{self.challenge.id}/stages/{stage_id}",
            headers=self._auth(self.admin_token),
        )
        assert res.status_code == 200
        assert "deleted" in res.get_json()["message"].lower()

        db_session.close()
        deleted = db_session.get(Stage, stage_id)
        assert deleted is None

    def test_delete_stage_competitor_forbidden(self, client):
        res = client.delete(
            f"/api/challenges/{self.challenge.id}/stages/{self.stage.id}",
            headers=self._auth(self.competitor_token),
        )
        assert res.status_code == 403

    def test_delete_stage_not_found(self, client):
        res = client.delete(
            f"/api/challenges/{self.challenge.id}/stages/99999",
            headers=self._auth(self.admin_token),
        )
        assert res.status_code == 404

    def test_delete_stage_challenge_not_found(self, client):
        res = client.delete("/api/challenges/99999/stages/1", headers=self._auth(self.admin_token))
        assert res.status_code == 404


class TestListChallenges:
    @pytest.fixture(autouse=True)
    def _setup(self, db_session, redis_flush):
        self.admin = User(
            username="list_admin",
            password_hash="pbkdf2:sha256:...",
            role="admin",
            alias_id="List-Admin",
        )
        db_session.add(self.admin)

        self.competitor = User(
            username="list_comp",
            password_hash="pbkdf2:sha256:...",
            role="competitor",
            alias_id="List-Comp",
        )
        db_session.add(self.competitor)

        self.challenge1 = Challenge(
            title="Challenge Alpha",
            description="First challenge",
            start_time=utcnow() + timedelta(hours=1),
            end_time=utcnow() + timedelta(hours=24),
        )
        db_session.add(self.challenge1)

        self.challenge2 = Challenge(
            title="Challenge Beta",
            description="Second challenge",
            start_time=utcnow() + timedelta(hours=2),
            end_time=utcnow() + timedelta(hours=48),
        )
        db_session.add(self.challenge2)
        db_session.commit()

        self.admin_token = generate_token(self.admin.id, self.admin.role)
        self.competitor_token = generate_token(self.competitor.id, self.competitor.role)

    def _auth(self, token):
        return {"Authorization": f"Bearer {token}"}

    def test_list_challenges_admin_non_paginated(self, client):
        res = client.get("/api/challenges", headers=self._auth(self.admin_token))
        assert res.status_code == 200
        data = res.get_json()
        assert "items" in data
        assert len(data["items"]) >= 2
        titles = [c["title"] for c in data["items"]]
        assert "Challenge Alpha" in titles
        assert "Challenge Beta" in titles

    def test_list_challenges_admin_paginated(self, client):
        res = client.get("/api/challenges?page=1&per_page=1", headers=self._auth(self.admin_token))
        assert res.status_code == 200
        data = res.get_json()
        assert "items" in data
        assert "total" in data
        assert "page" in data
        assert "pages" in data
        assert len(data["items"]) == 1
        assert data["page"] == 1
        assert data["total"] == 2

    def test_list_challenges_competitor_not_registered(self, client):
        res = client.get("/api/challenges", headers=self._auth(self.competitor_token))
        assert res.status_code == 200
        assert res.get_json() == {"items": [], "total": 0, "page": 1, "pages": 0}


class TestStageBoundariesValidation:
    @pytest.fixture(autouse=True)
    def _setup(self, db_session, redis_flush):
        self.admin = User(
            username="boundary_admin",
            password_hash="pbkdf2:sha256:...",
            role="admin",
            alias_id="Boundary-Admin-001",
        )
        db_session.add(self.admin)

        self.challenge = Challenge(
            title="Boundary Challenge",
            description="Challenge timeframe bounds",
            start_time=utcnow() + timedelta(hours=1),
            end_time=utcnow() + timedelta(hours=24),
            timezone="UTC",
        )
        db_session.add(self.challenge)
        db_session.commit()
        self.admin_token = generate_token(self.admin.id, self.admin.role)

    def _auth(self, token):
        return {"Authorization": f"Bearer {token}"}

    def test_create_stage_outside_competition_bounds(self, client):
        # Stage starts before challenge start time
        payload = {
            "title": "Early Stage",
            "start_time": (utcnow()).isoformat() + "Z",
            "end_time": (utcnow() + timedelta(hours=5)).isoformat() + "Z",
        }
        res = client.post(
            f"/api/challenges/{self.challenge.id}/stages",
            data=json.dumps(payload),
            content_type="application/json",
            headers=self._auth(self.admin_token),
        )
        assert res.status_code == 400
        assert "ERR_STAGE_OUT_OF_COMPETITION_BOUNDS" in res.get_json()["code"]

        # Stage ends after challenge end time
        payload = {
            "title": "Late Stage",
            "start_time": (utcnow() + timedelta(hours=2)).isoformat() + "Z",
            "end_time": (utcnow() + timedelta(hours=26)).isoformat() + "Z",
        }
        res = client.post(
            f"/api/challenges/{self.challenge.id}/stages",
            data=json.dumps(payload),
            content_type="application/json",
            headers=self._auth(self.admin_token),
        )
        assert res.status_code == 400
        assert "ERR_STAGE_OUT_OF_COMPETITION_BOUNDS" in res.get_json()["code"]

    def test_create_stage_end_before_start(self, client):
        payload = {
            "title": "Backward Stage",
            "start_time": (utcnow() + timedelta(hours=5)).isoformat() + "Z",
            "end_time": (utcnow() + timedelta(hours=4)).isoformat() + "Z",
        }
        res = client.post(
            f"/api/challenges/{self.challenge.id}/stages",
            data=json.dumps(payload),
            content_type="application/json",
            headers=self._auth(self.admin_token),
        )
        assert res.status_code == 422
        assert res.get_json()["code"] == "ERR_INVALID_DATE_RANGE"


class TestDeleteChallenge:
    @pytest.fixture(autouse=True)
    def setup(self, db_session, tokens):
        self.db = db_session
        self.admin_token = tokens.admin

        from datetime import timedelta

        from models import Challenge, User
        from utils.auth_utils import generate_token

        jury = User(
            username="jury_tok_del",
            email="jury_tok_del@example.com",
            password_hash="hash",
            role="jury",
        )
        self.db.add(jury)
        self.db.flush()
        self.jury_token = generate_token(jury.id, "jury")

        self.challenge = Challenge(
            title="Challenge To Delete",
            description="Test deleting challenge cascade",
            start_time=utcnow() - timedelta(days=1),
            end_time=utcnow() + timedelta(days=1),
        )
        self.db.add(self.challenge)
        self.db.flush()

    def _auth(self, token):
        return {"Authorization": f"Bearer {token}"}

    def test_delete_challenge_success(self, client):
        from models import Challenge, JuryChallenge, Stage, Submission, Task, User

        # Create a stage, task, competitor, jury, and submission
        stage = Stage(
            challenge_id=self.challenge.id,
            stage_number=1,
            title="Stage 1",
            start_time=self.challenge.start_time,
            end_time=self.challenge.end_time,
        )
        self.db.add(stage)
        self.db.flush()

        task = Task(
            challenge_id=self.challenge.id,
            title="Task 1",
            stage_id=stage.id,
        )
        self.db.add(task)
        self.db.flush()

        competitor = User(
            username="competitor_del",
            email="competitor_del@example.com",
            password_hash="hash",
            role="competitor",
            challenge_id=self.challenge.id,
        )
        self.db.add(competitor)
        self.db.flush()

        submission = Submission(
            user_id=competitor.id,
            challenge_id=self.challenge.id,
            task_id=task.id,
            status="completed",
        )
        self.db.add(submission)
        self.db.flush()

        # Create two jury users: one only assigned to this challenge, one assigned to another too
        other_challenge = Challenge(
            title="Other Challenge",
            start_time=self.challenge.start_time,
            end_time=self.challenge.end_time,
        )
        self.db.add(other_challenge)
        self.db.flush()

        jury_only = User(
            username="jury_only",
            email="jury_only@example.com",
            password_hash="hash",
            role="jury",
        )
        jury_shared = User(
            username="jury_shared",
            email="jury_shared@example.com",
            password_hash="hash",
            role="jury",
        )
        self.db.add_all([jury_only, jury_shared])
        self.db.flush()
        self.db.add_all(
            [
                JuryChallenge(jury_id=jury_only.id, challenge_id=self.challenge.id),
                JuryChallenge(jury_id=jury_shared.id, challenge_id=self.challenge.id),
                JuryChallenge(jury_id=jury_shared.id, challenge_id=other_challenge.id),
            ]
        )
        self.db.commit()

        # Store IDs before deletion
        challenge_id = self.challenge.id
        stage_id = stage.id
        task_id = task.id
        submission_id = submission.id
        competitor_id = competitor.id
        jury_only_id = jury_only.id
        jury_shared_id = jury_shared.id

        # Call delete endpoint
        url = f"/api/challenges/{challenge_id}"
        res = client.delete(url, headers=self._auth(self.admin_token))
        assert res.status_code == 200

        # Verify challenge is deleted
        assert self.db.get(Challenge, challenge_id) is None

        # Verify cascade deletes
        assert self.db.get(Stage, stage_id) is None
        assert self.db.get(Task, task_id) is None
        assert self.db.get(Submission, submission_id) is None
        assert self.db.get(User, competitor_id) is None

        # Verify jury users cleanup
        assert self.db.get(User, jury_only_id) is None  # Deleted because no other assignments
        assert self.db.get(User, jury_shared_id) is not None  # Kept because has other assignment


class TestChallengeTimezoneValidation:
    """IANA timezone validation on challenge create/update."""

    @pytest.fixture(autouse=True)
    def _setup(self, db_session, redis_flush):
        self.admin = User(
            username="tz_admin",
            password_hash="pbkdf2:sha256:...",
            role="admin",
            alias_id="Tz-Admin-001",
        )
        db_session.add(self.admin)

        self.challenge = Challenge(
            title="Timezone Challenge",
            description="Timezone validation",
            start_time=utcnow() + timedelta(hours=1),
            end_time=utcnow() + timedelta(hours=24),
            timezone="UTC",
        )
        db_session.add(self.challenge)
        db_session.commit()
        self.admin_token = generate_token(self.admin.id, self.admin.role)

    def _auth(self):
        return {"Authorization": f"Bearer {self.admin_token}"}

    def _payload(self, **overrides):
        payload = {
            "title": "Timezone Test",
            "start_time": (utcnow() + timedelta(hours=1)).isoformat(),
            "end_time": (utcnow() + timedelta(hours=24)).isoformat(),
            "timezone": "UTC",
        }
        payload.update(overrides)
        return payload

    @pytest.mark.parametrize("timezone", ["Not/AZone", "UTC+2", "", "Europe/Atlantis"])
    def test_create_rejects_invalid_timezone(self, client, timezone):
        res = client.post(
            "/api/challenges",
            data=json.dumps(self._payload(timezone=timezone)),
            content_type="application/json",
            headers=self._auth(),
        )
        assert res.status_code == 422
        assert res.get_json()["code"] == "ERR_INVALID_TIMEZONE"

    def test_create_accepts_valid_iana_timezone(self, client):
        res = client.post(
            "/api/challenges",
            data=json.dumps(self._payload(timezone="Europe/Sofia")),
            content_type="application/json",
            headers=self._auth(),
        )
        assert res.status_code == 201
        assert res.get_json()["timezone"] == "Europe/Sofia"

    def test_update_rejects_invalid_timezone(self, client):
        res = client.put(
            f"/api/challenges/{self.challenge.id}",
            data=json.dumps({"timezone": "Not/AZone"}),
            content_type="application/json",
            headers=self._auth(),
        )
        assert res.status_code == 422
        assert res.get_json()["code"] == "ERR_INVALID_TIMEZONE"

    def test_update_rejects_explicit_null_timezone(self, client):
        res = client.put(
            f"/api/challenges/{self.challenge.id}",
            data=json.dumps({"timezone": None}),
            content_type="application/json",
            headers=self._auth(),
        )
        assert res.status_code == 422
        assert res.get_json()["code"] == "ERR_INVALID_TIMEZONE"

    def test_invalid_timezone_does_not_mutate_the_challenge(self, client, db_session):
        original = self.challenge.timezone
        client.put(
            f"/api/challenges/{self.challenge.id}",
            data=json.dumps({"title": "Renamed", "timezone": "Not/AZone"}),
            content_type="application/json",
            headers=self._auth(),
        )
        db_session.expire_all()
        refreshed = db_session.get(Challenge, self.challenge.id)
        assert refreshed.timezone == original
        assert refreshed.title == "Timezone Challenge"


class TestValidateBeforeMutate:
    """Rejected date updates must leave the persisted row untouched."""

    @pytest.fixture(autouse=True)
    def _setup(self, db_session, redis_flush):
        self.admin = User(
            username="vbm_admin",
            password_hash="pbkdf2:sha256:...",
            role="admin",
            alias_id="Vbm-Admin-001",
        )
        db_session.add(self.admin)

        self.start = utcnow() + timedelta(hours=1)
        self.end = utcnow() + timedelta(hours=24)
        self.challenge = Challenge(
            title="Mutate Challenge",
            description="Validate before mutate",
            start_time=self.start,
            end_time=self.end,
            timezone="UTC",
        )
        db_session.add(self.challenge)
        db_session.commit()

        self.stage = Stage(
            challenge_id=self.challenge.id,
            stage_number=1,
            title="Stage 1",
            start_time=self.start + timedelta(hours=1),
            end_time=self.start + timedelta(hours=5),
        )
        db_session.add(self.stage)
        db_session.commit()
        self.admin_token = generate_token(self.admin.id, self.admin.role)

    def _auth(self):
        return {"Authorization": f"Bearer {self.admin_token}"}

    def _put_stage(self, client, body):
        return client.put(
            f"/api/challenges/{self.challenge.id}/stages/{self.stage.id}",
            data=json.dumps(body),
            content_type="application/json",
            headers=self._auth(),
        )

    def test_stage_end_before_start_is_rejected(self, client):
        res = self._put_stage(
            client,
            {"end_time": (self.stage.start_time - timedelta(hours=1)).isoformat() + "Z"},
        )
        assert res.status_code == 400
        assert res.get_json()["code"] == "ERR_INVALID_DATE_RANGE"

    def test_rejected_stage_update_leaves_row_unchanged(self, client, db_session):
        original_title = self.stage.title
        original_end = self.stage.end_time
        res = self._put_stage(
            client,
            {
                "title": "Should Not Persist",
                "end_time": (self.stage.start_time - timedelta(hours=1)).isoformat() + "Z",
            },
        )
        assert res.status_code == 400

        db_session.expire_all()
        refreshed = db_session.get(Stage, self.stage.id)
        assert refreshed.title == original_title
        assert refreshed.end_time == original_end

    def test_stage_null_start_time_is_rejected(self, client):
        res = self._put_stage(client, {"start_time": None})
        assert res.status_code == 400
        assert res.get_json()["code"] == "ERR_DATETIME_REQUIRED"

    def test_rejected_challenge_update_leaves_row_unchanged(self, client, db_session):
        res = client.put(
            f"/api/challenges/{self.challenge.id}",
            data=json.dumps(
                {
                    "title": "Should Not Persist",
                    "end_time": (self.start - timedelta(hours=1)).isoformat(),
                }
            ),
            content_type="application/json",
            headers=self._auth(),
        )
        assert res.status_code == 400

        db_session.expire_all()
        refreshed = db_session.get(Challenge, self.challenge.id)
        assert refreshed.title == "Mutate Challenge"
        assert refreshed.end_time == self.end


class TestCompetitorViewIsNeverCached:
    """Tasks must appear the moment a challenge or stage starts (2.15 item 4)."""

    @pytest.fixture(autouse=True)
    def _setup(self, db_session, redis_flush):
        from models import Task

        now = utcnow()
        self.db_session = db_session
        self.challenge = Challenge(
            title="Start time",
            description="Visibility",
            max_eval_requests=5,
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=5),
        )
        db_session.add(self.challenge)
        db_session.flush()
        self.stage = Stage(
            challenge_id=self.challenge.id,
            title="Stage 2",
            start_time=now + timedelta(minutes=5),
            end_time=now + timedelta(hours=4),
        )
        db_session.add(self.stage)
        db_session.flush()
        self.task = Task(title="Stage task", challenge_id=self.challenge.id, stage_id=self.stage.id)
        db_session.add(self.task)
        self.competitor = User(
            username="start_comp",
            password_hash="pbkdf2:sha256:...",
            role="competitor",
            alias_id="Start-Comp-001",
            challenge_id=self.challenge.id,
        )
        db_session.add(self.competitor)
        db_session.commit()
        self.headers = {
            "Authorization": f"Bearer {generate_token(self.competitor.id, 'competitor')}"
        }

    def _start_stage_now(self):
        self.stage.start_time = utcnow() - timedelta(seconds=1)
        self.db_session.commit()

    def _task_ids(self, challenge_dict):
        return [t["id"] for t in challenge_dict["tasks"]]

    def test_list_view_shows_tasks_right_after_the_stage_starts(self, client):
        before = client.get("/api/challenges", headers=self.headers).get_json()
        assert self._task_ids(before["items"][0]) == []

        self._start_stage_now()

        after = client.get("/api/challenges", headers=self.headers).get_json()
        assert self._task_ids(after["items"][0]) == [str(self.task.id)]

    def test_detail_view_shows_tasks_right_after_the_stage_starts(self, client):
        path = f"/api/challenges/{self.challenge.id}"
        assert self._task_ids(client.get(path, headers=self.headers).get_json()) == []

        self._start_stage_now()

        assert self._task_ids(client.get(path, headers=self.headers).get_json()) == [
            str(self.task.id)
        ]

    def test_competitor_view_is_not_written_to_the_cache(self, client):
        from utils.cache_utils import get_cached

        client.get(f"/api/challenges/{self.challenge.id}", headers=self.headers)
        client.get("/api/challenges", headers=self.headers)
        assert get_cached(f"challenge:{self.challenge.id}:competitor") is None


class TestTaskOrder:
    """Every view lists a challenge's tasks in creation order, as the leaderboard does."""

    def test_detail_lists_tasks_by_id_not_by_insertion(
        self, client, db_session, tokens, auth_headers, sample_challenge
    ):
        from models import Task
        from models.base import uuid7

        older_id, newer_id = uuid7(), uuid7()
        # Insert the newer task first, so insertion order and creation order differ
        for task_id, title in ((newer_id, "Created second"), (older_id, "Created first")):
            db_session.add(
                Task(
                    id=task_id,
                    title=title,
                    challenge_id=sample_challenge.id,
                    time_limit_sec=300,
                    max_submissions_per_period=10,
                )
            )
        db_session.commit()

        res = client.get(
            f"/api/challenges/{sample_challenge.id}", headers=auth_headers(tokens.admin)
        )
        assert res.status_code == 200
        titles = [t["title"] for t in res.get_json()["tasks"]]
        assert titles == ["Created first", "Created second"]


# ── Times after the start ──


@pytest.fixture
def started_stage(db_session, sample_challenge):
    stage = Stage(
        title="Round 1",
        challenge_id=sample_challenge.id,
        stage_number=1,
        start_time=utcnow() - timedelta(minutes=30),
        end_time=utcnow() + timedelta(minutes=60),
    )
    db_session.add(stage)
    db_session.commit()
    return stage


def _extend(client, headers, url, end, reason="power cut in room 2"):
    body = {"end_time": end.isoformat(), "reason": reason}
    return client.post(f"{url}/extension", json=body, headers=headers)


def test_a_started_competition_keeps_its_times_and_extends_without_workspaces(
    client, db_session, sample_challenge, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    url = f"/api/challenges/{sample_challenge.id}"
    end = sample_challenge.end_time
    moved = client.put(
        url, json={"end_time": (end + timedelta(hours=1)).isoformat()}, headers=admin
    )
    assert (moved.status_code, moved.get_json()["code"]) == (409, "ERR_TIMES_LOCKED")
    earlier = _extend(client, admin, url, end - timedelta(minutes=5)).get_json()
    assert (earlier["code"], earlier["field"]) == ("ERR_INVALID_DATE_RANGE", "end_time")
    extended = _extend(client, admin, url, end + timedelta(hours=1))
    assert extended.status_code == 200, extended.get_json()
    assert db_session.get(Challenge, sample_challenge.id).end_time == end + timedelta(hours=1)
    entry = AuditLog.query.filter_by(action_type="extend").one()
    assert (entry.target_type, entry.reason) == ("challenge", "power cut in room 2")


def test_a_stage_extends_within_the_competition_and_the_competition_end_first(
    client, db_session, sample_challenge, started_stage, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    competition = f"/api/challenges/{sample_challenge.id}"
    url = f"{competition}/stages/{started_stage.id}"
    beyond = sample_challenge.end_time + timedelta(minutes=30)
    refused = _extend(client, admin, url, beyond).get_json()
    assert (refused["code"], refused["field"]) == (
        "ERR_STAGE_OUT_OF_COMPETITION_BOUNDS",
        "end_time",
    )
    assert _extend(client, admin, competition, beyond).status_code == 200
    extended = _extend(client, admin, url, beyond)
    assert extended.status_code == 200, extended.get_json()
    assert db_session.get(Stage, started_stage.id).end_time == beyond
    entry = AuditLog.query.filter_by(action_type="extend", target_type="stage").one()
    assert str(entry.target_id) == str(started_stage.id)


def test_an_extension_after_the_end_and_grace_is_too_late(
    client, db_session, sample_challenge, started_stage, tokens, auth_headers
):
    grace = timedelta(seconds=Config.DEADLINE_GRACE_PERIOD_SECONDS)
    started_stage.end_time = utcnow() - grace - timedelta(minutes=1)
    db_session.commit()
    url = f"/api/challenges/{sample_challenge.id}/stages/{started_stage.id}"
    late = _extend(client, auth_headers(tokens.admin), url, utcnow() + timedelta(minutes=10))
    assert (late.status_code, late.get_json()["code"]) == (409, "ERR_EXTENSION_TOO_LATE")


def test_a_stage_moves_and_goes_freely_until_its_start(
    client, db_session, sample_challenge, started_stage, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    url = f"/api/challenges/{sample_challenge.id}/stages/{started_stage.id}"
    refused = client.delete(url, headers=admin)
    assert (refused.status_code, refused.get_json()["code"]) == (409, "ERR_STAGE_LOCKED")
    started_stage.start_time = utcnow() + timedelta(minutes=10)
    db_session.commit()
    later = {"start_time": (utcnow() + timedelta(minutes=20)).isoformat()}
    assert client.put(url, json=later, headers=admin).status_code == 200
    assert client.delete(url, headers=admin).status_code == 200


def test_a_started_test_stage_keeps_its_times(
    client, db_session, sample_challenge, tokens, auth_headers
):
    start = sample_challenge.start_time
    db_session.add(
        Stage(
            title="Test Stage",
            challenge_id=sample_challenge.id,
            stage_number=0,
            start_time=start - timedelta(hours=3),
            end_time=start - timedelta(hours=1),
            is_test=True,
        )
    )
    db_session.commit()
    moved = client.put(
        f"/api/challenges/{sample_challenge.id}",
        json={
            "test_stage_start_time": (start - timedelta(hours=3)).isoformat(),
            "test_stage_end_time": (start - timedelta(minutes=30)).isoformat(),
        },
        headers=auth_headers(tokens.admin),
    )
    assert (moved.status_code, moved.get_json()["code"]) == (409, "ERR_TIMES_LOCKED")


def test_staff_see_which_times_are_fixed_and_competitors_do_not(
    client, db_session, sample_challenge, started_stage, tokens, auth_headers
):
    upcoming = Stage(
        title="Round 2",
        challenge_id=sample_challenge.id,
        stage_number=2,
        start_time=utcnow() + timedelta(minutes=70),
        end_time=utcnow() + timedelta(minutes=90),
    )
    db_session.add(upcoming)
    db_session.commit()
    url = f"/api/challenges/{sample_challenge.id}"
    body = client.get(url, headers=auth_headers(tokens.admin)).get_json()
    assert (body["times_locked"], body["can_extend"]) == (True, True)
    flags = {row["id"]: (row["times_locked"], row["can_extend"]) for row in body["stages"]}
    assert flags == {str(started_stage.id): (True, True), str(upcoming.id): (False, False)}
    student = client.get(url, headers=auth_headers(tokens.competitor)).get_json()
    assert student["times_locked"] is None
    assert {row["times_locked"] for row in student["stages"]} == {None}


def test_staff_get_the_new_task_public_split_from_the_server(
    client, tokens, auth_headers, sample_challenge, sample_competitor
):
    from models.task import DEFAULT_PUBLIC_EVAL_PERCENTAGE

    staff = client.get(f"/api/challenges/{sample_challenge.id}", headers=auth_headers(tokens.admin))
    assert staff.status_code == 200
    assert staff.get_json()["default_public_eval_percentage"] == DEFAULT_PUBLIC_EVAL_PERCENTAGE

    listed = client.get("/api/challenges", headers=auth_headers(tokens.competitor))
    assert listed.status_code == 200
    (seen,) = listed.get_json()["items"]
    assert seen["default_public_eval_percentage"] is None
