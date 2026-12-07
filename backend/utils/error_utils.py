"""API error helpers: err() and DEFAULT_ERROR_MESSAGES."""

from __future__ import annotations

from typing import Any

from flask import Response, jsonify

# ruff: noqa: E501

# What err() returns, for helpers that answer with a result or a refusal
ErrorResult = tuple[Response, int]

DEFAULT_ERROR_MESSAGES = {
    # utils/auth_utils.py
    "ERR_TOKEN_INVALID": "Unauthorized access. Token is missing, expired, or invalid.",
    "ERR_AUTH_UNAVAILABLE": "Authentication is temporarily unavailable. Please try again.",
    "ERR_CSRF_FAILED": "CSRF token missing or invalid.",
    "ERR_RATE_LIMITED": "Too many requests. Please slow down.",
    "ERR_ACCESS_DENIED": "Access denied.",
    "ERR_VALIDATION": "Request validation failed.",
    "ERR_ROLE_REQUIRED": "Unauthorized. Requires role: {roles}",
    # auth.py
    "ERR_RATE_LIMIT_EXCEEDED": "Too many failed login attempts. Please try again later.",
    "ERR_INVALID_CREDENTIALS": "Invalid credentials.",
    "ERR_COMPETITION_ARCHIVED": "This competition has been archived. Registered competitors are not allowed to log in.",
    "ERR_USER_NOT_FOUND": "User not found.",
    # admin.py — competitor registration
    "ERR_CHALLENGE_ID_REQUIRED": "challenge_id is required for competitor registration.",
    "ERR_MISSING_DEMOGRAPHICS": "Name, Surname, Middle Name, Birth Date, Grade, School and City are required.",
    "ERR_INVALID_CHALLENGE_ID": "Invalid challenge_id.",
    "ERR_JURY_REGISTRATION_STARTED": "Jury members cannot register competitors once the competition has started.",
    "ERR_COMPETITOR_ALREADY_REGISTERED": "A competitor with these demographic details is already registered for this competition.",
    # admin.py — user CRUD
    "ERR_CANNOT_DELETE_SELF": "You cannot delete your own admin account.",
    "ERR_USERNAME_REQUIRED": "Username is required.",
    "ERR_USERNAME_TAKEN": "User with this username already exists.",
    "ERR_JURY_ONLY_COMPETITOR": "Jury members can only register competitor accounts.",
    "ERR_ADMIN_CLI_ONLY": "Administrator accounts can only be generated directly on the server command line (CLI).",
    "ERR_JURY_COMPETITION_REQUIRED": "Assign the jury member to at least one competition.",
    "ERR_FILE_REQUIRED": "No file uploaded.",
    "ERR_FILE_INVALID": "Failed to read uploaded file.",
    "ERR_CSV_PARSE_FAILED": "Failed to parse CSV file.",
    "ERR_CSV_MISSING_COLUMN": "CSV missing required column: {column}",
    # admin.py — backups
    "ERR_INVALID_PATH": "Invalid path",
    "ERR_NO_AUTO_BACKUP_DELETE": "Auto-backups cannot be deleted manually.",
    # admin.py — user edit
    "ERR_JURY_CANNOT_EDIT_ADMIN": "Jury members cannot edit administrator or other jury accounts.",
    "ERR_JURY_CANNOT_CHANGE_ROLE_PASSWORD": "Jury members cannot change roles, passwords, or jury assignments.",
    "ERR_CANNOT_EDIT_STARTED": "Cannot edit user: The assigned competition has already started.",
    "ERR_CANNOT_CHANGE_ROLE_ADMIN": "The administrator role cannot be given to or taken from an account.",
    "ERR_CANNOT_ASSIGN_STARTED": "Cannot assign user to a competition that has already started.",
    "ERR_CANNOT_RESET_STARTED": "Cannot reset password: The assigned competition has already started.",
    "ERR_CANNOT_RESET_OWN_PASSWORD": "You cannot reset your own password here. Run setup-admin on the server to replace the administrator credentials.",
    # admin.py — ZIP download
    "ERR_SCORES_NOT_FINALIZED": "Scores must be finalized before downloading.",
    "ERR_STAGE_MISMATCH": "Stage does not belong to this challenge.",
    "ERR_STAGE_NOT_FINISHED": "Submissions cannot be downloaded until this stage has finished.",
    "ERR_COMPETITION_NOT_FINISHED": "Submissions cannot be downloaded until the competition has finished.",
    # admin.py — general
    "ERR_NOT_FOUND": "Not found.",
    # challenges.py — CRUD
    "ERR_NOT_REGISTERED": "Access denied. You are not registered for this competition.",
    "ERR_CHALLENGE_NOT_FOUND": "Challenge not found.",
    "ERR_DATETIME_REQUIRED": "Competition start time and end time are required.",
    "ERR_ALREADY_FINALIZED": "Competition is already finalized.",
    "ERR_COMPETITION_NOT_ENDED": "Finalizing is possible after the deadline and its grace period.",
    "ERR_NO_COMPETITORS": "Cannot finalize a competition with no competitors.",
    # challenges.py — stages
    "ERR_NOT_FINALIZED": "Stage must be finalized before toggling reveal.",
    "ERR_STAGE_NOT_ENDED": "Finalizing is possible after the stage deadline and its grace period.",
    "ERR_INVALID_DATE_FORMAT": "Invalid date format.",
    "ERR_INVALID_DATE_RANGE": "End time must be after start time.",
    "ERR_INVALID_TIMEZONE": "Timezone must be a valid IANA timezone name.",
    "ERR_STAGE_OUT_OF_COMPETITION_BOUNDS": "Stage time must be within the competition timeframe.",
    # challenges.py — import/upload
    "ERR_INVALID_UPLOAD_FORMAT": "Only ZIP files uploaded as multipart/form-data are supported.",
    "ERR_NO_DATA_PROVIDED": "No data provided.",
    "ERR_INVALID_ARCHIVE": "Invalid or corrupt ZIP archive.",
    "ERR_INVALID_IMPORT_DATA": "The import data is invalid.",
    # challenges.py — manual points (shared with leaderboard.py)
    "ERR_MISSING_MANUAL_POINTS": "Cannot finalize. A competitor is missing manual points for a task.",
    "ERR_EDITING_BLOCKED": "Cannot modify manual points.",
    "ERR_REASON_REQUIRED": "A justification reason is mandatory.",
    "ERR_TASK_NOT_IN_CHALLENGE": "Task does not belong to this challenge.",
    "ERR_NO_SUBMISSIONS": "Only competitors with submissions can be assigned manual points.",
    # submissions.py
    "ERR_NO_FILE_UPLOADED": "No file uploaded.",
    "ERR_INVALID_FILE_TYPE": "Invalid file type.",
    "ERR_FILE_TOO_LARGE": "The file exceeds the maximum allowed size.",
    "ERR_PARSING_FAILED": "Invalid notebook file.",
    "ERR_CHALLENGE_INACTIVE": "This challenge is currently inactive.",
    "ERR_CHALLENGE_ARCHIVED": "This competition has been archived and no longer accepts submissions.",
    "ERR_COMPETITION_FROZEN": "This competition is currently frozen. Submissions are temporarily blocked.",
    "ERR_COMPETITION_FINALIZED": "Submissions are disabled for finalized competitions.",
    "ERR_STAGE_NOT_STARTED": "The stage has not started yet.",
    "ERR_STAGE_DEADLINE_PASSED": "The deadline for the stage has passed.",
    "ERR_COMPETITION_NOT_STARTED": "This competition has not started yet.",
    "ERR_COMPETITION_ENDED": "This competition has ended and no longer accepts submissions.",
    "ERR_AST_RULE_FAILED": "Notebook execution rules violated.",
    "ERR_SUBMIT_LOCKED": "Another submission is being processed. Please wait.",
    "ERR_DAILY_LIMIT_REACHED": "Daily limit for this task reached.",
    "ERR_QUEUE_UNAVAILABLE": "Submission queue is temporarily unavailable. Please try again.",
    "ERR_QUEUE_FULL": "Too many evaluations are waiting. Please try again in a few minutes.",
    "ERR_TOO_MANY_ACTIVE_RUNS": "You already have the most runs waiting or running at once. Submit again when one of them finishes.",
    "ERR_SERVICE_BUSY": "The server is busy. Please try again in a few seconds.",
    "ERR_EVALUATIONS_PENDING": "Submissions are still waiting to be scored. Finalizing is possible once they are scored.",
    "ERR_FINAL_SELECTION_OPEN": "Competitors can still choose their final submissions. Finalizing is possible after that.",
    "ERR_SUBMISSIONS_LOCKED": "Submissions are locked because the competition has been finalized.",
    "ERR_SELECTION_WINDOW_CLOSED": "The final selection window for this stage has closed.",
    "ERR_SUBMISSION_LATE": "Cannot select a submission created after the stage deadline.",
    "ERR_NO_COMPLETED_SUBMISSIONS": "No completed submissions found for this user/task.",
    # tasks.py — create / update task
    "ERR_BASELINE_REQUIRED": "Baseline notebook is required.",
    "ERR_INVALID_METRIC_NAME": "Invalid metric name.",
    "ERR_INVALID_METRIC_CONFIG": "Invalid metrics configuration.",
    "ERR_INVALID_SELECTED_CELLS": "Each selected cell must be an object with id, type, and source.",
    "ERR_NO_CODE_CELLS": (
        "No code cells to submit: solution.ipynb must hold the code that made your result, "
        "with at least one code cell selected."
    ),
    "ERR_POINTS_INVALID": "Points must be a number with at most 2 decimal places.",
    "ERR_POINTS_OUT_OF_BOUNDS": "Points must be between 0 and 100.",
    "ERR_INVALID_STAGE_ID": "Invalid stage_id for this challenge.",
    "ERR_STAGE_REQUIRED": "Task must be assigned to a stage when the competition has stages.",
    "ERR_STAGE_HAS_TASKS": (
        "This stage still has tasks. Move them to another stage or delete them, then delete "
        "the stage."
    ),
    "ERR_FIRST_STAGE_AFTER_START": (
        "The competition has started, so it cannot get its first stage: its tasks would move "
        "into a new window."
    ),
    "ERR_TOO_MANY_FILES": "You can upload a maximum of 5 files per task.",
    "ERR_INVALID_LABELS_SCHEMA": "Invalid labels.parquet schema.",
    "ERR_LABELS_PARSE_FAILED": "Failed to parse labels.parquet.",
    # tasks.py — move
    "ERR_CANNOT_MOVE_FINALIZED": "Cannot move task -- source stage is finalized",
    "ERR_CANNOT_MOVE_ENDED": "Cannot move task -- source stage has ended",
    "ERR_CANNOT_MOVE_HAS_MANUAL_POINTS": "Cannot move task -- submissions have manual points assigned",
    # tasks.py — worker routes
    "ERR_EVALUATOR_SCRIPT_INVALID": "Evaluator script validation failed.",
    "ERR_EVALUATOR_SELF_TEST_FAILED": "The evaluator failed its self-test.",
    "ERR_UNAUTHORIZED": "Unauthorized",
    "ERR_INVALID_REQUEST_BODY": "Request must be JSON",
    "ERR_PAYLOAD_TOO_LARGE": "Request payload too large",
    "ERR_INVALID_STATUS": "Invalid status value.",
    "ERR_INVALID_EXECUTION_TIME": "execution_time_ms must be a finite non-negative number",
    "ERR_SUBMISSION_KILLED": "Submission was killed and can no longer be updated by worker reports.",
    "ERR_STALE_WORKER_ATTEMPT": "Worker report does not match the active submission attempt.",
    "ERR_WORKER_AUTH_UNAVAILABLE": "Worker authentication is temporarily unavailable.",
    "ERR_INVALID_FILENAME": "Invalid filename",
    # submissions.py — kill / queue
    "ERR_SUBMISSION_NOT_SELECTABLE": "Only a completed submission can be selected as final.",
    "ERR_SUBMISSION_NOT_KILLABLE": "Submission is not in a killable state. Only queued or running submissions can be killed.",
    "ERR_SUBMISSION_KILL_DENIED": "You do not have permission to kill this submission.",
    # tasks.py — misc
    "ERR_FILE_NOT_FOUND": "File not found in task metadata.",
    "ERR_NOT_AVAILABLE": "Access denied or task not available yet.",
    "ERR_FORBIDDEN": "Only administrators are allowed to configure custom environments.",
    "ERR_TASK_NOT_FOUND": "Task not found.",
    # tasks.py — problem registry (strict evaluation-readiness blocking)
    "ERR_TASK_FILE_SYNC_FAILED": "Task resource files could not be synchronized to the evaluation worker.",
    "ERR_BASELINE_FAILED": "The baseline evaluation failed. The task is not ready.",
    "ERR_TASK_NOT_READY": "This task is not ready for submissions yet.",
    "ERR_TASK_LIMIT_REACHED": "Task limit reached.",
    # environment.py — nanoColab environments
    "ERR_NANOCOLAB_DISABLED": "Workspaces are not available on this platform.",
    "ERR_NANOCOLAB_UNAVAILABLE": "The workspace service is unavailable. Please try again shortly.",
    "ERR_ENVIRONMENT_NOT_ENABLED": "This task has no workspace.",
    "ERR_ENVIRONMENT_SYNC_FAILED": "The workspaces could not be synchronised with nanoColab.",
    "ERR_ENVIRONMENT_LOCKED": "The workspaces are published, so this can no longer change.",
    "ERR_ENVIRONMENT_FROZEN": "The environment and compute are frozen: the stage has started or its workspaces are published.",
    "ERR_ENVIRONMENT_NOT_OPEN": "The workspace is not open right now.",
    "ERR_ENVIRONMENT_PREPARING": "The workspace is being prepared. Please try again shortly.",
    "ERR_ENVIRONMENT_FULL": "The workspaces have no free places left.",
    "ERR_ENVIRONMENT_TOO_MANY_TASKS": "The workspaces have too many tasks: they read back one file per notebook task and two per file task.",
    "ERR_ENVIRONMENT_OVERLAP": "Two stages would have workspaces open at the same time, counting the grace period after each end. A student has one workspace at a time.",
    "ERR_ENVIRONMENT_PACKAGE_EMPTY": "There are no task files to package for the workspaces.",
    "ERR_ENVIRONMENT_PACKAGE_TOO_LARGE": "The workspace package would be {detail}, over the {limit} limit.",
    "ERR_ENVIRONMENT_PACKAGE_FAILED": "The task files could not be prepared for the workspaces.",
    "ERR_INVALID_WORKSPACE_PROFILE": "Choose a machine from the list.",
    "ERR_INVALID_GPU_TYPE": "Choose a GPU from the list.",
    "ERR_GPU_TYPE_NO_WORKER": "No live evaluation worker has this GPU.",
    "ERR_INVALID_PYTHON_VERSION": "Choose one of the offered Python versions.",
    "ERR_ENVIRONMENT_REQUIREMENTS_INVALID": "The Python requirements cannot be installed.",
    "ERR_ENVIRONMENT_RESOLVE_UNAVAILABLE": "The package index could not be reached to check the requirements. Please try again shortly.",
    "ERR_ENVIRONMENT_NOT_READY": "The Python environment for this task is not built yet. Please try again once it is ready.",
    "ERR_ENVIRONMENT_BUILD_FAILED": "The Python environment could not be built. Change the requirements or build it again.",
    "ERR_ENVIRONMENT_DIGEST_MISMATCH": "nanoColab runs a different image in these workspaces than notebook runs use, so runs wait until both match again.",
    "ERR_NOTEBOOK_MODE_UNAVAILABLE": "Notebook tasks need nanoColab, which this platform does not use. Use file tasks.",
    "ERR_INVALID_WORKSPACE_SIZE": "The storage per student is outside the allowed range.",
    "ERR_INVALID_ARCHIVE_DATE": "Keep archives until a date after the competition ends, at most 365 days later.",
    "ERR_TASK_FILES_LOCKED": "The workspaces are published, so the task's public files are locked.",
    "ERR_HF_ZIP_TOO_LARGE": "The Hugging Face ZIP exceeds the size limit.",
    "ERR_HF_ZIP_INVALID": "The Hugging Face ZIP cannot be used: {detail}",
    "ERR_HF_FOLDER_CONFLICT": "The folder {folder} is also in the task {detail} with different files. Tasks that share workspaces need identical copies.",
    "ERR_HF_ZIP_MISSING": "The task's Hugging Face ZIP is missing on the server. Upload it again.",
    "ERR_HF_DATA_SYNC_FAILED": "The task's Hugging Face data could not be prepared on the evaluation worker.",
    # Streamed task data uploads
    "ERR_UPLOAD_INTERRUPTED": "The upload was interrupted. Please try again.",
    "ERR_UPLOAD_LENGTH_REQUIRED": "The upload needs its size (a Content-Length header).",
    "ERR_UPLOAD_CONTENT_TYPE": "Send the file itself as the upload body (application/octet-stream).",
    "ERR_UPLOAD_STORE_BUSY": "Another change to this task's files is being saved. Please try again in a few seconds.",
    "ERR_UPLOAD_NO_SPACE": "The server does not have enough free disk space for this file ({limit} free).",
    "ERR_TASK_LABELS_MISSING": "The task has no labels.parquet.",
    "ERR_BASELINE_SUBMISSION_MISSING": "The file task has no baseline_submission.parquet.",
    "ERR_BASELINE_SUBMISSION_MISMATCH": "The stored baseline_submission.parquet does not match the new labels.parquet: {detail} Upload a matching baseline.",
    "ERR_TASK_FOLDER_TAKEN": "Another task of this stage or competition already uses this folder name.",
    "ERR_TASK_FOLDER_INVALID": "Use lowercase letters, digits and hyphens, at most 40 characters, and not models or datasets.",
    "ERR_EXTENSION_TOO_LATE": "The end and its grace period have passed, so it can no longer be extended.",
    "ERR_TIMES_LOCKED": (
        "The start and end are fixed once it starts or its workspaces are published; "
        "use Extend to move the end later."
    ),
    "ERR_STAGE_LOCKED": "A stage cannot be deleted once it starts or its workspaces are published.",
    # Task evaluation modes and workspace submissions
    "ERR_TASK_MODE_LOCKED": "The evaluation mode cannot change once a competitor has submitted.",
    "ERR_NOTEBOOK_RUNS_UNAVAILABLE": "This platform has no evaluation workers, so notebook tasks cannot run; only file tasks are available.",
    "ERR_TASK_MODE_MISMATCH": "This task does not accept this kind of submission.",
    "ERR_WORKSPACE_FILE_MISSING": "{file} of {folder}/ is not ready to submit yet. In JupyterLab, press Run and submit: {folder}, wait for Ready, then Submit again.",
    "ERR_WORKSPACE_NOTEBOOK_MISSING": "solution.ipynb of {folder}/ is not ready to submit yet. In JupyterLab, press Run and submit: {folder}, wait for Ready, then Submit again.",
    "ERR_WORKSPACE_FILE_TOO_LARGE": "The file exceeds the {limit} limit.",
    "ERR_WORKSPACE_EXPORT_UNAVAILABLE": "Your workspace files cannot be read right now. Please try again shortly.",
    "ERR_WORKSPACE_EXPORT_INTEGRITY": "The file changed or was damaged while it was read. Please try again.",
    "ERR_WORKSPACE_ARCHIVE_PURGED": "The workspace was deleted after its retention period.",
    "ERR_WORKSPACE_KEPT_CLOSED": "The organisers are keeping this workspace closed. Ask them to release it.",
    "ERR_WORKSPACE_NOT_RUNNING": "The workspace is not running. Open it first.",
    "ERR_WORKSPACE_BUSY": "The workspace is starting or restarting. Please try again shortly.",
    "ERR_STAFF_ACCESS_NOT_FOUND": "This staff access has already ended.",
    "ERR_STAFF_ACCESS_LIMIT": "Staff access is at its limit for this workspace or for you (at most {limit} at once).",
    "ERR_WORKSPACE_NOT_OPENED": "The student has not opened a workspace yet.",
    "ERR_WORKSPACE_STOP_INCOMPLETE": "The workspace is kept closed, but its server has not stopped yet. Stop it again in a moment.",
    "ERR_BULK_CONFIRM_MISMATCH": "Type the number of selected workspaces ({count}) to confirm.",
    "ERR_TASK_NOT_WORKSPACE_BACKED": "This task has no published workspaces.",
    "ERR_SUBMISSION_FILE_INVALID": "The submission file cannot be scored: {detail}",
    "ERR_SUBMISSION_DUPLICATE": "You already submitted this exact file for this task.",
    "ERR_LABELS_TOO_LARGE": "labels.parquet holds more ids than a submission can be checked against ({limit}).",
    "ERR_SUBMISSION_CHECK_FAILED": "The file could not be checked because of a platform problem. Please try again shortly.",
    "ERR_SUBMISSION_CHECK_BUSY": "Too many files are being checked right now. Please try again in a few seconds.",
    "ERR_BASELINE_SUBMISSION_INVALID": "baseline_submission.parquet cannot be scored: {detail}",
    "ERR_EMERGENCY_UPLOAD_DISABLED": "The emergency upload is turned off for this task.",
    "ERR_TASK_SCORING_LOCKED": (
        "Scoring cannot change after competitors have submitted; Rescore comes in a later release."
    ),
    "ERR_EMERGENCY_NOT_APPLICABLE": (
        "Emergency uploads apply only to tasks of a workspace round; "
        "this task takes uploads anyway."
    ),
    "ERR_WORKSPACE_NOTEBOOK_CHANGED": (
        "Your prepared files changed since this run. Review them again, "
        "or press Run and submit again."
    ),
    "ERR_WORKSPACE_TASK_UNKNOWN": "This folder is not a task of your competition in this workspace.",
    "ERR_NOTEBOOK_NO_CODE": "solution.ipynb has no code cells to submit.",
    "ERR_NANOCOLAB_SIGNATURE_INVALID": "The request is not signed by nanoColab, or too old.",
    "ERR_SUBMISSION_NOT_PREPARED": (
        "Your prepared files changed or were not made by the Run and submit button. "
        "Press it again, then Submit."
    ),
    # app.py
    "ERR_INTERNAL": "Internal server error.",
    "ERR_INTERNAL_SERVER_ERROR": "An internal server error occurred. Please try again later.",
}


def err(
    code: str, status: int = 400, message: str | None = None, **extra: Any
) -> tuple[Response, int]:
    if message is None:
        message = DEFAULT_ERROR_MESSAGES.get(code, "An error occurred.")
    response: dict[str, Any] = {"error": message, "code": code}
    response.update(extra)
    return jsonify(response), status


def format_size(num_bytes: int) -> str:
    """Render a byte limit for messages, in binary units ("50 MB", "2 GB").

    Too-large errors return it as ``limit`` so the client can show the size translated.
    """
    if num_bytes >= 1024**3 and num_bytes % 1024**3 == 0:
        return f"{num_bytes // 1024**3} GB"
    return f"{round(num_bytes / 1024**2)} MB"


def with_retry_after(result: tuple[Response, int], seconds: int) -> tuple[Response, int]:
    """Add a ``Retry-After`` header in seconds to an ``err()`` result (RFC 6585 section 4)."""
    response, _status = result
    response.headers["Retry-After"] = str(max(1, int(seconds)))
    return result


# A client refused because Redis could not answer in time retries after this
SERVICE_BUSY_RETRY_SECONDS = 5


def service_busy() -> tuple[Response, int]:
    """Redis could not answer a lock or a limit in time: nothing was done, retry soon."""
    return with_retry_after(err("ERR_SERVICE_BUSY", 503), SERVICE_BUSY_RETRY_SECONDS)
