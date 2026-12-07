"""Tests for the auth routes."""

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from argon2 import PasswordHasher
from werkzeug.security import generate_password_hash

from models import Challenge, User, db
from utils.auth_utils import AuthenticationUnavailableError, generate_token
from utils.dates import utcnow
from utils.passwords import DUMMY_HASH, hash_password, needs_rehash, verify_password


class TestAuthLogin:
    @pytest.fixture(autouse=True)
    def setup(self, db_session, app_ctx):
        self.password = "testpass123"

        self.challenge = Challenge(
            title="Active Challenge",
            description="An active competition",
            max_eval_requests=10,
            start_time=utcnow() - timedelta(hours=2),
            end_time=utcnow() + timedelta(hours=2),
            is_archived=False,
        )
        db.session.add(self.challenge)
        db.session.flush()

        self.archived = Challenge(
            title="Archived Challenge",
            description="An archived competition",
            max_eval_requests=10,
            start_time=utcnow() - timedelta(days=10),
            end_time=utcnow() - timedelta(days=5),
            is_archived=True,
        )
        db.session.add(self.archived)
        db.session.flush()

        self.user = self._create_user(
            "test_competitor",
            self.password,
            role="competitor",
            alias_id="Comp-001",
            challenge_id=self.challenge.id,
        )
        self.admin = self._create_user(
            "test_admin", self.password, role="admin", alias_id="Admin-001"
        )
        self.banned = self._create_user(
            "archived_comp",
            self.password,
            role="competitor",
            alias_id="Arch-001",
            challenge_id=self.archived.id,
        )

        db.session.commit()

    def _create_user(self, username, password, role="competitor", alias_id=None, challenge_id=None):
        pw_hash = hash_password(password)
        user = User(
            username=username,
            password_hash=pw_hash,
            role=role,
            alias_id=alias_id or f"{role}-{username}",
            challenge_id=challenge_id,
        )
        db.session.add(user)
        db.session.flush()
        return user

    def test_login_success_competitor(self, client):
        res = client.post(
            "/api/auth/login",
            json={"username": "test_competitor", "password": self.password},
        )
        assert res.status_code == 200
        data = res.get_json()
        assert data["message"] == "Logged in successfully."
        assert "user" in data
        assert data["user"]["alias_id"] == "Comp-001"
        # A 24 h session, and /me reports the same end as the login
        expires = datetime.fromisoformat(data["session_expires_at"].rstrip("Z"))
        assert abs((expires - utcnow()) - timedelta(hours=24)) < timedelta(minutes=1)
        me = client.get("/api/auth/me")
        assert me.get_json()["session_expires_at"] == data["session_expires_at"]

    def test_login_success_admin(self, client):
        res = client.post(
            "/api/auth/login",
            json={"username": "test_admin", "password": self.password},
        )
        assert res.status_code == 200
        data = res.get_json()
        assert data["message"] == "Logged in successfully."
        assert "user" in data
        assert data["user"]["alias_id"] == "Admin-001"

    def test_login_wrong_password(self, client):
        res = client.post(
            "/api/auth/login",
            json={"username": "test_competitor", "password": "wrongpassword"},
        )
        assert res.status_code == 401
        assert res.get_json()["code"] == "ERR_INVALID_CREDENTIALS"

    def test_login_nonexistent_user(self, client):
        res = client.post("/api/auth/login", json={"username": "nobody", "password": self.password})
        assert res.status_code == 401
        assert res.get_json()["code"] == "ERR_INVALID_CREDENTIALS"

    def test_login_missing_username(self, client):
        res = client.post("/api/auth/login", json={"password": self.password})
        assert res.status_code == 422
        assert res.get_json()["code"] == "ERR_VALIDATION"

    def test_login_missing_password(self, client):
        res = client.post("/api/auth/login", json={"username": "test_competitor"})
        assert res.status_code == 422
        assert res.get_json()["code"] == "ERR_VALIDATION"

    def test_login_empty_body(self, client):
        res = client.post("/api/auth/login", json={})
        assert res.status_code == 422
        assert res.get_json()["code"] == "ERR_VALIDATION"

    def test_login_archived_challenge_blocked(self, client):
        res = client.post(
            "/api/auth/login",
            json={"username": "archived_comp", "password": self.password},
        )
        assert res.status_code == 403
        assert res.get_json()["code"] == "ERR_COMPETITION_ARCHIVED"

    def test_login_competitor_no_challenge_succeeds(self, client):
        self._create_user(
            "no_challenge_comp", self.password, role="competitor", alias_id="NoChal-001"
        )
        db.session.commit()
        res = client.post(
            "/api/auth/login",
            json={"username": "no_challenge_comp", "password": self.password},
        )
        assert res.status_code == 200

    def test_a_new_password_hash_is_argon2id_at_the_owasp_settings(self):
        assert hash_password(self.password).startswith("$argon2id$v=19$m=19456,t=2,p=1$")

    @pytest.mark.parametrize(
        "older",
        [
            lambda password: generate_password_hash(password, method="pbkdf2:sha256"),
            lambda password: generate_password_hash(password, method="scrypt"),
            lambda password: PasswordHasher(time_cost=1, memory_cost=8192).hash(password),
        ],
        ids=["pbkdf2", "scrypt", "argon2id-weaker"],
    )
    def test_an_older_hash_verifies_and_is_upgraded_on_login(self, client, older):
        self.user.password_hash = older(self.password)
        db.session.commit()
        wrong = client.post(
            "/api/auth/login", json={"username": "test_competitor", "password": "wrongpassword"}
        )
        assert wrong.status_code == 401
        db.session.refresh(self.user)
        assert needs_rehash(self.user.password_hash)

        res = client.post(
            "/api/auth/login", json={"username": "test_competitor", "password": self.password}
        )
        assert res.status_code == 200
        db.session.refresh(self.user)
        assert self.user.password_hash.startswith("$argon2id$v=19$m=19456,t=2,p=1$")
        assert not needs_rehash(self.user.password_hash)
        # The session the login set carries the new hash's fingerprint
        assert client.get("/api/auth/me").status_code == 200

    def test_an_unknown_username_costs_the_same_hash_as_a_real_one(self, client, monkeypatch):
        import routes.auth as auth_routes

        checked = []

        def recording(stored, password):
            checked.append(stored)
            return verify_password(stored, password)

        monkeypatch.setattr(auth_routes, "verify_password", recording)
        client.post("/api/auth/login", json={"username": "nobody", "password": self.password})
        client.post(
            "/api/auth/login", json={"username": "test_competitor", "password": "wrongpassword"}
        )
        dummy, real = checked

        def method_and_cost(stored):
            return stored.rsplit("$", 2)[0]

        assert dummy == DUMMY_HASH
        assert method_and_cost(dummy) == method_and_cost(real) == "$argon2id$v=19$m=19456,t=2,p=1"


class TestAuthLogout:
    @pytest.fixture(autouse=True)
    def setup(self, db_session, app_ctx):
        self.user = User(
            username="logout_user",
            password_hash="x",
            role="competitor",
            alias_id="Logout-001",
        )
        db.session.add(self.user)
        db.session.commit()
        self.token = generate_token(self.user.id, self.user.role)

    def test_logout_success_with_token(self, client):
        res = client.post("/api/auth/logout", headers={"Authorization": f"Bearer {self.token}"})
        assert res.status_code == 200
        assert res.get_json()["message"] == "Logged out successfully."

    def test_logout_without_token_still_succeeds(self, client):
        res = client.post("/api/auth/logout")
        assert res.status_code == 200
        assert res.get_json()["message"] == "Logged out successfully."


class TestAuthMe:
    @pytest.fixture(autouse=True)
    def setup(self, db_session, app_ctx):
        self.user = User(
            username="me_user", password_hash="x", role="competitor", alias_id="Me-001"
        )
        db.session.add(self.user)
        db.session.commit()
        self.token = generate_token(self.user.id, self.user.role)

    def test_me_authenticated(self, client):
        res = client.get("/api/auth/me", headers={"Authorization": f"Bearer {self.token}"})
        assert res.status_code == 200
        data = res.get_json()
        assert "user" in data
        assert data["user"]["alias_id"] == "Me-001"
        assert data["user"]["username"] == "me_user"

    def test_me_unauthenticated(self, client):
        res = client.get("/api/auth/me")
        assert res.status_code == 401
        assert "error" in res.get_json()

    def test_me_user_not_found(self, client):
        token = generate_token(99999, "competitor")
        res = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert res.status_code == 401
        assert res.get_json()["code"] == "ERR_TOKEN_INVALID"

    def test_me_rejects_token_after_password_change(self, client):
        self.user.password_hash = "replacement-password-hash"
        db.session.commit()

        res = client.get("/api/auth/me", headers={"Authorization": f"Bearer {self.token}"})

        assert res.status_code == 401
        assert res.get_json()["code"] == "ERR_TOKEN_INVALID"

    def test_me_rejects_token_after_user_deleted(self, client):
        db.session.delete(self.user)
        db.session.commit()

        res = client.get("/api/auth/me", headers={"Authorization": f"Bearer {self.token}"})

        assert res.status_code == 401
        assert res.get_json()["code"] == "ERR_TOKEN_INVALID"

    def test_me_returns_service_unavailable_on_user_lookup_failure(self, client):
        with patch(
            "utils.auth_utils._fetch_current_user",
            side_effect=AuthenticationUnavailableError,
        ):
            res = client.get("/api/auth/me", headers={"Authorization": f"Bearer {self.token}"})

        assert res.status_code == 503
        assert res.get_json()["code"] == "ERR_AUTH_UNAVAILABLE"
