"""The fetch step of a workspace file submission: collect the committed run's files.

The accept stores a ``received`` row with the run and the hashes of its two files (JupyterLab's
call), or with nothing yet (LavBench's button, whose run this step reads from latest.json).
This step streams both files from the run's read-only folder, checks them against the
commitment, stores them and hands the row to the score queue. A transient nanoColab answer is
retried; a file that is gone, changed or too large refuses the row, which then uses no quota.
"""

from __future__ import annotations

import io
import json
import logging
import os
import shutil
from typing import Any

from sqlalchemy.exc import IntegrityError

from models import Submission, Task, db
from models.submission import submission_files_dir
from services import environment_service
from services.environment_package import SOLUTION_NOTEBOOK, SUBMISSION_PARQUET, export_path
from services.file_submission import (
    LATEST_JSON,
    LATEST_MAX_BYTES,
    Commitment,
    LatestRun,
    incoming_dir,
    is_duplicate,
    parse_latest,
)
from services.nanocolab_client import (
    CommitmentMismatchError,
    ExportIntegrityError,
    NanoColabClient,
    NanoColabError,
    NanoColabUnavailableError,
)
from services.scoring import new_attempt_id, send_score_job
from services.submission_status import (
    ALREADY_SUBMITTED,
    DUPLICATE,
    FAILED,
    FILE_TOO_LARGE,
    FILES_CHANGED,
    FILES_MISSING,
    NOT_PREPARED,
    QUEUED,
    RECEIVED,
    REFUSED,
    transition,
)
from utils.cache_utils import (
    FETCH_PLATFORM_ERROR_KEY,
    FETCH_QUEUE,
    SCORE_QUEUE,
    get_coordination_client,
)
from utils.dates import utcnow
from utils.sse_utils import publish_queue_update, publish_submission_status

logger = logging.getLogger(__name__)

# How long a fetch failure only an operator can fix stays flagged after the last one
PLATFORM_ERROR_TTL_SECONDS = 900
# Conflicts that clear by themselves: the server stopping, starting or archiving
_TRANSIENT_CODES = frozenset(
    {
        "SERVER_NOT_RUNNING",
        "SERVER_STARTING",
        "ARCHIVE_NOT_READY",
        "FILE_CHANGED",
        "SERVER_OTHER_WORKSPACE",
        "ARCHIVE_VERIFICATION_FAILED",
    }
)
_MESSAGES = {
    FILES_MISSING: "The files Run and submit prepared were removed before LavBench collected them.",
    FILES_CHANGED: "The files Run and submit prepared changed after they were submitted.",
    FILE_TOO_LARGE: "A file Run and submit prepared is larger than the limit.",
    NOT_PREPARED: "The task folder has no run prepared by Run and submit.",
    DUPLICATE: "This run or this exact file was already submitted for the task.",
}
# One immediate resend on a broker error: the watchdog sends a lost fetch again later
_PUBLISH_RETRY_POLICY = {"max_retries": 1, "interval_start": 0, "interval_step": 0}


class FetchRetryError(Exception):
    """A transient failure: the fetch is retried, after ``retry_after`` seconds at least."""

    def __init__(self, reason: str, retry_after: int | None = None) -> None:
        super().__init__(reason)
        self.retry_after = retry_after


class FetchPlatformError(Exception):
    """nanoColab refused for a reason only an operator can fix; the row stays received."""


class _RefusedError(Exception):
    """A refusal of the row: its failure code, its log line and the values its text fills in."""

    def __init__(
        self, code: str, line: str | None = None, refusal: dict[str, Any] | None = None
    ) -> None:
        line = line or f"Error: {_MESSAGES[code]} It does not count toward your submission limit."
        super().__init__(line)
        self.code, self.line, self.refusal = code, line, refusal


def _already_submitted(earlier: Submission) -> _RefusedError:
    """A button press for a run LavBench already accepted, naming that submission."""
    return _RefusedError(
        ALREADY_SUBMITTED,
        f"This run was already submitted as submission {earlier.id}."
        " This entry does not count toward your submission limit.",
        {"submission_id": str(earlier.id)},
    )


def current_refusal(submission: Submission) -> dict[str, Any] | None:
    """A refusal as shown now: an already-submitted run names its submission's status today,
    which only the detail reads, so a list never shows a stale one."""
    refusal: dict[str, Any] | None = (submission.workspace_meta or {}).get("refusal")
    if submission.failure_code != ALREADY_SUBMITTED or not refusal:
        return refusal
    status = (
        db.session.query(Submission.status)
        .filter(Submission.id == refusal["submission_id"])
        .scalar()
    )
    return {**refusal, "status": status}


def send_fetch_job(submission: Submission) -> bool:
    """Queue the fetch of a received row under its attempt id; False when the send failed."""
    from tasks import fetch_submission

    try:
        fetch_submission.apply_async(
            args=[str(submission.id)],
            queue=FETCH_QUEUE,
            priority=submission.queue_priority or 0,
            task_id=submission.celery_task_id,
            retry_policy=_PUBLISH_RETRY_POLICY,
        )
    except Exception:
        logger.exception(
            "Could not queue the fetch of submission %s; the watchdog sends it again",
            submission.id,
        )
        return False
    return True


def _classify(exc: NanoColabError, missing: str, too_large: str) -> Exception:
    """The fetch's reading of a failed export (contract 2.3.0, section 3)."""
    if isinstance(exc, CommitmentMismatchError):
        return _RefusedError(FILES_CHANGED)
    if exc.code == "FILE_NOT_FOUND":
        return _RefusedError(missing)
    if exc.code == "FILE_TOO_LARGE":
        return _RefusedError(too_large)
    transient = (
        isinstance(exc, (NanoColabUnavailableError, ExportIntegrityError))
        or exc.retry_after is not None
        or exc.code in _TRANSIENT_CODES
    )
    if transient:
        return FetchRetryError(f"nanoColab answered {exc.status} {exc.code}", exc.retry_after)
    return FetchPlatformError(f"nanoColab refused the export: {exc.status} {exc.code}")


def _client() -> NanoColabClient:
    client = NanoColabClient.from_config()
    if client is None:
        raise FetchPlatformError("nanoColab is not configured")
    return client


def _read_latest(client: NanoColabClient, source: environment_service.WorkspaceSource) -> LatestRun:
    target = io.BytesIO()
    try:
        client.export_raw(
            source.workspace_id,
            source.subject,
            export_path(source.folder, LATEST_JSON),
            target,
            LATEST_MAX_BYTES,
        )
    except NanoColabError as exc:
        raise _classify(exc, NOT_PREPARED, NOT_PREPARED) from exc
    latest = parse_latest(target.getvalue())
    if latest is None:
        raise _RefusedError(NOT_PREPARED)
    return latest


def _fetch(
    client: NanoColabClient,
    source: environment_service.WorkspaceSource,
    filename: str,
    run_id: str,
    committed: tuple[int, str],
    directory: str,
) -> environment_service.ExportedFile:
    from config import Config

    local = os.path.join(directory, filename)
    try:
        with open(local, "wb") as target:
            got = client.export_raw(
                source.workspace_id,
                source.subject,
                export_path(source.folder, filename),
                target,
                Config.NANOCOLAB_EXPORT_MAX_BYTES,
                run_id,
                committed,
            )
    except NanoColabError as exc:
        raise _classify(exc, FILES_MISSING, FILE_TOO_LARGE) from exc
    except OSError as exc:
        # A full or failing upload disk clears when an operator frees it
        raise FetchRetryError(f"Could not store {filename}: {exc}") from exc
    size, sha256 = int(got["size"]), str(got["sha256"])
    return environment_service.ExportedFile(local, size, sha256, got.get("source"), None)


def _commitment(submission: Submission) -> Commitment | None:
    meta = submission.workspace_meta or {}
    if not submission.workspace_run_id or not submission.artifact_sha256:
        return None
    return Commitment(
        str(submission.artifact_sha256),
        int(submission.artifact_size or 0),
        str(submission.notebook_sha256),
        int(meta.get("notebook_size") or 0),
    )


def _claim_run(
    submission_id: Any, attempt_id: str, user_id: Any, task: Task, latest: LatestRun
) -> bool:
    """Record the run latest.json names on a button submission; False when stale.

    Under the user's row lock, like the accept, so a run or Parquet is never counted twice.
    """
    from services.submission_service import lock_user

    lock_user(user_id)
    sha256 = latest.commitment.parquet_sha256
    _refuse_taken_run(user_id, task, latest.run_id)
    if is_duplicate(user_id, task, sha256):
        db.session.rollback()
        raise _RefusedError(DUPLICATE)
    try:
        applied = transition(
            submission_id,
            RECEIVED,
            from_statuses=(RECEIVED,),
            attempt_id=attempt_id,
            fields={
                "workspace_run_id": latest.run_id,
                "artifact_sha256": sha256,
                "artifact_size": latest.commitment.parquet_size,
                "notebook_sha256": latest.commitment.notebook_sha256,
                "workspace_meta": {
                    "notebook_size": latest.commitment.notebook_size,
                    "prepared_at": latest.prepared_at,
                },
            },
        )
    except IntegrityError:
        # The unique index refuses the update when another submission stored the run meanwhile
        db.session.rollback()
        _refuse_taken_run(user_id, task, latest.run_id)
        raise _RefusedError(DUPLICATE) from None
    if not applied:
        db.session.rollback()
        return False
    db.session.commit()
    return True


def _refuse_taken_run(user_id: Any, task: Task, run_id: str) -> None:
    """Refuse a run another submission holds: an accepted one as already submitted, naming it,
    a refused one as a duplicate."""
    from services.submission_service import run_submission

    earlier = run_submission(user_id, task, run_id)
    if earlier is None:
        return
    refused = (
        _already_submitted(earlier)
        if earlier.detailed_status != REFUSED
        else _RefusedError(DUPLICATE)
    )
    db.session.rollback()
    raise refused


def _queue(
    submission_id: Any,
    attempt_id: str,
    parquet: environment_service.ExportedFile,
    notebook: environment_service.ExportedFile,
) -> str:
    """Move the files into place and hand the row to the score queue."""
    target = submission_files_dir(submission_id)
    os.makedirs(target, exist_ok=True)
    artifact = os.path.join(target, SUBMISSION_PARQUET)
    notebook_path = os.path.join(target, SOLUTION_NOTEBOOK)
    # Atomic, so a second delivery of the same run writes the same bytes over these
    os.replace(parquet.path, artifact)
    os.replace(notebook.path, notebook_path)
    submission = db.session.get(Submission, submission_id)
    meta = dict((submission.workspace_meta if submission else None) or {})
    meta.update({"source": parquet.source, "fetched_at": utcnow().isoformat() + "Z"})
    score_attempt = new_attempt_id("score", submission_id)
    if not transition(
        submission_id,
        QUEUED,
        from_statuses=(RECEIVED,),
        detailed_status=QUEUED,
        attempt_id=attempt_id,
        fields={
            "artifact_path": artifact,
            "notebook_path": notebook_path,
            "workspace_meta": meta,
            "queued_at": utcnow(),
            "celery_task_id": score_attempt,
            "queue_name": SCORE_QUEUE,
        },
    ):
        db.session.rollback()
        ended = db.session.get(Submission, submission_id)
        # Ended while its files moved in (staff or the student stopped it): nothing reads them.
        # A row another attempt still fetches or already queued keeps them
        if ended is None or (ended.status != RECEIVED and ended.artifact_path is None):
            shutil.rmtree(target, ignore_errors=True)
        return "stale"
    db.session.commit()
    queued = db.session.get(Submission, submission_id)
    # A lost score message is sent again by the watchdog, as for any queued row
    problem = send_score_job(queued) if queued is not None else None
    if problem is not None:
        logger.warning("The score job of fetched submission %s was not sent", submission_id)
    publish_submission_status(submission_id, QUEUED)
    publish_queue_update()
    return QUEUED


def _refuse(submission_id: Any, attempt_id: str, refused: _RefusedError) -> str:
    fields: dict[str, Any] = {"failure_code": refused.code}
    if refused.refusal is not None:
        fields["workspace_meta"] = {"refusal": refused.refusal}
    if not transition(
        submission_id,
        FAILED,
        from_statuses=(RECEIVED,),
        detailed_status=REFUSED,
        attempt_id=attempt_id,
        fields=fields,
    ):
        db.session.rollback()
        return "stale"
    submission = db.session.get(Submission, submission_id)
    if submission is not None:
        line = refused.line
        submission.logs = f"{submission.logs}\n{line}" if submission.logs else line
    db.session.commit()
    # A burst of missing files points at a platform bug, so each one is logged
    logger.warning("Fetch refused submission %s: %s", submission_id, refused.code)
    publish_submission_status(submission_id, FAILED)
    publish_queue_update()
    return FAILED


def record_platform_error(reason: str) -> None:
    """Flag a fetch failure only an operator can fix, for the admin system status."""
    r = get_coordination_client()
    if r is None:
        return
    try:
        value = json.dumps({"reason": reason, "at": utcnow().isoformat() + "Z"})
        r.set(FETCH_PLATFORM_ERROR_KEY, value, ex=PLATFORM_ERROR_TTL_SECONDS)
    except Exception as e:
        logger.warning("Could not flag the fetch failure: %s", e)


def run_fetch_step(submission_id: Any, attempt_id: str) -> str:
    """Fetch one received row's files for its current attempt; a stale attempt does nothing.

    Raises ``FetchRetryError`` for a transient failure and ``FetchPlatformError`` for one an
    operator must fix; both leave the row received.
    """
    from utils.cache_utils import record_attempt_claimed

    submission = db.session.get(Submission, submission_id)
    if submission is None or (submission.status, submission.celery_task_id) != (
        RECEIVED,
        attempt_id,
    ):
        db.session.rollback()
        return "stale"
    # Each delivery, a retry included, restarts the claim the watchdog reads
    record_attempt_claimed(attempt_id)
    task = submission.task
    source = environment_service.workspace_source(task, submission.user_id)
    if not isinstance(source, environment_service.WorkspaceSource):
        db.session.rollback()
        raise FetchPlatformError("The task has no published workspace for this student")
    user_id, run_id, commitment = (
        submission.user_id,
        submission.workspace_run_id,
        _commitment(submission),
    )
    # No transaction stays open while nanoColab streams
    db.session.commit()
    client = _client()
    directory = incoming_dir()
    try:
        if run_id is None or commitment is None:
            latest = _read_latest(client, source)
            if not _claim_run(submission_id, attempt_id, user_id, task, latest):
                return "stale"
            run_id, commitment = latest.run_id, latest.commitment
        parquet = _fetch(
            client,
            source,
            SUBMISSION_PARQUET,
            run_id,
            (commitment.parquet_size, commitment.parquet_sha256),
            directory,
        )
        notebook = _fetch(
            client,
            source,
            SOLUTION_NOTEBOOK,
            run_id,
            (commitment.notebook_size, commitment.notebook_sha256),
            directory,
        )
        environment_service.audit_exports(source, [parquet, notebook])
        return _queue(submission_id, attempt_id, parquet, notebook)
    except _RefusedError as exc:
        return _refuse(submission_id, attempt_id, exc)
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def resend_fetch(submission_id: Any, attempt_id: str | None) -> bool:
    """Send a stalled fetch again under a new attempt; the old one, if it ever runs, is stale."""
    new_attempt = new_attempt_id("fetch", submission_id)
    if not transition(
        submission_id,
        RECEIVED,
        from_statuses=(RECEIVED,),
        attempt_id=attempt_id,
        fields={"celery_task_id": new_attempt},
    ):
        db.session.rollback()
        return False
    db.session.commit()
    submission = db.session.get(Submission, submission_id)
    return submission is not None and send_fetch_job(submission)
