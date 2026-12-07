"""Route handlers for the auth blueprint."""

from __future__ import annotations

import json
import logging
import math
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from flask import Blueprint, make_response, request
from flask import Response as FlaskResponse
from spectree import Response
from werkzeug.security import check_password_hash, generate_password_hash

from models import User, db
from schemas.auth import LoginSchema
from schemas.responses import (
    CsrfTokenResponse,
    CurrentUserResponse,
    ErrorResponse,
    LoginResponse,
    LogoutResponse,
    UserResponse,
)
from utils import client_ip
from utils.auth_utils import (
    clear_auth_cookie,
    generate_csrf_token,
    login_required,
    session_expiry,
    set_auth_cookie,
)
from utils.dates import iso_z
from utils.error_utils import err, service_busy, with_retry_after
from utils.spec import api
from utils.threadpool import run_blocking

logger = logging.getLogger(__name__)
auth_bp = Blueprint("auth", __name__)

# Precomputed hash so a login for an unknown username runs the same PBKDF2
# work as a real one (~100-200ms). Without this, the short-circuit leaks
# whether a username exists via response timing (username enumeration)
_DUMMY_PASSWORD_HASH = generate_password_hash("lavbench-timing-equalizer")


# Only failed logins count (OWASP, NIST SP 800-63B): a whole school behind one address logs
# in at once, so successes are never limited per address. A username is limited per address,
# so nobody can lock a classmate out from elsewhere, and a locked address still lets a correct
# password in, so one student cannot lock out a school
LOGIN_USER_MAX_FAILURES = 5
LOGIN_USER_FAILURE_WINDOW_SECONDS = 60
LOGIN_IP_MAX_FAILURES = 100
LOGIN_IP_FAILURE_WINDOW_SECONDS = 600


def _verify_password(user: User | None, password: str) -> bool:
    # PBKDF2 releases the GIL, so a native thread hashes while the gevent hub serves others
    stored = user.password_hash if user is not None else _DUMMY_PASSWORD_HASH
    matches = run_blocking(check_password_hash, stored, password)
    return user is not None and matches


def _user_key(username: str, ip: str) -> str:
    # JSON keeps the pair unambiguous, as both parts may contain colons
    return f"login_failures:user:{json.dumps([username, ip])}"


def _ip_key(ip: str) -> str:
    return f"login_failures:ip:{ip}"


def _seconds_until_unlocked(
    r: Any, key: str, failures: int, limit: int, window: int, now: float
) -> int:
    """Seconds until enough failures leave the window for the next attempt to be allowed."""
    oldest_needed = r.zrange(key, failures - limit, failures - limit, withscores=True)
    if not oldest_needed:
        return window
    return max(1, math.ceil(oldest_needed[0][1] + window - now))


def _login_waits(username: str, ip: str) -> tuple[int | None, int | None]:
    """Seconds to wait for the (username, address) pair and for the address, None when free.

    Raises when Redis cannot answer, so the caller refuses instead of skipping the limit.
    """
    from utils.cache_utils import get_coordination_client

    r = get_coordination_client()
    if r is None:
        raise ConnectionError("Redis is unavailable")
    now = time.time()
    user_key, ip_key = _user_key(username, ip), _ip_key(ip)
    pipe = r.pipeline(transaction=False)
    pipe.zremrangebyscore(user_key, 0, now - LOGIN_USER_FAILURE_WINDOW_SECONDS)
    pipe.zremrangebyscore(ip_key, 0, now - LOGIN_IP_FAILURE_WINDOW_SECONDS)
    pipe.zcard(user_key)
    pipe.zcard(ip_key)
    _, _, user_failures, ip_failures = pipe.execute()
    user_wait = ip_wait = None
    if user_failures >= LOGIN_USER_MAX_FAILURES:
        user_wait = _seconds_until_unlocked(
            r,
            user_key,
            user_failures,
            LOGIN_USER_MAX_FAILURES,
            LOGIN_USER_FAILURE_WINDOW_SECONDS,
            now,
        )
    if ip_failures >= LOGIN_IP_MAX_FAILURES:
        ip_wait = _seconds_until_unlocked(
            r, ip_key, ip_failures, LOGIN_IP_MAX_FAILURES, LOGIN_IP_FAILURE_WINDOW_SECONDS, now
        )
    return user_wait, ip_wait


def _record_login_failure(username: str, ip: str) -> None:
    """Count a failed login against the (username, address) pair and the address."""
    from utils.cache_utils import get_coordination_client

    r = get_coordination_client()
    if r is None:
        return
    now = time.time()
    member = f"{now}:{uuid.uuid4().hex[:8]}"
    try:
        pipe = r.pipeline(transaction=False)
        pipe.zadd(_user_key(username, ip), {member: now})
        pipe.expire(_user_key(username, ip), LOGIN_USER_FAILURE_WINDOW_SECONDS * 2)
        pipe.zadd(_ip_key(ip), {member: now})
        pipe.expire(_ip_key(ip), LOGIN_IP_FAILURE_WINDOW_SECONDS * 2)
        pipe.execute()
    except Exception as e:
        logger.warning("Failed to record login failure for user %s: %s", username, e)


def _clear_user_failures(username: str, ip: str) -> None:
    """A successful login clears its pair's failures; the address keeps its count."""
    from utils.cache_utils import get_coordination_client

    r = get_coordination_client()
    if r is None:
        return
    try:
        r.delete(_user_key(username, ip))
    except Exception as e:
        logger.warning("Failed to clear login failures for user %s: %s", username, e)


def _locked(wait: int) -> tuple[FlaskResponse, int]:
    return with_retry_after(err("ERR_RATE_LIMIT_EXCEEDED", 429, retry_after=wait), wait)


def get_client_ip() -> str:
    return client_ip.get_client_ip()


@auth_bp.route("/login", methods=["POST"])
@api.validate(
    json=LoginSchema,
    resp=Response(HTTP_200=LoginResponse, HTTP_401=ErrorResponse),
    tags=["Auth"],
)
def login(json: LoginSchema) -> FlaskResponse | tuple[FlaskResponse, int]:
    """
    Authenticate a user and receive a session cookie.
    Password must be sent as plaintext; the server hashes it.
    Sets httpOnly cookie `auth_token` on success.
    Only failures count: 5 for one username from one address in 60 seconds lock that pair,
    and 100 from one address in 10 minutes lock the address for wrong passwords only
    (429 with Retry-After); a correct password still logs in from a locked address.
    """
    username = json.username
    password = json.password
    ip = get_client_ip()

    try:
        user_wait, ip_wait = _login_waits(username, ip)
    except Exception as e:
        logger.warning("Login limit check failed: %s", e)
        return service_busy()
    if user_wait is not None:
        return _locked(user_wait)

    user = User.query.filter(User.username == username).first()

    # The hash runs whatever the address's state, so the answer time reveals nothing
    if not _verify_password(user, password):
        _record_login_failure(username, ip)
        if ip_wait is not None:
            return _locked(ip_wait)
        return err("ERR_INVALID_CREDENTIALS", 401)

    _clear_user_failures(username, ip)

    if user.role == "competitor" and user.challenge_id:
        from models import Challenge

        challenge = db.session.get(Challenge, user.challenge_id)
        if challenge and challenge.is_archived:
            return err("ERR_COMPETITION_ARCHIVED", 403)

    user_data = UserResponse.model_validate(user.to_dict(current_user_id=user.id))
    expires_at = session_expiry()
    body = LoginResponse(
        message="Logged in successfully.", user=user_data, session_expires_at=iso_z(expires_at)
    )
    resp = make_response(body.model_dump_json())
    resp.headers["Content-Type"] = "application/json"
    set_auth_cookie(resp, user.id, user.role, user.password_hash, expires_at)
    return resp


@auth_bp.route("/csrf-token", methods=["GET"])
@api.validate(
    resp=Response(HTTP_200=CsrfTokenResponse),
    tags=["Auth"],
)
def get_csrf_token() -> FlaskResponse | tuple[FlaskResponse, int]:
    """Get a CSRF token for state-changing requests."""
    return generate_csrf_token()


@auth_bp.route("/logout", methods=["POST"])
@api.validate(
    resp=Response(HTTP_200=LogoutResponse),
    tags=["Auth"],
)
def logout() -> FlaskResponse:
    """Log out the current user. Clears the httpOnly cookie and revokes the JWT token."""
    resp = make_response(json.dumps({"message": "Logged out successfully."}))
    resp.headers["Content-Type"] = "application/json"
    clear_auth_cookie(resp)
    return resp


@auth_bp.route("/me", methods=["GET"])
@login_required
@api.validate(
    resp=Response(HTTP_200=CurrentUserResponse, HTTP_404=ErrorResponse),
    tags=["Auth"],
    security=[{"cookieAuth": []}],
)
def me() -> CurrentUserResponse | tuple[FlaskResponse, int]:
    """Get the current authenticated user's profile."""
    user = db.session.get(User, request.user["user_id"])
    if not user:
        return err("ERR_USER_NOT_FOUND", 404)
    user_data = UserResponse.model_validate(user.to_dict(current_user_id=user.id))
    expires_at = datetime.fromtimestamp(request.user["exp"], UTC).replace(tzinfo=None)
    return CurrentUserResponse(user=user_data, session_expires_at=iso_z(expires_at))
