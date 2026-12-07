"""Request helpers: transactions around request bodies, work after the response, refusal logs."""

from __future__ import annotations

import logging
from collections.abc import Callable
from functools import wraps
from typing import Any, cast

from flask import (
    Response,
    after_this_request,
    current_app,
    g,
    has_request_context,
    make_response,
    request,
)

logger = logging.getLogger(__name__)


def end_db_transaction() -> None:
    """End the request's open transaction so a slow request body never holds it.

    The web process aborts transactions idle for PG_IDLE_IN_TRANSACTION_TIMEOUT_MS;
    the auth checks open one, and reading a large upload can outlast that limit.
    """
    from models import db

    db.session.commit()


def commit_keeping_loaded() -> None:
    """Commit without expiring what the request loaded, so later steps read no row again."""
    from models import db

    session = db.session()
    session.expire_on_commit = False
    try:
        session.commit()
    finally:
        session.expire_on_commit = True


def after_response(work: Callable[[], object]) -> None:
    """Run ``work`` once the response has been sent, or at once outside a request."""
    if not has_request_context():
        work()
        return
    app = current_app._get_current_object()  # type: ignore[attr-defined]

    def run() -> None:
        # Werkzeug runs the close callbacks in turn, so one that raised would skip the rest
        try:
            with app.app_context():
                work()
        except Exception:
            logger.exception("Work after the response failed")

    @after_this_request
    def register(response: Response) -> Response:
        response.call_on_close(run)
        return response


def release_db_before_body[T: Callable[..., Any]](f: T) -> T:
    """Call :func:`end_db_transaction` before the wrapped view reads the body.

    Place it below the auth decorators and above ``@api.validate``, which parses
    form bodies before the handler runs.
    """

    @wraps(f)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        end_db_transaction()
        return f(*args, **kwargs)

    return cast(T, wrapper)


def logs_refusals(origin: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Log every refused submit with its code, so support can tell a student what happened."""

    def decorate(view: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(view)
        def wrapper(*args: Any, **kwargs: Any) -> Response:
            response = make_response(view(*args, **kwargs))
            if response.status_code >= 400:
                body = response.get_json(silent=True) or {}
                user = getattr(request, "user", None) or {}
                logger.info(
                    "Submit refused: %s (%s), reason %s, user %s, task %s, origin %s",
                    body.get("code"),
                    response.status_code,
                    body.get("reason"),
                    user.get("user_id"),
                    kwargs.get("task_id") or g.get("submit_task_id"),
                    g.get("submit_origin", origin),
                )
            return response

        return wrapper

    return decorate
