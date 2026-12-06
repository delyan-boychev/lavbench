"""Route handlers for the leaderboard blueprint."""

from __future__ import annotations

import logging
from typing import Any

from flask import Blueprint, request
from flask import Response as FlaskResponse
from spectree import Response

from models import AuditLog, Challenge, Stage, Submission, Task, User, db
from schemas.leaderboard import ManualPointsSchema
from schemas.responses import ErrorResponse, LeaderboardResponse, ManualPointsResponse
from services.leaderboard_service import (
    LEADERBOARD_MAX_PER_PAGE,
    LEADERBOARD_PER_PAGE,
    OVERALL_VIEW,
    PageRequest,
    leaderboard_audience,
    leaderboard_page,
    record_result_snapshot,
)
from utils.access import ensure_registered
from utils.auth_utils import jury_access_required, login_required, rate_limit, role_required
from utils.cache_utils import invalidate_leaderboard_cache, leaderboard_version
from utils.error_utils import err
from utils.identity import jury_sees_alias, resolve_competitor
from utils.json_utils import safe_json_loads
from utils.pagination import extract_pagination
from utils.spec import api
from utils.sse import signal_stream, sse_response
from utils.sse_utils import leaderboard_channel

logger = logging.getLogger(__name__)
leaderboard_bp = Blueprint("leaderboard", __name__)


@leaderboard_bp.route("/challenges/<uuid:challenge_id>/leaderboard", methods=["GET"])
@login_required
@jury_access_required
@api.validate(
    resp=Response(
        HTTP_200=LeaderboardResponse, HTTP_304=None, HTTP_403=ErrorResponse, HTTP_404=ErrorResponse
    ),
    tags=["Leaderboard"],
    security=[{"cookieAuth": []}],
    # The body is cut from bytes built once per version and audience from validated models
    skip_validation=True,
)
def get_leaderboard(challenge_id: Any) -> FlaskResponse | tuple[FlaskResponse, int]:
    """One page of the leaderboard as this viewer's audience sees it.

    Query: ``view`` (empty for the general ranking, else a stage or task id), ``page`` and
    ``per_page``. Ranks are over every row. 304 while the ETag still matches.
    """
    challenge = db.get_or_404(Challenge, challenge_id)
    user_role = request.user["role"]
    if user_role == "competitor" and not ensure_registered(request.user["user_id"], challenge_id):
        return err("ERR_NOT_REGISTERED", 403)

    audience = leaderboard_audience(user_role, challenge)
    view = request.args.get("view", OVERALL_VIEW)
    if not audience.has_view(view):
        return err("ERR_NOT_FOUND", 404)
    page, per_page = extract_pagination(
        request, default_per_page=LEADERBOARD_PER_PAGE, max_per_page=LEADERBOARD_MAX_PER_PAGE
    )
    viewer_id = str(request.user["user_id"]) if audience.role == "competitor" else None
    page_request = PageRequest(view=view, page=page, per_page=per_page, viewer_id=viewer_id)
    version = leaderboard_version(challenge.id)
    etag = page_request.etag(version, audience)
    headers = {"ETag": f'"{etag}"', "Cache-Control": "private, no-cache"}
    if etag in request.if_none_match:
        return FlaskResponse(status=304, headers=headers)
    body = leaderboard_page(challenge, version, audience, page_request)
    return FlaskResponse(body, status=200, mimetype="application/json", headers=headers)


@leaderboard_bp.route("/challenges/<uuid:challenge_id>/leaderboard/live", methods=["GET"])
@login_required
@jury_access_required
@api.validate(
    resp=Response(HTTP_200=None, HTTP_403=ErrorResponse, HTTP_404=ErrorResponse),
    tags=["SSE Streaming"],
    security=[{"cookieAuth": []}],
)
def stream_challenge_leaderboard(
    challenge_id: Any,
) -> tuple[FlaskResponse, int, dict[str, str]] | tuple[FlaskResponse, int]:
    """Signal ``{"event": "update"}`` after each leaderboard rebuild (SSE).

    The client refetches GET /leaderboard, which applies its role's visibility rules.
    """
    user_id = request.user["user_id"]
    user_role = request.user["role"]

    challenge = db.session.get(Challenge, challenge_id)
    if not challenge:
        return err("ERR_NOT_FOUND", 404)

    # Competitor check: can only view if it's their challenge
    if user_role == "competitor":
        u = db.session.get(User, user_id)
        if not u or str(u.challenge_id) != str(challenge_id):
            return err("ERR_ACCESS_DENIED", 403)

    return sse_response(signal_stream(leaderboard_channel(challenge_id), user_id))


@leaderboard_bp.route("/challenges/<uuid:challenge_id>/manual-points", methods=["POST"])
@login_required
@role_required(["admin", "jury"])
@jury_access_required
@rate_limit(max_requests=20, window_seconds=60)
@api.validate(
    json=ManualPointsSchema,
    tags=["Leaderboard"],
    security=[{"cookieAuth": []}],
    resp=Response(HTTP_200=ManualPointsResponse, HTTP_422=ErrorResponse),
)
def save_manual_points(
    challenge_id: Any, json: ManualPointsSchema
) -> ManualPointsResponse | tuple[FlaskResponse, int]:
    """Save manual points for a user in a challenge (admin or jury); each change is audited."""
    challenge = db.get_or_404(Challenge, challenge_id)

    if challenge.scores_finalized and challenge.reveal_results:
        return err("ERR_EDITING_BLOCKED", 400)

    points_dict = json.points
    reason = json.reason

    # The jury names a competitor by the key it is shown: the alias while it judges by alias
    target = resolve_competitor(request.user["role"], challenge, json.user_id)
    user = (
        User.query.filter_by(id=target.id).with_for_update().first() if target is not None else None
    )
    if not user:
        return err("ERR_USER_NOT_FOUND", 404)
    user_id = user.id

    if challenge.scores_finalized and not reason:
        return err("ERR_REASON_REQUIRED", 400)

    validated_points = {}
    tasks = {t.id for t in challenge.tasks}
    for k, v in points_dict.items():
        task_id = str(k)
        if task_id not in tasks:
            return err(
                "ERR_TASK_NOT_IN_CHALLENGE",
                400,
                message=f"Task ID {task_id} does not belong to this challenge.",
            )

        pts = v

        task = db.session.get(Task, task_id)
        if task and task.stage_id:
            stage = db.session.get(Stage, task.stage_id)
            if stage and stage.is_finalized and stage.reveal_results:
                return err(
                    "ERR_EDITING_BLOCKED",
                    400,
                    message=f"Cannot modify manual points for task {task.title} "
                    f"because the stage is finalized and revealed.",
                )

        total_count = Submission.query.filter_by(user_id=user_id, task_id=task_id).count()
        if total_count == 0:
            return err("ERR_NO_SUBMISSIONS", 400)

        validated_points[str(task_id)] = pts

    current_points = safe_json_loads(user.manual_points, {})

    # Create audit logs for changed points
    admin_id = request.user["user_id"]

    for task_id_str, pts in validated_points.items():
        task_id = str(task_id_str)
        old_score = current_points.get(task_id_str)
        if old_score != pts:
            audit_entry = AuditLog(
                admin_id=admin_id,
                action_type="update",
                target_type="user",
                target_user_id=user.id,
                task_id=task_id,
                old_score=old_score,
                new_score=pts,
                reason=reason or "Initial scoring before finalization",
            )
            db.session.add(audit_entry)

    current_points.update(validated_points)
    user.manual_points = current_points
    db.session.flush()
    # A change after a finalise is kept as a new official ranking
    edited = Task.query.filter(Task.id.in_(list(validated_points))).all()
    for stage in {t.stage for t in edited if t.stage is not None and t.stage.is_finalized}:
        record_result_snapshot(challenge, stage, admin_id)
    if challenge.scores_finalized:
        record_result_snapshot(challenge, None, admin_id)
    db.session.commit()

    invalidate_leaderboard_cache(challenge_id)

    return ManualPointsResponse(
        message="Manual points saved successfully.",
        user_id=None if request.user["role"] == "jury" and jury_sees_alias(challenge) else user.id,
        manual_points=user.manual_points,
    )
