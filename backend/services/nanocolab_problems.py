"""The one place a nanoColab refusal becomes a LavBench error: PROBLEM_TO_ERR, by problem code."""

from __future__ import annotations

import logging
from collections.abc import Callable

from flask import Response

from config import Config
from services.nanocolab_client import (
    ExportIntegrityError,
    NanoColabBusyError,
    NanoColabError,
    NanoColabUnavailableError,
)
from utils.error_utils import err, format_size, with_retry_after

logger = logging.getLogger(__name__)

ErrorResult = tuple[Response, int]
Builder = Callable[[NanoColabError], ErrorResult]
# A refused export of a file that is not ready yet is worth another try after this
EXPORT_RETRY_SECONDS = 10


def unavailable(exc: NanoColabError) -> ErrorResult:
    """nanoColab failed or refused for a reason the user cannot fix: try again shortly."""
    seconds = exc.retry_after or Config.NANOCOLAB_BUSY_RETRY_SECONDS
    return with_retry_after(err("ERR_NANOCOLAB_UNAVAILABLE", 503), seconds)


def _misconfigured(exc: NanoColabError) -> ErrorResult:
    # A key or scope problem needs an operator, so it is logged loudly
    logger.error("nanoColab refused LavBench's API key: %s %s", exc.code, exc.message)
    return unavailable(exc)


def sync_failed(exc: NanoColabError) -> ErrorResult:
    """An event write failed; the message is nanoColab's text, for admins only."""
    message = exc.message or f"nanoColab returned {exc.status}"
    return err("ERR_ENVIRONMENT_SYNC_FAILED", 502, message=message)


def _not_open(_exc: NanoColabError) -> ErrorResult:
    return err("ERR_ENVIRONMENT_NOT_OPEN", 409)


def _locked(_exc: NanoColabError) -> ErrorResult:
    return err("ERR_ENVIRONMENT_LOCKED", 409)


def _purged(_exc: NanoColabError) -> ErrorResult:
    return err("ERR_WORKSPACE_ARCHIVE_PURGED", 410)


def _profile(_exc: NanoColabError) -> ErrorResult:
    return err("ERR_INVALID_WORKSPACE_PROFILE", 422)


def _image(_exc: NanoColabError) -> ErrorResult:
    # A lost image of an unpublished environment builds again; a published one shows a sync problem
    return err("ERR_ENVIRONMENT_NOT_READY", 409)


def _python_base(_exc: NanoColabError) -> ErrorResult:
    return err("ERR_INVALID_PYTHON_VERSION", 422)


def _full(_exc: NanoColabError) -> ErrorResult:
    return err("ERR_ENVIRONMENT_FULL", 409)


def _preparing(exc: NanoColabError) -> ErrorResult:
    seconds = exc.retry_after or Config.NANOCOLAB_SYNC_INTERVAL_SECONDS
    return with_retry_after(err("ERR_ENVIRONMENT_PREPARING", 503), seconds)


def _kept_closed(_exc: NanoColabError) -> ErrorResult:
    return err("ERR_WORKSPACE_KEPT_CLOSED", 409)


def _not_running(exc: NanoColabError) -> ErrorResult:
    result = err("ERR_WORKSPACE_NOT_RUNNING", 409)
    return with_retry_after(result, exc.retry_after) if exc.retry_after else result


def _busy_workspace(exc: NanoColabError) -> ErrorResult:
    seconds = exc.retry_after or Config.NANOCOLAB_BUSY_RETRY_SECONDS
    return with_retry_after(err("ERR_WORKSPACE_BUSY", 409), seconds)


def _not_opened(_exc: NanoColabError) -> ErrorResult:
    return err("ERR_WORKSPACE_NOT_OPENED", 409)


def _staff_access_missing(_exc: NanoColabError) -> ErrorResult:
    return err("ERR_STAFF_ACCESS_NOT_FOUND", 404)


def _staff_access_limit(exc: NanoColabError) -> ErrorResult:
    limit = exc.problem.get("limit")
    return err("ERR_STAFF_ACCESS_LIMIT", 409, limit=limit if type(limit) is int else None)


def _export_unavailable(exc: NanoColabError) -> ErrorResult:
    seconds = exc.retry_after or EXPORT_RETRY_SECONDS
    return with_retry_after(err("ERR_WORKSPACE_EXPORT_UNAVAILABLE", 409), seconds)


def _integrity(_exc: NanoColabError) -> ErrorResult:
    return err("ERR_WORKSPACE_EXPORT_INTEGRITY", 502)


def file_too_large(_exc: NanoColabError | None = None) -> ErrorResult:
    limit = format_size(Config.NANOCOLAB_EXPORT_MAX_BYTES)
    return err(
        "ERR_WORKSPACE_FILE_TOO_LARGE",
        413,
        message=f"The file exceeds the {limit} limit.",
        limit=limit,
    )


def _file_missing(_exc: NanoColabError) -> ErrorResult:
    # Callers that know the file pass their own message as ``missing``
    return err("ERR_WORKSPACE_FILE_MISSING", 404)


PROBLEM_TO_ERR: dict[str, Builder] = {
    "UNAUTHENTICATED": _misconfigured,
    "INSUFFICIENT_SCOPE": _misconfigured,
    "ROUTE_NOT_FOUND": unavailable,
    "METHOD_NOT_ALLOWED": unavailable,
    "INTERNAL_ERROR": unavailable,
    "SERVICE_UNAVAILABLE": unavailable,
    "CONCURRENT_UPDATE": unavailable,
    "IDEMPOTENCY_KEY_MISSING": unavailable,
    "IDEMPOTENCY_KEY_INVALID": unavailable,
    "IDEMPOTENCY_KEY_REUSED": unavailable,
    "IDEMPOTENCY_REQUEST_IN_PROGRESS": unavailable,
    "EVENT_NOT_FOUND": unavailable,
    "EVENT_NOT_PUBLISHED": _not_open,
    "EVENT_UNPUBLISH_REFUSED": _locked,
    "EVENT_FIELDS_FROZEN": _locked,
    "EVENT_VALUE_DECREASED": _locked,
    "EVENT_STATE_CONFLICT": sync_failed,
    "EVENT_CANCELLED": _not_open,
    "EVENT_ENDED": _not_open,
    "EVENT_PURGED": _purged,
    "EVENT_CANCEL_INCOMPLETE": unavailable,
    "PROFILE_NOT_ALLOWED": _profile,
    "ATTENDANCE_LIMIT_REACHED": _full,
    "IMAGE_UNKNOWN": _image,
    "IMAGE_IS_PYTHON_BASE": _image,
    "IMAGE_NOT_FOUND": _image,
    "IMAGE_NOT_READY": _preparing,
    "IMAGE_OWNED_BY_OTHER_CLIENT": _image,
    "PYTHON_BASE_UNKNOWN": _python_base,
    "IMAGE_BUILDS_BUSY": unavailable,
    "WORKSPACE_NOT_FOUND": unavailable,
    "WORKSPACE_CLOSED": _not_open,
    "WORKSPACE_BLOCKED": _kept_closed,
    "WORKSPACE_PURGED": _purged,
    "OUTSIDE_WINDOW": _not_open,
    "SERVER_NOT_RUNNING": _not_running,
    "SERVER_STARTING": _busy_workspace,
    "SERVER_OTHER_WORKSPACE": _export_unavailable,
    "OPERATION_IN_PROGRESS": _busy_workspace,
    "OPERATIONS_BUSY": unavailable,
    # The sync sends the task folders; nanoColab not knowing one yet is a sync not yet run
    "NOT_A_TASK_FOLDER": unavailable,
    "DISK_NOT_READY": _not_opened,
    "NOTEBOOK_SERVICE_PREPARING": _preparing,
    "NOTEBOOK_SERVICE_UNAVAILABLE": unavailable,
    "STAFF_SESSION_NOT_FOUND": _staff_access_missing,
    "STAFF_SESSION_LIMIT_REACHED": _staff_access_limit,
    "EXPORT_PATH_NOT_DECLARED": _export_unavailable,
    "FILE_NOT_FOUND": _file_missing,
    "FILE_TOO_LARGE": file_too_large,
    "FILE_CHANGED": _integrity,
    "ARCHIVE_NOT_READY": _export_unavailable,
    "ARCHIVE_VERIFICATION_FAILED": _integrity,
    "ARCHIVE_STORAGE_UNAVAILABLE": unavailable,
    "EXPORTS_BUSY": unavailable,
}


def nanocolab_error(
    exc: NanoColabError,
    *,
    fallback: Builder = unavailable,
    missing: ErrorResult | None = None,
) -> ErrorResult:
    """The LavBench error for a failed call: by problem code, else by status.

    ``fallback`` answers a refusal with no known code (admin routes show nanoColab's text);
    ``missing`` answers FILE_NOT_FOUND with the file and folder the caller knows.
    """
    if isinstance(exc, NanoColabBusyError):
        return unavailable(exc)
    if isinstance(exc, ExportIntegrityError):
        return _integrity(exc)
    builder = PROBLEM_TO_ERR.get(exc.code or "")
    if builder is _file_missing and missing is not None:
        return missing
    if builder is not None:
        return builder(exc)
    # A minor release may add codes: an unknown one is treated by its status
    if isinstance(exc, NanoColabUnavailableError):
        return unavailable(exc)
    logger.warning("nanoColab refusal without a known code: %s %s", exc.status, exc.code)
    return fallback(exc)
