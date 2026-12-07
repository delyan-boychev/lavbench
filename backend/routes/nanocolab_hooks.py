"""The one call nanoColab makes to LavBench: a student's Run and submit in JupyterLab, signed."""

from __future__ import annotations

import time
from collections.abc import Callable
from functools import wraps
from typing import Any

from flask import Blueprint, g, request
from spectree import Response

from config import Config
from models.submission import ORIGIN_WORKSPACE
from schemas.responses import ErrorResponse, SubmitResponse
from schemas.submission import WorkspaceSubmissionSchema
from services import workspace_submit
from utils.auth_utils import rate_limit
from utils.error_utils import ErrorResult, err, with_retry_after
from utils.request_helpers import logs_refusals
from utils.spec import api
from utils.webhook_signature import read_secrets, verified

nanocolab_hooks_bp = Blueprint("nanocolab_hooks", __name__)

# The body is a handful of ids; app.py refuses a larger one before it is read
MAX_BODY_BYTES = 4096
# A missing secret is the operator's to fix; JupyterLab falls back to LavBench's button meanwhile
UNCONFIGURED_RETRY_SECONDS = 60


def signed_by_nanocolab(view: Callable[..., Any]) -> Callable[..., Any]:
    """Refuse a call without a valid Standard Webhooks signature before its body is parsed."""

    @wraps(view)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        secrets = read_secrets(Config.NANOCOLAB_WEBHOOK_SECRET_FILE)
        if not secrets:
            return with_retry_after(
                err("ERR_NANOCOLAB_UNAVAILABLE", 503), UNCONFIGURED_RETRY_SECONDS
            )
        if not verified(secrets, request.headers, request.get_data(), time.time()):
            return err("ERR_NANOCOLAB_SIGNATURE_INVALID", 401)
        return view(*args, **kwargs)

    return wrapper


def _signed_student() -> str:
    # The body is verified by now, so its student id is nanoColab's word, not the caller's
    body = request.get_json(silent=True)
    return str(body.get("external_user_id") if isinstance(body, dict) else None)


@nanocolab_hooks_bp.route("/nanocolab/workspace-submissions", methods=["POST"])
@logs_refusals(ORIGIN_WORKSPACE)
@signed_by_nanocolab
@rate_limit(max_requests=10, window_seconds=60, identity=_signed_student)
@api.validate(
    json=WorkspaceSubmissionSchema,
    resp=Response(
        HTTP_200=SubmitResponse,
        HTTP_202=SubmitResponse,
        **{
            f"HTTP_{code}": ErrorResponse
            for code in (400, 401, 403, 404, 409, 410, 413, 422, 429, 502, 503)
        },
    ),
    tags=["nanoColab"],
)
def workspace_submission(
    json: WorkspaceSubmissionSchema,
) -> tuple[SubmitResponse, int, dict[str, str]] | ErrorResult:
    """Submit the run a student staged with Run and submit; a repeated run is replayed."""
    student = workspace_submit.resolve(
        json.event_external_id, json.folder, json.external_user_id, json.workspace_id
    )
    if not isinstance(student, workspace_submit.Student):
        return student
    task, user = student.task, student.user
    # The student acts from here on, as after a cookie login
    request.user = {"user_id": user.id, "role": user.role}
    g.submit_task_id = task.id
    result = workspace_submit.submit_from_workspace(task, user.id, user.role, json.run_id)
    if isinstance(result, tuple):
        return result
    body, status, headers = workspace_submit.answer(result, task, user.id, user.role)
    return SubmitResponse(**body), status, headers
