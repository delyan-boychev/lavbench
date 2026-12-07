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
from utils.passwords import DUMMY_HASH, hash_password, needs_rehash, verify_password
from utils.spec import api
from utils.threadpool import run_blocking

logger = logging.getLogger(__name__)
auth_bp = Blueprint("auth", __name__)

# Only failed logins count (OWASP, NIST SP 800-63B), so a whole school behind one address can
# log in at once. Both locks are checked before the password hash, so a locked login costs no
# hash; the address limit is sized for a school's NAT address
LOGIN_USER_MAX_FAILURES = 10
LOGIN_USER_FAILURE_WINDOW_SECONDS = 600
LOGIN_USER_LOCK_SECONDS = 300
LOGIN_IP_MAX_FAILURES = 500
LOGIN_IP_FAILURE_WINDOW_SECONDS = 600


def _verify_password(user: User | None, password: str) -> bool:
    # An unknown username costs the same hash, so the answer time never tells it exists; the
    # hash releases the GIL, so a native thread hashes while the gevent hub serves others
    stored = user.password_hash if user is not None else DUMMY_HASH
    matches = run_blocking(verify_password, stored, password)
    return user is not None and matches


def _upgrade_hash(user: User, password: str) -> None:
    """Replace an older hash, now that the password is known, with one at today's settings."""
    if needs_rehash(user.password_hash):
        user.password_hash = run_blocking(hash_password, password)
        db.session.commit()


def _user_key(username: str) -> str:
    return f"login_failures:user:{username}"


def _user_lock_key(username: str) -> str:
    return f"login_locked:user:{username}"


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


def _login_locked_for(username: str, ip: str) -> int | None:
    """Seconds to wait when the username or the address is locked, None when both are free.

    Raises when Redis cannot answer, so the caller refuses instead of skipping the limit.
    """
    from utils.cache_utils import get_coordination_client

    r = get_coordination_client()
    if r is None:
        raise ConnectionError("Redis is unavailable")
    now = time.time()
    pipe = r.pipeline(transaction=False)
    pipe.ttl(_user_lock_key(username))
    pipe.zremrangebyscore(_ip_key(ip), 0, now - LOGIN_IP_FAILURE_WINDOW_SECONDS)
    pipe.zcard(_ip_key(ip))
    user_wait, _, ip_failures = pipe.execute()
    waits = [user_wait] if user_wait > 0 else []
    if ip_failures >= LOGIN_IP_MAX_FAILURES:
        waits.append(
            _seconds_until_unlocked(
                r,
                _ip_key(ip),
                ip_failures,
                LOGIN_IP_MAX_FAILURES,
                LOGIN_IP_FAILURE_WINDOW_SECONDS,
                now,
            )
        )
    return max(waits, default=None)


def _record_login_failure(username: str, ip: str) -> None:
    """Count a failed login against the username and the address; the tenth locks the name."""
    from utils.cache_utils import get_coordination_client

    r = get_coordination_client()
    if r is None:
        return
    now = time.time()
    member = f"{now}:{uuid.uuid4().hex[:8]}"
    user_key = _user_key(username)
    try:
        pipe = r.pipeline(transaction=False)
        pipe.zadd(user_key, {member: now})
        pipe.zremrangebyscore(user_key, 0, now - LOGIN_USER_FAILURE_WINDOW_SECONDS)
        pipe.zcard(user_key)
        pipe.expire(user_key, LOGIN_USER_FAILURE_WINDOW_SECONDS * 2)
        pipe.zadd(_ip_key(ip), {member: now})
        pipe.expire(_ip_key(ip), LOGIN_IP_FAILURE_WINDOW_SECONDS * 2)
        user_failures = pipe.execute()[2]
        if user_failures >= LOGIN_USER_MAX_FAILURES:
            # The lock starts a new count, so the next lock needs as many failures again
            pipe = r.pipeline(transaction=False)
            pipe.set(_user_lock_key(username), "1", ex=LOGIN_USER_LOCK_SECONDS)
            pipe.delete(user_key)
            pipe.execute()
    except Exception as e:
        logger.warning("Failed to record login failure for user %s: %s", username, e)


def _clear_user_failures(username: str) -> None:
    """A successful login clears its username's failures; the address keeps its count."""
    from utils.cache_utils import get_coordination_client

    r = get_coordination_client()
    if r is None:
        return
    try:
        r.delete(_user_key(username))
    except Exception as e:
        logger.warning("Failed to clear login failures for user %s: %s", username, e)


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
    Only failures count, and a locked login gets 429 with Retry-After before any hash: 10
    failures for one username from any address in 10 minutes lock it for 5 minutes, and 500
    from one address in 10 minutes lock the address until they leave the window.
    """
    username = json.username
    password = json.password
    ip = get_client_ip()

    try:
        wait = _login_locked_for(username, ip)
    except Exception as e:
        logger.warning("Login limit check failed: %s", e)
        return service_busy()
    if wait is not None:
        return with_retry_after(err("ERR_RATE_LIMIT_EXCEEDED", 429, retry_after=wait), wait)

    user = User.query.filter(User.username == username).first()

    if not _verify_password(user, password):
        _record_login_failure(username, ip)
        return err("ERR_INVALID_CREDENTIALS", 401)

    _clear_user_failures(username)
    _upgrade_hash(user, password)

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
