"""Tests for the admin routes."""

import os
import sys
from datetime import timedelta

import pytest

from utils.dates import utcnow

os.environ["DATABASE_URL"] = "sqlite:///:memory:"

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from models import Challenge, JuryChallenge, User
from utils.auth_utils import generate_token


class TestGetAvailableMetrics:
    @pytest.fixture(autouse=True)
    def _setup(self, db_session):
        self.admin = User(username="admin", password_hash="x", role="admin", alias_id="A1")
        db_session.add(self.admin)
        db_session.commit()
        self.admin_token = generate_token(self.admin.id, role="admin")

    def test_returns_available_metrics(self, client, auth_headers):
        resp = client.get("/api/admin/metrics", headers=auth_headers(self.admin_token))
        assert resp.status_code == 200
        data = resp.get_json()
        assert isinstance(data, dict)
        assert "accuracy" in data
        assert "f1" in data
        assert "bleu" in data
        assert "ssim" in data
        assert "psnr" in data

    def test_requires_authentication(self, client):
        resp = client.get("/api/admin/metrics")
        assert resp.status_code == 401
        assert resp.get_json()["code"] == "ERR_TOKEN_INVALID"

    def test_competitor_cannot_access(self, client, db_session, auth_headers):
        comp = User(username="comp1", password_hash="x", role="competitor", alias_id="C1")
        db_session.add(comp)
        db_session.commit()
        token = generate_token(comp.id, role="competitor")
        resp = client.get("/api/admin/metrics", headers=auth_headers(token))
        assert resp.status_code == 403


class TestRegisterUser:
    @pytest.fixture(autouse=True)
    def _setup(self, db_session, redis_flush):
        self.challenge = Challenge(
            title="Reg Test",
            description="Test",
            max_eval_requests=5,
            start_time=utcnow() + timedelta(hours=24),
            end_time=utcnow() + timedelta(hours=72),
            is_frozen=False,
        )
        db_session.add(self.challenge)
        self.started_challenge = Challenge(
            title="Started",
            description="Test",
            max_eval_requests=5,
            start_time=utcnow() - timedelta(hours=2),
            end_time=utcnow() + timedelta(hours=24),
            is_frozen=False,
        )
        db_session.add(self.started_challenge)
        self.admin = User(username="admin1", password_hash="x", role="admin", alias_id="A1")
        db_session.add(self.admin)
        self.jury = User(username="jury1", password_hash="x", role="jury", alias_id="J1")
        db_session.add(self.jury)
        self.existing = User(
            username="existing_user",
            password_hash="x",
            role="competitor",
            alias_id="EX1",
            challenge_id=self.challenge.id,
        )
        db_session.add(self.existing)
        db_session.flush()
        db_session.add(JuryChallenge(jury_id=self.jury.id, challenge_id=self.started_challenge.id))
        db_session.commit()
        self.admin_token = generate_token(self.admin.id, role="admin")
        self.jury_token = generate_token(self.jury.id, role="jury")

    def _auth(self, token):
        return {"Authorization": f"Bearer {token}"}

    def test_register_competitor_success(self, client):
        resp = client.post(
            "/api/admin/register-user",
            json={
                "name": "John",
                "surname": "Doe",
                "middle_name": "James",
                "birth_date": "2008-01-01",
                "grade": "10",
                "school": "Test HS",
                "city": "Sofia",
                "role": "competitor",
                "challenge_id": self.challenge.id,
            },
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 201
        data = resp.get_json()
        assert "generated_username" in data
        assert "generated_password" in data
        assert data["message"] == "Competitor registered successfully."

    def test_register_jury_success(self, client):
        resp = client.post(
            "/api/admin/register-user",
            json={
                "username": "newjury",
                "name": "Jane",
                "surname": "Juror",
                "role": "jury",
                "jury_challenges": [str(self.challenge.id)],
            },
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 201

    @pytest.mark.parametrize("jury_challenges", [None, [], [""]])
    def test_register_jury_requires_a_competition(self, client, jury_challenges):
        payload = {"name": "Jane", "surname": "Juror", "role": "jury"}
        if jury_challenges is not None:
            payload["jury_challenges"] = jury_challenges
        resp = client.post(
            "/api/admin/register-user", json=payload, headers=self._auth(self.admin_token)
        )
        assert resp.status_code == 422
        body = resp.get_json()
        assert body["code"] == "ERR_JURY_COMPETITION_REQUIRED"
        assert body["field"] == "jury_challenges"
        assert User.query.filter_by(role="jury").count() == 1

    def test_register_jury_with_repeated_competition(self, client):
        cid = str(self.challenge.id)
        resp = client.post(
            "/api/admin/register-user",
            json={"name": "Rep", "surname": "Eat", "role": "jury", "jury_challenges": [cid, cid]},
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 201

    @pytest.mark.parametrize(
        "unknown", ["01a1ffff-0000-7000-8000-000000000000", "not-a-competition"]
    )
    def test_register_jury_with_unknown_competition_is_refused(self, client, unknown):
        resp = client.post(
            "/api/admin/register-user",
            json={"name": "Un", "surname": "Known", "role": "jury", "jury_challenges": [unknown]},
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 400
        body = resp.get_json()
        assert body["code"] == "ERR_INVALID_CHALLENGE_ID"
        assert body["field"] == "jury_challenges"
        assert User.query.filter_by(role="jury").count() == 1

    def test_register_competitor_with_all_fields(self, client):
        resp = client.post(
            "/api/admin/register-user",
            json={
                "username": "johndoe",
                "name": "John",
                "surname": "Doe",
                "middle_name": "James",
                "birth_date": "2008-01-01",
                "email": "john@test.com",
                "role": "competitor",
                "challenge_id": self.challenge.id,
                "grade": "10",
                "school": "Test HS",
                "city": "Sofia",
                "is_anonymous": True,
            },
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 201
        data = resp.get_json()
        assert data["generated_username"] == "johndoe"

    def test_missing_role_returns_400(self, client):
        resp = client.post(
            "/api/admin/register-user",
            json={"name": "John", "surname": "Doe"},
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 422
        assert resp.get_json()["code"] == "ERR_VALIDATION"

    def test_invalid_role_returns_400(self, client):
        resp = client.post(
            "/api/admin/register-user",
            json={"name": "John", "surname": "Doe", "role": "superadmin"},
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 422
        assert resp.get_json()["code"] == "ERR_VALIDATION"

    def test_admin_role_blocked_via_api(self, client):
        resp = client.post(
            "/api/admin/register-user",
            json={"name": "Admin", "surname": "User", "role": "admin"},
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 403
        assert "CLI" in resp.get_json()["error"]

    def test_missing_name_or_surname_returns_400(self, client):
        resp = client.post(
            "/api/admin/register-user",
            json={
                "name": "John",
                "role": "competitor",
                "challenge_id": self.challenge.id,
            },
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 422
        assert resp.get_json()["code"] == "ERR_VALIDATION"

    def test_competitor_missing_challenge_id_returns_400(self, client):
        resp = client.post(
            "/api/admin/register-user",
            json={
                "name": "John",
                "surname": "Doe",
                "middle_name": "James",
                "birth_date": "2008-01-01",
                "grade": "10",
                "school": "Test HS",
                "city": "Sofia",
                "role": "competitor",
            },
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 400
        assert "challenge_id" in resp.get_json()["error"]

    def test_competitor_invalid_challenge_returns_400(self, client):
        resp = client.post(
            "/api/admin/register-user",
            json={
                "name": "John",
                "surname": "Doe",
                "middle_name": "James",
                "birth_date": "2008-01-01",
                "grade": "10",
                "school": "Test HS",
                "city": "Sofia",
                "role": "competitor",
                "challenge_id": "99999",
            },
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 400
        assert "Invalid challenge_id" in resp.get_json()["error"]

    def test_jury_cannot_register_after_challenge_started(self, client):
        resp = client.post(
            "/api/admin/register-user",
            json={
                "name": "John",
                "surname": "Doe",
                "middle_name": "James",
                "birth_date": "2008-01-01",
                "grade": "10",
                "school": "Test HS",
                "city": "Sofia",
                "role": "competitor",
                "challenge_id": self.started_challenge.id,
            },
            headers=self._auth(self.jury_token),
        )
        assert resp.status_code == 403
        assert "Jury members" in resp.get_json()["error"]

    def test_admin_can_register_after_challenge_started(self, client):
        resp = client.post(
            "/api/admin/register-user",
            json={
                "name": "John",
                "surname": "Doe",
                "middle_name": "James",
                "birth_date": "2008-01-01",
                "grade": "10",
                "school": "Test HS",
                "city": "Sofia",
                "role": "competitor",
                "challenge_id": self.started_challenge.id,
            },
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 201

    def test_duplicate_username_returns_400(self, client):
        resp = client.post(
            "/api/admin/register-user",
            json={
                "username": "existing_user",
                "name": "John",
                "surname": "Doe",
                "middle_name": "James",
                "birth_date": "2008-01-01",
                "grade": "10",
                "school": "Test HS",
                "city": "Sofia",
                "role": "competitor",
                "challenge_id": self.challenge.id,
            },
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 400
        assert "already exists" in resp.get_json()["error"]

    def test_unauthorized_access_returns_401(self, client):
        resp = client.post(
            "/api/admin/register-user",
            json={
                "name": "John",
                "surname": "Doe",
                "role": "competitor",
                "challenge_id": self.challenge.id,
            },
        )
        assert resp.status_code == 401
        assert resp.get_json()["code"] == "ERR_TOKEN_INVALID"

    def test_random_password_generated_when_omitted(self, client):
        resp = client.post(
            "/api/admin/register-user",
            json={
                "name": "Alice",
                "surname": "Smith",
                "middle_name": "Marie",
                "birth_date": "2008-05-14",
                "grade": "10",
                "school": "Test HS",
                "city": "Sofia",
                "role": "competitor",
                "challenge_id": self.challenge.id,
            },
            headers=self._auth(self.admin_token),
        )
        data = resp.get_json()
        assert len(data["generated_password"]) == 12

    def test_persists_user_in_database(self, client):
        resp = client.post(
            "/api/admin/register-user",
            json={
                "username": "persist_test",
                "name": "Persist",
                "surname": "Test",
                "role": "jury",
                "jury_challenges": [str(self.challenge.id)],
            },
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 201
        user = User.query.filter_by(username="persist_test").first()
        assert user is not None
        assert user.role == "jury"

    def test_duplicate_demographics_returns_400(self, client, db_session):
        payload = {
            "name": "Jane",
            "surname": "Doe",
            "middle_name": "Valerie",
            "birth_date": "2009-02-02",
            "grade": "10",
            "school": "Sofia Math",
            "city": "Sofia",
            "role": "competitor",
            "challenge_id": self.challenge.id,
        }
        resp1 = client.post(
            "/api/admin/register-user",
            json=payload,
            headers=self._auth(self.admin_token),
        )
        assert resp1.status_code == 201

        resp2 = client.post(
            "/api/admin/register-user",
            json=payload,
            headers=self._auth(self.admin_token),
        )
        assert resp2.status_code == 400
        assert "already registered for this competition" in resp2.get_json()["error"]
        assert resp2.get_json().get("code") == "ERR_COMPETITOR_ALREADY_REGISTERED"

        challenge2 = Challenge(
            title="AI Challenge 2",
            start_time=utcnow(),
            end_time=utcnow(),
        )
        db_session.add(challenge2)
        db_session.commit()
        payload2 = {**payload, "challenge_id": challenge2.id}
        resp3 = client.post(
            "/api/admin/register-user",
            json=payload2,
            headers=self._auth(self.admin_token),
        )
        assert resp3.status_code == 201


class TestGetUsers:
    @pytest.fixture(autouse=True)
    def _setup(self, db_session):
        self.admin = User(username="admin", password_hash="x", role="admin", alias_id="A1")
        db_session.add(self.admin)
        self.comp = User(username="comp1", password_hash="x", role="competitor", alias_id="C1")
        db_session.add(self.comp)
        db_session.commit()
        self.admin_token = generate_token(self.admin.id, role="admin")
        self.comp_token = generate_token(self.comp.id, role="competitor")

    def _auth(self, token):
        return {"Authorization": f"Bearer {token}"}

    def test_admin_can_list_users(self, client):
        resp = client.get("/api/admin/users", headers=self._auth(self.admin_token))
        assert resp.status_code == 200
        data = resp.get_json()
        assert "items" in data
        assert len(data["items"]) >= 2

    def test_competitor_cannot_list_users(self, client):
        resp = client.get("/api/admin/users", headers=self._auth(self.comp_token))
        assert resp.status_code == 403

    def test_filter_by_role(self, client):
        resp = client.get("/api/admin/users?role=admin", headers=self._auth(self.admin_token))
        data = resp.get_json()
        for u in data["items"]:
            assert u["role"] == "admin"

    def test_pagination(self, client, db_session):
        for i in range(15):
            u = User(
                username=f"user{i}",
                password_hash="x",
                role="competitor",
                alias_id=f"U{i}",
            )
            db_session.add(u)
        db_session.commit()
        resp = client.get(
            "/api/admin/users?page=1&per_page=5", headers=self._auth(self.admin_token)
        )
        data = resp.get_json()
        assert len(data["items"]) == 5
        assert data["page"] == 1


class TestCompetitorListByCompetition:
    @pytest.fixture(autouse=True)
    def _setup(self, db_session):
        start, end = utcnow() + timedelta(days=1), utcnow() + timedelta(days=2)
        self.first, self.second, self.other = (
            Challenge(title=title, start_time=start, end_time=end)
            for title in ("First", "Second", "Other")
        )
        self.admin = User(username="admin", password_hash="x", role="admin", alias_id="A1")
        self.jury = User(username="jury", password_hash="x", role="jury", alias_id="J1")
        db_session.add_all([self.first, self.second, self.other, self.admin, self.jury])
        db_session.commit()
        db_session.add_all(
            [
                JuryChallenge(jury_id=self.jury.id, challenge_id=c.id)
                for c in (self.first, self.second)
            ]
        )
        for challenge, count in ((self.first, 3), (self.second, 2), (self.other, 1)):
            for i in range(count):
                db_session.add(
                    User(
                        username=f"{challenge.title}_{i}",
                        password_hash="x",
                        role="competitor",
                        alias_id=f"{challenge.title[0]}{i}",
                        challenge_id=challenge.id,
                    )
                )
        db_session.commit()
        self.tokens = {
            "admin": generate_token(self.admin.id, role="admin"),
            "jury": generate_token(self.jury.id, role="jury"),
        }

    def _list(self, client, role, query=""):
        return client.get(
            f"/api/admin/users?role=competitor&per_page=100{query}",
            headers={"Authorization": f"Bearer {self.tokens[role]}"},
        )

    def test_the_list_is_ordered_by_what_the_viewer_is_shown(self, client, db_session):
        # Inserted out of order, with usernames and aliases sorting the opposite way
        for username, alias in (("First_z", "Fa"), ("First_a", "Fz"), ("First_m", "Fm")):
            db_session.add(
                User(
                    username=username,
                    password_hash="x",
                    role="competitor",
                    alias_id=alias,
                    challenge_id=self.first.id,
                )
            )
        db_session.commit()
        query = f"&challenge_id={self.first.id}"

        def shown(role, field):
            return [u[field] for u in self._list(client, role, query).get_json()["items"]]

        for role in ("admin", "jury"):
            assert shown(role, "username") == sorted(shown(role, "username"))
        # Once the blind competition starts the jury sees aliases, in their own order
        self.first.start_time = utcnow() - timedelta(hours=1)
        db_session.commit()
        aliases = shown("jury", "alias_id")
        assert aliases == sorted(aliases)
        assert shown("admin", "username") == sorted(shown("admin", "username"))

    def test_jury_sees_only_the_selected_competition(self, client):
        for challenge, count in ((self.first, 3), (self.second, 2)):
            resp = self._list(client, "jury", f"&challenge_id={challenge.id}")
            assert resp.status_code == 200
            data = resp.get_json()
            assert data["total"] == count
            assert {u["challenge_id"] for u in data["items"]} == {str(challenge.id)}

    def test_jury_search_stays_in_the_selected_competition(self, client):
        resp = self._list(client, "jury", f"&challenge_id={self.second.id}&search=_")
        assert resp.status_code == 200
        assert {u["username"] for u in resp.get_json()["items"]} == {"Second_0", "Second_1"}

    def test_jury_without_a_selection_sees_every_assigned_competition(self, client):
        assert self._list(client, "jury").get_json()["total"] == 5

    def test_jury_is_refused_a_competition_they_do_not_judge(self, client):
        resp = self._list(client, "jury", f"&challenge_id={self.other.id}")
        assert resp.status_code == 403
        assert resp.get_json()["code"] == "ERR_ACCESS_DENIED"

    def test_admin_filters_by_the_selected_competition(self, client):
        resp = self._list(client, "admin", f"&challenge_id={self.other.id}")
        assert resp.status_code == 200
        assert resp.get_json()["total"] == 1


class TestDeleteUser:
    @pytest.fixture(autouse=True)
    def _setup(self, db_session):
        self.admin = User(username="admin", password_hash="x", role="admin", alias_id="A1")
        db_session.add(self.admin)
        self.target = User(username="target", password_hash="x", role="competitor", alias_id="T1")
        db_session.add(self.target)
        db_session.commit()
        self.admin_token = generate_token(self.admin.id, role="admin")
        self.comp_token = generate_token(self.target.id, role="competitor")

    def _auth(self, token):
        return {"Authorization": f"Bearer {token}"}

    def test_admin_can_delete_user(self, client):
        resp = client.delete(
            f"/api/admin/users/{self.target.id}", headers=self._auth(self.admin_token)
        )
        assert resp.status_code == 200

    def test_competitor_cannot_delete_user(self, client):
        resp = client.delete(
            f"/api/admin/users/{self.target.id}", headers=self._auth(self.comp_token)
        )
        assert resp.status_code == 403

    def test_cannot_delete_self(self, client):
        resp = client.delete(
            f"/api/admin/users/{self.admin.id}", headers=self._auth(self.admin_token)
        )
        assert resp.status_code == 400

    def test_delete_nonexistent_user(self, client):
        resp = client.delete("/api/admin/users/99999", headers=self._auth(self.admin_token))
        assert resp.status_code == 404


class TestUpdateUser:
    @pytest.fixture(autouse=True)
    def _setup(self, db_session):
        self.admin = User(username="admin", password_hash="x", role="admin", alias_id="A1")
        db_session.add(self.admin)
        self.target = User(username="target", password_hash="x", role="competitor", alias_id="T1")
        db_session.add(self.target)
        db_session.commit()
        self.admin_token = generate_token(self.admin.id, role="admin")
        self.comp_token = generate_token(self.target.id, role="competitor")

    def _auth(self, token):
        return {"Authorization": f"Bearer {token}"}

    def test_admin_can_update_user_email(self, client, db_session):
        resp = client.put(
            f"/api/admin/users/{self.target.id}",
            json={"email": "updated@test.com"},
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 200
        assert db_session.get(User, self.target.id).email == "updated@test.com"

    def test_admin_can_set_is_anonymous(self, client, db_session):
        resp = client.put(
            f"/api/admin/users/{self.target.id}",
            json={"is_anonymous": True},
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 200
        assert db_session.get(User, self.target.id).is_anonymous

    def test_competitor_cannot_update_user(self, client):
        resp = client.put(
            f"/api/admin/users/{self.target.id}",
            json={"role": "jury"},
            headers=self._auth(self.comp_token),
        )
        assert resp.status_code == 403

    def _jury_with_competition(self, db_session):
        challenge = Challenge(
            title="Judged",
            description="Test",
            max_eval_requests=5,
            start_time=utcnow() + timedelta(hours=24),
            end_time=utcnow() + timedelta(hours=72),
            is_frozen=False,
        )
        db_session.add(challenge)
        db_session.commit()
        jury = User(username="judge", password_hash="x", role="jury", alias_id="J9")
        db_session.add(jury)
        db_session.commit()
        if not JuryChallenge.query.filter_by(jury_id=jury.id).first():
            db_session.add(JuryChallenge(jury_id=jury.id, challenge_id=challenge.id))
            db_session.commit()
        return jury, challenge

    @pytest.mark.parametrize("jury_challenges", [[], [""]])
    def test_jury_cannot_be_left_without_a_competition(self, client, db_session, jury_challenges):
        jury, _challenge = self._jury_with_competition(db_session)
        resp = client.put(
            f"/api/admin/users/{jury.id}",
            json={"jury_challenges": jury_challenges},
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 422
        body = resp.get_json()
        assert body["code"] == "ERR_JURY_COMPETITION_REQUIRED"
        assert body["field"] == "jury_challenges"
        assert JuryChallenge.query.filter_by(jury_id=jury.id).count() >= 1

    def test_jury_edit_without_assignment_change_keeps_working(self, client, db_session):
        jury, _challenge = self._jury_with_competition(db_session)
        resp = client.put(
            f"/api/admin/users/{jury.id}",
            json={"email": "judge@test.com"},
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 200

    def test_making_a_jury_member_needs_a_competition(self, client, db_session):
        resp = client.put(
            f"/api/admin/users/{self.target.id}",
            json={"role": "jury"},
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 422
        assert resp.get_json()["code"] == "ERR_JURY_COMPETITION_REQUIRED"
        assert db_session.get(User, self.target.id).role == "competitor"

    def test_making_a_jury_member_with_a_competition(self, client, db_session):
        _jury, challenge = self._jury_with_competition(db_session)
        resp = client.put(
            f"/api/admin/users/{self.target.id}",
            json={"role": "jury", "jury_challenges": [str(challenge.id)]},
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 200
        assert db_session.get(User, self.target.id).role == "jury"

    def test_repeated_competition_on_edit_is_saved_once(self, client, db_session):
        jury, challenge = self._jury_with_competition(db_session)
        cid = str(challenge.id)
        resp = client.put(
            f"/api/admin/users/{jury.id}",
            json={"jury_challenges": [cid, cid]},
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 200
        assert JuryChallenge.query.filter_by(jury_id=jury.id).count() == 1

    def test_unknown_competition_on_edit_is_refused(self, client, db_session):
        jury, _challenge = self._jury_with_competition(db_session)
        resp = client.put(
            f"/api/admin/users/{jury.id}",
            json={"jury_challenges": ["01a1ffff-0000-7000-8000-000000000000"]},
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 400
        assert resp.get_json()["code"] == "ERR_INVALID_CHALLENGE_ID"
        assert JuryChallenge.query.filter_by(jury_id=jury.id).count() == 1

    def test_admin_account_is_not_held_to_the_jury_rule(self, client):
        resp = client.put(
            f"/api/admin/users/{self.admin.id}",
            json={"email": "admin@test.com", "jury_challenges": []},
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 200

    def test_update_nonexistent_user(self, client):
        resp = client.put(
            "/api/admin/users/99999",
            json={"role": "jury"},
            headers=self._auth(self.admin_token),
        )
        assert resp.status_code == 404
