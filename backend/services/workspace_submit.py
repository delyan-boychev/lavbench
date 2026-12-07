"""Submit what Run and submit prepared: one path for LavBench's button and JupyterLab's."""

from __future__ import annotations

import shutil
import uuid
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError
from sqlalchemy import or_

from models import Submission, Task, User, db
from models.submission import ORIGIN_WORKSPACE
from schemas import schema_error
from schemas.submission import SelectedCellsSchema
from services import environment_service
from services.environment_package import SOLUTION_NOTEBOOK, SUBMISSION_PARQUET
from services.file_submission import (
    SUBMIT_LOCK_TTL,
    Prepared,
    SubmissionFiles,
    busy_lock,
    incoming_dir,
    parsed_notebook,
    prepared_by_run,
    submit_lock,
)
from services.submission_service import (
    create_submission,
    file_precheck,
    runs_left,
    submission_gate,
)
from services.submission_status import INFRA_FAILURE, REFUSED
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
    """The prepared solution.ipynb of the task folder; refused if another run than ``run_id``."""
    source = environment_service.workspace_source(task, user_id)
    if not isinstance(source, environment_service.WorkspaceSource):
        return source
    db.session.commit()
    described = environment_service.export_describe(source, [SOLUTION_NOTEBOOK])
    if not isinstance(described, list):
        return described
    directory = incoming_dir()
    try:
        fetched = environment_service.fetch_exports(source, described, directory)
        if not isinstance(fetched, list):
            return fetched
        environment_service.audit_exports(source, fetched)
        notebook = parsed_notebook(fetched[0].path)
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    if not isinstance(notebook, dict):
        return notebook
    prepared = prepared_by_run(notebook, None, run_id)
    if not isinstance(prepared, Prepared):
        return prepared
    return WorkspaceNotebook(notebook, prepared)


@dataclass(frozen=True)
class Submitted:
    submission: Submission
    replayed: bool


def _not_platform_failed(query: Any) -> Any:
    # Same run, same files, same verdict: a refused run is answered too, never checked again
    return query.filter(
        or_(Submission.detailed_status.is_(None), Submission.detailed_status != INFRA_FAILURE)
    )


def _accepted(user_id: Any, task: Task, run_id: str) -> Submission | None:
    """The submission this run made, unless the platform failed it."""
    row: Submission | None = _not_platform_failed(
        Submission.query.filter_by(user_id=user_id, task_id=task.id, workspace_run_id=run_id)
    ).first()
    return row


def _free_failed_run(user_id: Any, task: Task, run_id: str) -> None:
    """A platform failure gives its run back for a new try; ends the transaction."""
    Submission.query.filter_by(
        user_id=user_id, task_id=task.id, workspace_run_id=run_id, detailed_status=INFRA_FAILURE
    ).update({"workspace_run_id": None})
    db.session.commit()


def _one_click_of(user_id: Any, task: Task, parquet: str, notebook: str) -> Submission | None:
    """The run already submitted with this Parquet; a refused one only with this notebook too."""
    row: Submission | None = _not_platform_failed(
        Submission.query.filter(
            Submission.user_id == user_id,
            Submission.task_id == task.id,
            Submission.artifact_sha256 == parquet,
            Submission.workspace_run_id.is_not(None),
            # A new run with the same Parquet may pass where the old notebook was refused
            or_(
                Submission.detailed_status.is_(None),
                Submission.detailed_status != REFUSED,
                Submission.notebook_sha256 == notebook,
            ),
        )
    ).first()
    return row


def _submit_notebook_task(
    task: Task, user_id: Any, role: str, run_id: str | None
) -> Submitted | ErrorResult:
    # A notebook task submits the run the student reviewed or JupyterLab names, never a newer one
    if run_id is None:
        return err("ERR_WORKSPACE_NOTEBOOK_CHANGED", 409)
    loaded = workspace_notebook(task, user_id, run_id)
    if not isinstance(loaded, WorkspaceNotebook):
        return loaded
    chosen = [cell for cell in notebook_cells(loaded.notebook) if cell["type"] == "code"]
    try:
        # None at all is create_submission's refusal, the same on every path
        cells = SelectedCellsSchema(selected_cells=chosen).selected_cells if chosen else []
    except ValidationError as exc:
        # Too many cells or characters: the limit in words JupyterLab can show as they are
        problem = schema_error(exc)
        return err("ERR_PAYLOAD_TOO_LARGE", 413, message=problem.message if problem else None)
    result = create_submission(
        task, task.challenge, user_id, role, cells, origin=ORIGIN_WORKSPACE, run_id=run_id
    )
    return result if isinstance(result, tuple) else Submitted(result, replayed=False)


def _submit_file_task(
    task: Task, user_id: Any, role: str, run_id: str | None
) -> Submitted | ErrorResult:
    source = environment_service.workspace_source(task, user_id)
    if not isinstance(source, environment_service.WorkspaceSource):
        return source
    db.session.commit()
    metas = environment_service.export_describe(source, [SUBMISSION_PARQUET, SOLUTION_NOTEBOOK])
    if not isinstance(metas, list):
        return metas
    # LavBench's button names no run: a Parquet JupyterLab already submitted is that run
    clicked = None
    if run_id is None:
        clicked = _one_click_of(user_id, task, metas[0].sha256, metas[1].sha256)
    if clicked is not None:
        db.session.commit()
        return Submitted(clicked, replayed=True)
    refused = file_precheck(task, task.challenge, user_id, role, metas[0].sha256)
    if refused:
        return refused
    directory = incoming_dir()
    try:
        fetched = environment_service.fetch_exports(source, metas, directory)
        if not isinstance(fetched, list):
            return fetched
        environment_service.audit_exports(source, fetched)
        parquet, notebook = fetched
        parsed = parsed_notebook(notebook.path)
        if not isinstance(parsed, dict):
            return parsed
        prepared = prepared_by_run(parsed, parquet.sha256, run_id)
        if not isinstance(prepared, Prepared):
            return prepared
        # Frees the exported run if a platform failure still holds it
        _free_failed_run(user_id, task, prepared.run_id)
        # The button names no run: one already submitted is answered, never inserted twice
        accepted = _accepted(user_id, task, prepared.run_id)
        if accepted is not None:
            return Submitted(accepted, replayed=True)
        files = SubmissionFiles(
            artifact_path=parquet.path,
            artifact_sha256=parquet.sha256,
            artifact_size=parquet.size,
            notebook_path=notebook.path,
            notebook_sha256=notebook.sha256,
            workspace_meta={
                "source": parquet.source,
                "exported_at": utcnow().isoformat() + "Z",
                "artifact_size": parquet.size,
                "artifact_modified_at": parquet.modified_at,
                "notebook_size": notebook.size,
                "notebook_modified_at": notebook.modified_at,
                "prepared_at": prepared.prepared_at,
            },
            directory=directory,
        )
        # The score step checks the files; the record here only names the run
        result = create_submission(
            task,
            task.challenge,
            user_id,
            role,
            [],
            files=files,
            origin=ORIGIN_WORKSPACE,
            run_id=prepared.run_id,
        )
        return result if isinstance(result, tuple) else Submitted(result, replayed=False)
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def submit_from_workspace(
    task: Task, user_id: Any, role: str, run_id: str | None
) -> Submitted | ErrorResult:
    """Submit the task folder's prepared files once per run: a repeated run is replayed."""
    # A resend of an accepted run gets its answer even after the window closed
    accepted = _accepted(user_id, task, run_id) if run_id is not None else None
    if accepted is not None:
        return Submitted(accepted, replayed=True)
    blocked = submission_gate(task, task.challenge, user_id, role)
    if blocked:
        return blocked
    try:
        with renewing_lock(submit_lock(user_id, task), ttl=SUBMIT_LOCK_TTL, strict=True) as got:
            if not got:
                return busy_lock()
            if run_id is not None:
                _free_failed_run(user_id, task, run_id)
                # A resend that raced the first one past the check above finds it stored now
                accepted = _accepted(user_id, task, run_id)
                if accepted is not None:
                    return Submitted(accepted, replayed=True)
            submit = _submit_file_task if task.is_file_mode else _submit_notebook_task
            return submit(task, user_id, role, run_id)
    except LockUnavailableError:
        return service_busy()


def answer(
    submitted: Submitted, task: Task, user_id: Any, role: str
) -> tuple[dict[str, Any], int, dict[str, str]]:
    """The body, status and headers both submit routes send: a replay is 200, a new run 202."""
    if submitted.replayed:
        message = "This run was already submitted."
    elif task.is_file_mode:
        message = "Submission received and queued for scoring."
    else:
        message = "Submission received and queued for execution."
    left = runs_left(user_id, task, task.challenge, utcnow()) if role == "competitor" else None
    body = {
        "message": message,
        "submission_id": submitted.submission.id,
        "status": submitted.submission.status,
        "runs_left": left.left if left else None,
        "runs_limit": left.limit if left else None,
        "resets_at": iso_z(left.resets_at) if left else None,
    }
    if submitted.replayed:
        return body, 200, {"Idempotent-Replayed": "true"}
    return body, 202, {}


@dataclass(frozen=True)
class Student:
    """The task and student of a JupyterLab submit, as LavBench's records name them."""

    task: Task
    user: User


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
    return Student(task, user)
