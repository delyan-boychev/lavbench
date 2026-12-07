"""Submit what Run and submit prepared: one path for LavBench's button and JupyterLab's."""

from __future__ import annotations

import shutil
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from config import Config
from models import Task, User, db
from models.submission import ORIGIN_WORKSPACE
from schemas import schema_error
from schemas.submission import SelectedCellsSchema
from services import environment_service
from services.file_submission import (
    SUBMIT_LOCK_TTL,
    Commitment,
    LatestRun,
    Pending,
    Prepared,
    busy_lock,
    incoming_dir,
    parsed_notebook,
    prepared_by_run,
    submit_lock,
)
from services.nanocolab_problems import file_too_large
from services.submission_service import (
    Accepted,
    accept_submission,
    run_submission,
    runs_left,
    submission_gate,
)
from utils.cache_utils import LockUnavailableError, renewing_lock
from utils.dates import iso_z, utcnow
from utils.error_utils import ErrorResult, err, service_busy
from utils.ipynb import notebook_cells


@dataclass(frozen=True)
class WorkspaceNotebook:
    notebook: dict[str, Any]
    prepared: Prepared


def workspace_notebook(
    task: Task, user_id: Any, run_id: str | None = None
) -> WorkspaceNotebook | ErrorResult:
    """The prepared solution.ipynb of run ``run_id``, or of the newest run when None."""
    source = environment_service.workspace_source(task, user_id)
    if not isinstance(source, environment_service.WorkspaceSource):
        return source
    db.session.commit()
    if run_id is None:
        latest = environment_service.read_latest(source)
        if not isinstance(latest, LatestRun):
            return latest
        run_id = latest.run_id
    described = environment_service.export_describe(source, run_id)
    if not isinstance(described, environment_service.ExportMeta):
        return described
    directory = incoming_dir()
    try:
        fetched = environment_service.fetch_export(source, described, directory, run_id)
        if not isinstance(fetched, environment_service.ExportedFile):
            return fetched
        environment_service.audit_exports(source, [fetched])
        notebook = parsed_notebook(fetched.path)
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    if not isinstance(notebook, dict):
        return notebook
    prepared = prepared_by_run(notebook, run_id)
    if not isinstance(prepared, Prepared):
        return prepared
    return WorkspaceNotebook(notebook, prepared)


def _submit_notebook_task(
    task: Task,
    user_id: Any,
    role: str,
    run_id: str | None,
    received_at: datetime,
    deadline: datetime | None,
) -> Accepted | ErrorResult:
    # A notebook task submits the run the student reviewed or JupyterLab names, never a newer one
    if run_id is None:
        return err("ERR_WORKSPACE_NOTEBOOK_CHANGED", 409)
    blocked = submission_gate(task, task.challenge, user_id, role, received_at)
    if blocked:
        return blocked
    try:
        with renewing_lock(submit_lock(user_id, task), ttl=SUBMIT_LOCK_TTL, strict=True) as got:
            if not got:
                return busy_lock()
            loaded = workspace_notebook(task, user_id, run_id)
            if not isinstance(loaded, WorkspaceNotebook):
                return loaded
            chosen = [cell for cell in notebook_cells(loaded.notebook) if cell["type"] == "code"]
            try:
                # None at all is accept_submission's refusal, the same on every path
                cells = SelectedCellsSchema(selected_cells=chosen).selected_cells if chosen else []
            except ValidationError as exc:
                # Too many cells or characters: the limit in words JupyterLab can show as they are
                problem = schema_error(exc)
                message = problem.message if problem else None
                return err("ERR_PAYLOAD_TOO_LARGE", 413, message=message)
            return accept_submission(
                task,
                task.challenge,
                user_id,
                role,
                cells,
                origin=ORIGIN_WORKSPACE,
                run_id=run_id,
                received_at=received_at,
                deadline=deadline,
            )
    except LockUnavailableError:
        return service_busy()


def _over_export_limit(commitment: Commitment) -> bool:
    """Whether a committed file is over the export limit, so the fetch could never take it."""
    return (
        max(commitment.parquet_size, commitment.notebook_size) > Config.NANOCOLAB_EXPORT_MAX_BYTES
    )


def _submit_file_task(
    task: Task,
    user_id: Any,
    role: str,
    run_id: str | None,
    commitment: Commitment | None,
    received_at: datetime,
    deadline: datetime | None,
    source: environment_service.WorkspaceSource | None,
) -> Accepted | ErrorResult:
    # Refused now rather than accepted and then refused by the fetch
    if commitment is not None and _over_export_limit(commitment):
        return file_too_large()
    # No nanoColab call here: the fetch collects the files after the accept. The student must
    # have a workspace for the task; JupyterLab's call already found it
    if source is None:
        found = environment_service.workspace_source(task, user_id)
        if not isinstance(found, environment_service.WorkspaceSource):
            return found
    return accept_submission(
        task,
        task.challenge,
        user_id,
        role,
        [],
        files=Pending(commitment),
        origin=ORIGIN_WORKSPACE,
        run_id=run_id if commitment is not None else None,
        received_at=received_at,
        deadline=deadline,
    )


def stored_run(task: Task, user_id: Any, run_id: str | None) -> Accepted | None:
    """The replayed answer for a run already submitted, unless the platform failed it."""
    stored = run_submission(user_id, task, run_id) if run_id is not None else None
    return Accepted(stored, replayed=True) if stored is not None else None


def submit_new_run(
    task: Task,
    user_id: Any,
    role: str,
    run_id: str | None,
    *,
    received_at: datetime,
    deadline: datetime | None = None,
    commitment: Commitment | None = None,
    source: environment_service.WorkspaceSource | None = None,
) -> Accepted | ErrorResult:
    """Submit a run that is not stored yet; the caller answered a stored one first.

    JupyterLab's call brings the ``deadline`` nanoColab stops waiting at, a file task's
    ``commitment`` and the ``source`` it resolved; LavBench's button has none of them, and the
    fetch reads the newest run from latest.json.
    """
    if task.is_file_mode:
        return _submit_file_task(
            task, user_id, role, run_id, commitment, received_at, deadline, source
        )
    return _submit_notebook_task(task, user_id, role, run_id, received_at, deadline)


def submit_from_workspace(
    task: Task, user_id: Any, role: str, run_id: str | None, *, received_at: datetime
) -> Accepted | ErrorResult:
    """LavBench's button: submit what Run and submit prepared, once per run."""
    # A resend of an accepted run gets its answer even after the window closed
    stored = stored_run(task, user_id, run_id)
    if stored is not None:
        return stored
    return submit_new_run(task, user_id, role, run_id, received_at=received_at)


def answer(
    accepted: Accepted, task: Task, user_id: Any, role: str
) -> tuple[dict[str, Any], int, dict[str, str]]:
    """The body, status and headers both submit routes send: a replay is 200, a new run 202."""
    if accepted.replayed:
        message = "This run was already submitted."
    elif task.is_file_mode:
        message = "Submission received; LavBench collects your files and scores them."
    else:
        message = "Submission received and queued for execution."
    left = None
    if role == "competitor":
        # A new run's count was taken before its commit; only a replay reads it now
        left = accepted.runs_left or runs_left(user_id, task, task.challenge, utcnow())
    body = {
        "message": message,
        "submission_id": accepted.submission.id,
        "status": accepted.submission.status,
        "runs_left": left.left if left else None,
        "runs_limit": left.limit if left else None,
        "resets_at": iso_z(left.resets_at) if left else None,
    }
    if accepted.replayed:
        return body, 200, {"Idempotent-Replayed": "true"}
    return body, 202, {}


@dataclass(frozen=True)
class Student:
    """The task and student of a JupyterLab submit, as LavBench's records name them."""

    task: Task
    user: User
    source: environment_service.WorkspaceSource


def resolve(
    event_external_id: str, folder: str, external_user_id: Any, workspace_id: str
) -> Student | ErrorResult:
    """The task and student a JupyterLab submit names, checked against LavBench's own records."""
    if not environment_service.EXTERNAL_ID_RE.fullmatch(event_external_id):
        return err("ERR_WORKSPACE_TASK_UNKNOWN", 404)
    kind, _, owner_id = event_external_id.partition("-")
    query = Task.query.filter_by(folder_name=folder)
    if kind == "stage":
        query = query.filter_by(stage_id=uuid.UUID(owner_id))
    else:
        query = query.filter_by(challenge_id=uuid.UUID(owner_id), stage_id=None)
    task: Task | None = query.first()
    user: User | None = db.session.get(User, external_user_id)
    if task is None or user is None:
        return err("ERR_WORKSPACE_TASK_UNKNOWN", 404)
    # Staff never submit from a student's workspace; nanoColab turns the button off for them
    if user.role != "competitor":
        return err("ERR_ACCESS_DENIED", 403)
    source = environment_service.workspace_source(task, user.id)
    if not isinstance(source, environment_service.WorkspaceSource):
        return source
    if source.workspace_id != workspace_id:
        return err("ERR_WORKSPACE_TASK_UNKNOWN", 404)
    return Student(task, user, source)
