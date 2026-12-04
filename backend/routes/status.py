"""Route handlers for the status blueprint: public status and the staff system status."""

from __future__ import annotations

from flask import Blueprint, request
from spectree import Response

from schemas.responses import ErrorResponse
from schemas.responses.status import (
    JurySystemStatusResponse,
    PublicStatusResponse,
    SystemStatusResponse,
)
from services.status_service import jury_status, public_status, system_status
from utils.auth_utils import jury_challenge_ids, login_required, role_required
from utils.spec import api

status_bp = Blueprint("status", __name__)


@status_bp.route("/status", methods=["GET"])
@api.validate(resp=Response(HTTP_200=PublicStatusResponse), tags=["Status"])
def get_public_status() -> tuple[PublicStatusResponse, int, dict[str, str]]:
    """Coarse service status in Statuspage component words and the server clock. No login."""
    # Never stored, so every reply carries a fresh server_time for the clock offset
    return PublicStatusResponse.model_validate(public_status()), 200, {"Cache-Control": "no-store"}


@status_bp.route("/admin/system-status", methods=["GET"])
@login_required
@role_required(["admin"])
@api.validate(
    resp=Response(HTTP_200=SystemStatusResponse, HTTP_401=ErrorResponse, HTTP_403=ErrorResponse),
    tags=["Admin"],
    security=[{"cookieAuth": []}],
)
def get_system_status() -> SystemStatusResponse:
    """Components, checks, alerts, queues, worker heartbeats and submission counts."""
    return SystemStatusResponse.model_validate(system_status())


@status_bp.route("/jury/system-status", methods=["GET"])
@login_required
@role_required(["jury"])
@api.validate(
    resp=Response(
        HTTP_200=JurySystemStatusResponse, HTTP_401=ErrorResponse, HTTP_403=ErrorResponse
    ),
    tags=["Status"],
    security=[{"cookieAuth": []}],
)
def get_jury_system_status() -> JurySystemStatusResponse:
    """The jury's view of the same snapshot: symptoms and its own competitions' workspaces."""
    assigned = {str(cid) for cid in jury_challenge_ids(request.user["user_id"])}
    return JurySystemStatusResponse.model_validate(jury_status(system_status(), assigned))
