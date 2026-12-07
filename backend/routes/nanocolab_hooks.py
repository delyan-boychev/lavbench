"""The one call nanoColab makes to LavBench: a student's Run and submit in JupyterLab, signed."""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import timedelta
from functools import wraps
from typing import Any

from flask import Blueprint, g, request
from spectree import Response

from config import Config
from models.submission import ORIGIN_WORKSPACE
from schemas.responses import ErrorResponse, SubmitResponse
from schemas.submission import WorkspaceSubmissionSchema
from services import workspace_submit
from services.file_submission import Commitment
from services.submission_service import bound_statements
from utils.auth_utils import rate_limited
from utils.dates import utcnow
from utils.error_utils import ErrorResult, err, with_retry_after
from utils.request_helpers import logs_refusals
from utils.spec import api
from utils.webhook_signature import read_secrets, verified

nanocolab_hooks_bp = Blueprint("nanocolab_hooks", __name__)

# The body is a handful of ids; app.py refuses a larger one before it is read
MAX_BODY_BYTES = 4096
# A missing secret is the operator's to fix: over JupyterLab's 10 s resend bound, so it goes
# straight to LavBench's button instead of resending
UNCONFIGURED_RETRY_SECONDS = 60
# New runs per student; a 10 s window keeps the Retry-After within JupyterLab's one resend
NEW_RUNS_PER_WINDOW, NEW_RUNS_WINDOW_SECONDS = 3, 10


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


@nanocolab_hooks_bp.route("/nanocolab/workspace-submissions", methods=["POST"])
@logs_refusals(ORIGIN_WORKSPACE)
@signed_by_nanocolab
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
    """Record the run a student staged with Run and submit; a repeated run is replayed."""
    received_at = utcnow()
    # nanoColab stops waiting for the answer; the browser behind the button does not
    deadline = received_at + timedelta(seconds=Config.WORKSPACE_SUBMIT_BUDGET_SECONDS)
    bound_statements(deadline)
    student = workspace_submit.resolve(
        json.event_external_id, json.folder, json.external_user_id, json.workspace_id
    )
    if not isinstance(student, workspace_submit.Student):
        return student
    task, user = student.task, student.user
    # The student acts from here on, as after a cookie login
    request.user = {"user_id": user.id, "role": user.role}
    g.submit_task_id = task.id
    # A resend of a stored run is answered as that run and never counts against the limit
    accepted = workspace_submit.stored_run(task, user.id, json.run_id)
    if accepted is None:
        limited = rate_limited(str(user.id), NEW_RUNS_PER_WINDOW, NEW_RUNS_WINDOW_SECONDS)
        if limited:
            return limited
        commitment = Commitment(
            json.parquet_sha256, json.parquet_size, json.notebook_sha256, json.notebook_size
        )
        result = workspace_submit.submit_new_run(
            task,
            user.id,
            user.role,
            json.run_id,
            received_at=received_at,
            deadline=deadline,
            commitment=commitment,
            source=student.source,
        )
        if isinstance(result, tuple):
            return result
        accepted = result
    body, status, headers = workspace_submit.answer(accepted, task, user.id, user.role)
    return SubmitResponse(**body), status, headers
