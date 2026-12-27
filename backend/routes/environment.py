"""nanoColab environments: publish, extension, live workspaces, staff actions and student launch."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from flask import Blueprint, abort, request
from flask import Response as FlaskResponse
from spectree import Response

from config import Config
from models import Challenge, Environment, Task, db
from routes.tasks import check_task_started
from schemas.environment import (
    BulkWorkspaceSchema,
    EndStaffAccessSchema,
    RestoreWorkspaceSchema,
    StaffAccessSchema,
    StopWorkspaceSchema,
    WorkspaceReasonSchema,
)
from schemas.responses import ErrorResponse
from schemas.responses.environment import (
    EnvironmentLaunchResponse,
    EnvironmentListResponse,
    EnvironmentResponse,
    StaffAccessLaunchResponse,
    StudentWorkspaceResponse,
    TaskEnvironmentResponse,
    WorkspaceBulkResponse,
    WorkspaceImagesResponse,
    WorkspaceListResponse,
    WorkspaceLiveResponse,
)
from services import environment_service as envs
from services import workspace_service as ws
from services.environment_package import solution_path
from services.nanocolab_client import STAFF, STUDENT
from utils.access import ensure_registered
from utils.auth_utils import jury_access_required, login_required, rate_limit, role_required
from utils.cache import invalidate_entity_cache
from utils.dates import to_tz_iso
from utils.error_utils import err
from utils.request_helpers import end_db_transaction
from utils.spec import api
from utils.sse import signal_stream, sse_response
from utils.sse_utils import environment_channel

environment_bp = Blueprint("environment", __name__)

ErrorResult = tuple[FlaskResponse, int]


@environment_bp.before_request
def _require_nanocolab() -> ErrorResult | None:
    # The image list answers when nanoColab is off too, so the setting form can hide itself
    if request.endpoint == "environment.list_workspace_images":
        return None
    if not envs.nanocolab_enabled():
        return err("ERR_NANOCOLAB_DISABLED", 404)
    return None


def _environment(challenge_id: Any, environment_id: Any) -> tuple[Environment, envs.Owner]:
    env: Environment = db.get_or_404(Environment, environment_id)
    owner = envs.owner_of(env)
    if str(owner.challenge.id) != str(challenge_id):
        abort(404)
    return env, owner


@environment_bp.route("/environment/images", methods=["GET"])
@role_required(["admin"])
@api.validate(
    resp=Response(HTTP_200=WorkspaceImagesResponse, HTTP_503=ErrorResponse),
    tags=["Environment"],
    security=[{"cookieAuth": []}],
)
def list_workspace_images() -> dict[str, Any] | ErrorResult:
    """List the Python versions nanoColab builds, its compute profiles and GPU types, the work
    space range and the publish lead."""
    catalog: dict[str, Any] = {
        "available": False,
        "python_versions": [],
        "profiles": [],
        "gpu_types": [],
        "workspace_gib": None,
    }
    if envs.nanocolab_enabled():
        end_db_transaction()
        listed = envs.workspace_catalog()
        if isinstance(listed, tuple):
            return listed
        catalog = {"available": True, **listed}
    return {**catalog, "auto_publish_lead_hours": Config.NANOCOLAB_AUTO_PUBLISH_LEAD_HOURS}


@environment_bp.route("/challenges/<uuid:challenge_id>/environments", methods=["GET"])
@role_required(["admin", "jury"])
@jury_access_required
@api.validate(
    resp=Response(HTTP_200=EnvironmentListResponse, HTTP_404=ErrorResponse),
    tags=["Environment"],
    security=[{"cookieAuth": []}],
)
def list_environments(challenge_id: Any) -> dict[str, Any]:
    """Each stage's environment, or the competition's when it has no stages, with its status."""
    challenge = db.get_or_404(Challenge, challenge_id)
    show_message = request.user["role"] == "admin"
    rows = [(owner.environment(), owner) for owner in envs.workspace_owners(challenge)]
    return {
        "environments": [envs.environment_dict(env, owner, show_message) for env, owner in rows],
        "setting_locked": envs.setting_locked([env for env, _ in rows]),
        "environment_locked": envs.every_environment_frozen(rows),
    }


@environment_bp.route(
    "/challenges/<uuid:challenge_id>/environments/<uuid:environment_id>/publish",
    methods=["POST"],
)
@role_required(["admin"])
@api.validate(
    resp=Response(
        HTTP_200=EnvironmentResponse,
        HTTP_404=ErrorResponse,
        HTTP_409=ErrorResponse,
        HTTP_413=ErrorResponse,
        HTTP_422=ErrorResponse,
        HTTP_502=ErrorResponse,
        HTTP_503=ErrorResponse,
    ),
    tags=["Environment"],
    security=[{"cookieAuth": []}],
)
def publish_environment(challenge_id: Any, environment_id: Any) -> dict[str, Any] | ErrorResult:
    """Publish the environment to nanoColab; this cannot be undone."""
    env, owner = _environment(challenge_id, environment_id)
    error = envs.publish_environment(env, request.user["user_id"])
    if error:
        return error
    invalidate_entity_cache(owner.challenge.id)
    return envs.environment_dict(env, owner)


@environment_bp.route(
    "/challenges/<uuid:challenge_id>/environments/<uuid:environment_id>/build",
    methods=["POST"],
)
@role_required(["admin"])
@api.validate(
    resp=Response(HTTP_200=EnvironmentResponse, HTTP_404=ErrorResponse),
    tags=["Environment"],
    security=[{"cookieAuth": []}],
)
def retry_environment_build(challenge_id: Any, environment_id: Any) -> dict[str, Any]:
    """Ask nanoColab again to build an environment image whose build failed."""
    env, owner = _environment(challenge_id, environment_id)
    envs.retry_build(env, request.user["user_id"])
    return envs.environment_dict(env, owner)


@environment_bp.route(
    "/challenges/<uuid:challenge_id>/environments/<uuid:environment_id>/workspaces",
    methods=["GET"],
)
@role_required(["admin", "jury"])
@jury_access_required
@api.validate(
    resp=Response(HTTP_200=WorkspaceListResponse, HTTP_404=ErrorResponse),
    tags=["Environment"],
    security=[{"cookieAuth": []}],
)
def list_workspaces(challenge_id: Any, environment_id: Any) -> dict[str, Any]:
    """List every student with their live workspace, the actions this viewer may take and the
    latest submission, as ``utils.identity`` lets this viewer see them. nanoColab is asked at
    most once per 15 s per stage; ``stale`` marks the last known values when it does not answer."""
    env, owner = _environment(challenge_id, environment_id)
    return ws.workspace_list(env, owner, request.user["role"])


WORKSPACE_URL = (
    "/challenges/<uuid:challenge_id>/environments/<uuid:environment_id>/workspaces/<uuid:user_id>"
)
WORKSPACE_ERRORS = {
    "HTTP_404": ErrorResponse,
    "HTTP_409": ErrorResponse,
    "HTTP_422": ErrorResponse,
    "HTTP_503": ErrorResponse,
}


def _target(challenge_id: Any, environment_id: Any, user_id: Any) -> ws.Target | ErrorResult:
    env, owner = _environment(challenge_id, environment_id)
    return ws.target(env, owner, user_id)


@environment_bp.route(f"{WORKSPACE_URL}/stop", methods=["POST"])
@role_required(["admin"])
@rate_limit(max_requests=30, window_seconds=60)
@api.validate(
    json=StopWorkspaceSchema,
    resp=Response(HTTP_200=WorkspaceLiveResponse, **WORKSPACE_ERRORS),
    tags=["Environment"],
    security=[{"cookieAuth": []}],
)
def stop_workspace(
    challenge_id: Any, environment_id: Any, user_id: Any, json: StopWorkspaceSchema
) -> dict[str, Any] | ErrorResult:
    """Stop a student's server; their saved files stay. ``keep_closed`` (with a reason) also
    refuses every launch until an admin releases the workspace. Returns the new row."""
    item = _target(challenge_id, environment_id, user_id)
    if not isinstance(item, ws.Target):
        return item
    return ws.stop(item, request.user["user_id"], json.keep_closed, json.reason)


@environment_bp.route(f"{WORKSPACE_URL}/release", methods=["POST"])
@role_required(["admin"])
@rate_limit(max_requests=30, window_seconds=60)
@api.validate(
    json=WorkspaceReasonSchema,
    resp=Response(HTTP_200=WorkspaceLiveResponse, **WORKSPACE_ERRORS),
    tags=["Environment"],
    security=[{"cookieAuth": []}],
)
def release_workspace(
    challenge_id: Any, environment_id: Any, user_id: Any, json: WorkspaceReasonSchema
) -> dict[str, Any] | ErrorResult:
    """Let the student open a kept-closed workspace again; the server stays off."""
    item = _target(challenge_id, environment_id, user_id)
    if not isinstance(item, ws.Target):
        return item
    return ws.release(item, request.user["user_id"], json.reason)


@environment_bp.route(f"{WORKSPACE_URL}/restart", methods=["POST"])
@role_required(["admin"])
@rate_limit(max_requests=30, window_seconds=60)
@api.validate(
    json=WorkspaceReasonSchema,
    resp=Response(HTTP_202=WorkspaceLiveResponse, **WORKSPACE_ERRORS),
    tags=["Environment"],
    security=[{"cookieAuth": []}],
)
def restart_workspace(
    challenge_id: Any, environment_id: Any, user_id: Any, json: WorkspaceReasonSchema
) -> tuple[dict[str, Any], int] | ErrorResult:
    """Restart a running student server: running code stops, saved files stay. An
    ``Idempotency-Key`` header makes a retry of the same click restart only once."""
    item = _target(challenge_id, environment_id, user_id)
    if not isinstance(item, ws.Target):
        return item
    admin_id = request.user["user_id"]
    key = ws.operation_key(admin_id, request.headers.get("Idempotency-Key"), item.workspace_id)
    result = ws.restart(item, admin_id, STAFF, key, json.reason)
    return result if isinstance(result, tuple) else (result, 202)


@environment_bp.route(f"{WORKSPACE_URL}/restore", methods=["POST"])
@role_required(["admin"])
@rate_limit(max_requests=30, window_seconds=60)
@api.validate(
    json=RestoreWorkspaceSchema,
    resp=Response(HTTP_202=WorkspaceLiveResponse, **WORKSPACE_ERRORS),
    tags=["Environment"],
    security=[{"cookieAuth": []}],
)
def restore_workspace(
    challenge_id: Any, environment_id: Any, user_id: Any, json: RestoreWorkspaceSchema
) -> tuple[dict[str, Any], int] | ErrorResult:
    """Write all of a task's original files back into the student's workspace, replacing their
    versions; their own files and prepared runs stay, and a running server keeps running."""
    env, owner = _environment(challenge_id, environment_id)
    task = next((t for t in owner.tasks() if str(t.id) == str(json.task_id)), None)
    if task is None:
        return err("ERR_TASK_NOT_FOUND", 404)
    item = ws.target(env, owner, user_id)
    if not isinstance(item, ws.Target):
        return item
    admin_id = request.user["user_id"]
    key = ws.operation_key(admin_id, request.headers.get("Idempotency-Key"), item.workspace_id)
    result = ws.restore(item, admin_id, STAFF, key, task, json.reason)
    return result if isinstance(result, tuple) else (result, 202)


@environment_bp.route(f"{WORKSPACE_URL}/staff-access", methods=["POST"])
@role_required(["admin"])
@rate_limit(max_requests=10, window_seconds=60)
@api.validate(
    json=StaffAccessSchema,
    resp=Response(HTTP_200=StaffAccessLaunchResponse, **WORKSPACE_ERRORS),
    tags=["Environment"],
    security=[{"cookieAuth": []}],
)
def start_staff_access(
    challenge_id: Any, environment_id: Any, user_id: Any, json: StaffAccessSchema
) -> tuple[dict[str, Any], int, dict[str, str]] | ErrorResult:
    """Open a student's running workspace to this admin for 30 minutes; opening it again
    renews it. The browser posts the token to ``launch_url`` in a new tab, and JupyterHub then
    asks the admin once to authorize access to the student's server. The student's card shows
    the access, and nanoColab sees the student's alias only."""
    item = _target(challenge_id, environment_id, user_id)
    if not isinstance(item, ws.Target):
        return item
    result = ws.start_staff_access(item, request.user["user_id"], json.reason)
    if isinstance(result, tuple):
        return result
    return result, 200, {"Cache-Control": "no-store"}


@environment_bp.route(f"{WORKSPACE_URL}/staff-access/end", methods=["POST"])
@role_required(["admin"])
@rate_limit(max_requests=30, window_seconds=60)
@api.validate(
    json=EndStaffAccessSchema,
    resp=Response(HTTP_200=WorkspaceLiveResponse, **WORKSPACE_ERRORS),
    tags=["Environment"],
    security=[{"cookieAuth": []}],
)
def end_staff_access(
    challenge_id: Any, environment_id: Any, user_id: Any, json: EndStaffAccessSchema
) -> dict[str, Any] | ErrorResult:
    """End a staff access to a student's workspace at once."""
    item = _target(challenge_id, environment_id, user_id)
    if not isinstance(item, ws.Target):
        return item
    return ws.end_staff_access(item, request.user["user_id"], json.session_id, json.reason)


@environment_bp.route(
    "/challenges/<uuid:challenge_id>/environments/<uuid:environment_id>/workspaces/bulk",
    methods=["POST"],
)
@role_required(["admin"])
@rate_limit(max_requests=10, window_seconds=60)
@api.validate(
    json=BulkWorkspaceSchema,
    resp=Response(HTTP_200=WorkspaceBulkResponse, **WORKSPACE_ERRORS),
    tags=["Environment"],
    security=[{"cookieAuth": []}],
)
def bulk_workspaces(
    challenge_id: Any, environment_id: Any, json: BulkWorkspaceSchema
) -> dict[str, Any] | ErrorResult:
    """Stop or restart the selected students' workspaces, never keeping them closed;
    ``confirm_count`` must equal the number selected. One result per student."""
    env, owner = _environment(challenge_id, environment_id)
    return ws.bulk(
        env,
        owner,
        json.action,
        json.user_ids,
        request.user["user_id"],
        request.headers.get("Idempotency-Key"),
        json.reason,
    )


@environment_bp.route("/challenges/<uuid:challenge_id>/environment/live", methods=["GET"])
@login_required
@jury_access_required
@api.validate(
    resp=Response(HTTP_200=None, HTTP_403=ErrorResponse, HTTP_404=ErrorResponse),
    tags=["SSE Streaming"],
    security=[{"cookieAuth": []}],
)
def stream_environment(
    challenge_id: Any,
) -> tuple[FlaskResponse, int, dict[str, str]] | ErrorResult:
    """Signal ``{"event": "update"}`` when an environment of the competition changes (SSE)."""
    db.get_or_404(Challenge, challenge_id)
    user_id = request.user["user_id"]
    channel = environment_channel(challenge_id)
    # A student also hears their own workspace, the staff every student's
    if request.user["role"] == "competitor":
        if not ensure_registered(user_id, challenge_id):
            return err("ERR_NOT_REGISTERED", 403)
        mine = environment_channel(challenge_id, user_id)
        stream = signal_stream(channel, user_id, also=[mine])
    else:
        stream = signal_stream(channel, user_id, patterns=[environment_channel(challenge_id, "*")])
    db.session.remove()
    return sse_response(stream)


def _student_task(task_id: Any) -> Task | ErrorResult:
    task: Task = db.get_or_404(Task, task_id)
    user_id = request.user["user_id"]
    if not ensure_registered(user_id, task.challenge_id):
        return err("ERR_NOT_REGISTERED", 403)
    if not check_task_started(task, "competitor", user_id):
        return err("ERR_NOT_AVAILABLE", 403)
    return task


@dataclass(frozen=True)
class OwnWorkspace:
    """A student's task and their workspace for it, while they may open it."""

    task: Task
    item: ws.Target


def _own_workspace(task_id: Any) -> OwnWorkspace | ErrorResult:
    task = _student_task(task_id)
    if not isinstance(task, Task):
        return task
    owner = envs.owner_of_task(task)
    env = owner.environment()
    if env is None or not envs.workspaces_on(env):
        return err("ERR_ENVIRONMENT_NOT_ENABLED", 409)
    if envs.student_status(env, owner) in ("not_open", "closed"):
        return err("ERR_ENVIRONMENT_NOT_OPEN", 409)
    item = ws.target(env, owner, request.user["user_id"])
    if not isinstance(item, ws.Target):
        return item
    return OwnWorkspace(task=task, item=item)


@environment_bp.route("/tasks/<uuid:task_id>/environment", methods=["GET"])
@login_required
@role_required(["competitor"])
@api.validate(
    resp=Response(
        HTTP_200=TaskEnvironmentResponse,
        HTTP_403=ErrorResponse,
        HTTP_404=ErrorResponse,
        HTTP_409=ErrorResponse,
    ),
    tags=["Environment"],
    security=[{"cookieAuth": []}],
)
def get_task_environment(task_id: Any) -> dict[str, Any] | ErrorResult:
    """Return the task card's workspace status: not_open, preparing, ready, unknown or closed."""
    task = _student_task(task_id)
    if not isinstance(task, Task):
        return task
    owner = envs.owner_of_task(task)
    env = owner.environment()
    if env is None or not envs.workspaces_on(env):
        return err("ERR_ENVIRONMENT_NOT_ENABLED", 409)
    timezone = owner.challenge.timezone or "UTC"
    body = {
        "status": envs.student_status(env, owner),
        # The start has passed but the workspaces are not published, so no time is shown
        "overdue": envs.environment_phase(env, owner) == "overdue",
        "folder_name": task.folder_name,
        "open_path": solution_path(task),
        "starts_at": to_tz_iso(owner.start, timezone),
        "closes_at": to_tz_iso(envs.closes_at(env, owner), timezone),
    }
    body["workspace"] = ws.student_workspace(env, owner, request.user["user_id"])
    return body


@environment_bp.route("/tasks/<uuid:task_id>/environment/launch", methods=["POST"])
@login_required
@role_required(["competitor"])
@rate_limit(max_requests=10, window_seconds=60)
@api.validate(
    resp=Response(
        HTTP_200=EnvironmentLaunchResponse,
        HTTP_403=ErrorResponse,
        HTTP_404=ErrorResponse,
        HTTP_409=ErrorResponse,
        HTTP_503=ErrorResponse,
    ),
    tags=["Environment"],
    security=[{"cookieAuth": []}],
)
def launch_task_environment(
    task_id: Any,
) -> tuple[dict[str, Any], int, dict[str, str]] | ErrorResult:
    """Create the student's workspace on first use and return a single-use launch token."""
    task = _student_task(task_id)
    if not isinstance(task, Task):
        return task
    result = envs.launch_workspace(task, request.user["user_id"])
    if isinstance(result, tuple):
        return result
    return result, 200, {"Cache-Control": "no-store"}


@environment_bp.route("/tasks/<uuid:task_id>/environment/restart", methods=["POST"])
@login_required
@role_required(["competitor"])
@rate_limit(max_requests=5, window_seconds=600)
@api.validate(
    resp=Response(
        HTTP_202=StudentWorkspaceResponse,
        HTTP_403=ErrorResponse,
        HTTP_404=ErrorResponse,
        HTTP_409=ErrorResponse,
        HTTP_503=ErrorResponse,
    ),
    tags=["Environment"],
    security=[{"cookieAuth": []}],
)
def restart_task_environment(task_id: Any) -> tuple[dict[str, Any], int] | ErrorResult:
    """Restart the student's own running workspace: running code stops, saved files stay.
    An ``Idempotency-Key`` header makes a retry of the same click restart only once."""
    own = _own_workspace(task_id)
    if not isinstance(own, OwnWorkspace):
        return own
    user_id = request.user["user_id"]
    key = ws.operation_key(user_id, request.headers.get("Idempotency-Key"), own.item.workspace_id)
    result = ws.restart(own.item, user_id, STUDENT, key, None)
    return result if isinstance(result, tuple) else (result, 202)


@environment_bp.route("/tasks/<uuid:task_id>/environment/restore", methods=["POST"])
@login_required
@role_required(["competitor"])
@rate_limit(max_requests=5, window_seconds=600)
@api.validate(
    resp=Response(
        HTTP_202=StudentWorkspaceResponse,
        HTTP_403=ErrorResponse,
        HTTP_404=ErrorResponse,
        HTTP_409=ErrorResponse,
        HTTP_503=ErrorResponse,
    ),
    tags=["Environment"],
    security=[{"cookieAuth": []}],
)
def restore_task_files(task_id: Any) -> tuple[dict[str, Any], int] | ErrorResult:
    """Write all of this task's original files back into the student's own workspace, replacing
    their versions; files they added and their prepared runs stay, and the server keeps running.
    An ``Idempotency-Key`` header makes a retry of the same click restore only once."""
    own = _own_workspace(task_id)
    if not isinstance(own, OwnWorkspace):
        return own
    user_id = request.user["user_id"]
    key = ws.operation_key(user_id, request.headers.get("Idempotency-Key"), own.item.workspace_id)
    result = ws.restore(own.item, user_id, STUDENT, key, own.task, None)
    return result if isinstance(result, tuple) else (result, 202)
