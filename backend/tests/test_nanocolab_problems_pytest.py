"""PROBLEM_TO_ERR: each nanoColab problem code becomes one LavBench error."""

import pytest

from config import Config
from services.nanocolab_client import (
    ExportIntegrityError,
    NanoColabBusyError,
    NanoColabError,
    NanoColabUnavailableError,
)
from services.nanocolab_problems import nanocolab_error, sync_failed
from utils.error_utils import err


@pytest.mark.parametrize(
    ("code", "status", "retry_after", "expected", "answer", "retry_header"),
    [
        ("WORKSPACE_BLOCKED", 409, None, "ERR_WORKSPACE_KEPT_CLOSED", 409, None),
        ("SERVER_NOT_RUNNING", 409, 30, "ERR_WORKSPACE_NOT_RUNNING", 409, "30"),
        ("OPERATION_IN_PROGRESS", 409, 5, "ERR_WORKSPACE_BUSY", 409, "5"),
        ("SERVER_STARTING", 409, None, "ERR_WORKSPACE_BUSY", 409, "5"),
        ("ATTENDANCE_LIMIT_REACHED", 409, None, "ERR_ENVIRONMENT_FULL", 409, None),
        ("OUTSIDE_WINDOW", 409, None, "ERR_ENVIRONMENT_NOT_OPEN", 409, None),
        ("EVENT_VALUE_DECREASED", 409, None, "ERR_ENVIRONMENT_LOCKED", 409, None),
        ("NOTEBOOK_SERVICE_PREPARING", 503, 20, "ERR_ENVIRONMENT_PREPARING", 503, "20"),
        ("OPERATIONS_BUSY", 503, 30, "ERR_NANOCOLAB_UNAVAILABLE", 503, "30"),
        ("EXPORTS_BUSY", 503, 2, "ERR_NANOCOLAB_UNAVAILABLE", 503, "2"),
        ("SERVICE_UNAVAILABLE", 503, 3, "ERR_NANOCOLAB_UNAVAILABLE", 503, "3"),
        ("IDEMPOTENCY_KEY_REUSED", 422, None, "ERR_NANOCOLAB_UNAVAILABLE", 503, "5"),
        ("STAFF_SESSION_NOT_FOUND", 404, None, "ERR_STAFF_ACCESS_NOT_FOUND", 404, None),
        ("WORKSPACE_PURGED", 410, None, "ERR_WORKSPACE_ARCHIVE_PURGED", 410, None),
        ("FILE_TOO_LARGE", 413, None, "ERR_WORKSPACE_FILE_TOO_LARGE", 413, None),
        ("ARCHIVE_VERIFICATION_FAILED", 409, None, "ERR_WORKSPACE_EXPORT_INTEGRITY", 502, None),
    ],
)
def test_problem_codes_map_to_one_error(
    app, monkeypatch, code, status, retry_after, expected, answer, retry_header
):
    monkeypatch.setattr(Config, "NANOCOLAB_BUSY_RETRY_SECONDS", 5)
    error_class = NanoColabUnavailableError if status >= 500 else NanoColabError
    with app.test_request_context():
        response, got = nanocolab_error(error_class(status, "x", retry_after, code=code))
    assert (response.get_json()["code"], got) == (expected, answer)
    assert response.headers.get("Retry-After") == retry_header


def test_staff_access_limit_carries_the_limit(app):
    exc = NanoColabError(409, "x", code="STAFF_SESSION_LIMIT_REACHED", problem={"limit": 2})
    with app.test_request_context():
        response, status = nanocolab_error(exc)
    assert (status, response.get_json()["limit"]) == (409, 2)


def test_unknown_codes_fall_back_by_status(app):
    with app.test_request_context():
        unknown_5xx = nanocolab_error(NanoColabUnavailableError(503, "x", code="NEW_CODE"))
        unknown_4xx = nanocolab_error(NanoColabError(422, "Bad disk", code="VALUE_OUT_OF_LIMITS"))
        admin = nanocolab_error(
            NanoColabError(422, "Bad disk", code="VALUE_OUT_OF_LIMITS"), fallback=sync_failed
        )
    assert unknown_5xx[0].get_json()["code"] == "ERR_NANOCOLAB_UNAVAILABLE"
    assert unknown_4xx[0].get_json()["code"] == "ERR_NANOCOLAB_UNAVAILABLE"
    assert (admin[1], admin[0].get_json()["error"]) == (502, "Bad disk")


def test_local_refusals_and_a_known_missing_file(app):
    with app.test_request_context():
        busy = nanocolab_error(NanoColabBusyError(503, "full", 3))
        broken = nanocolab_error(ExportIntegrityError("short"))
        missing = err("ERR_WORKSPACE_NOTEBOOK_MISSING", 404)
        found = nanocolab_error(NanoColabError(404, "x", code="FILE_NOT_FOUND"), missing=missing)
    assert (busy[1], busy[0].headers["Retry-After"]) == (503, "3")
    assert broken[0].get_json()["code"] == "ERR_WORKSPACE_EXPORT_INTEGRITY"
    assert found is missing
