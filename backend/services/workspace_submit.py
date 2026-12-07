"""Submit what Run and submit prepared: one path for LavBench's button and JupyterLab's."""

from __future__ import annotations

import shutil
import uuid
from dataclasses import dataclass
from typing import Any

from flask import Response
from pydantic import ValidationError

from models import Submission, Task, User, db
from models.environment import Workspace
from models.submission import ORIGIN_WORKSPACE
from schemas.submission import SelectedCellsSchema
from services import environment_service
from services.environment_package import SOLUTION_NOTEBOOK, SUBMISSION_PARQUET
from services.file_submission import (
    ParquetRules,
    Prepared,
    SubmissionFiles,
    check_submission_parquet,
    incoming_dir,
    parquet_rules,
    prepared_by_run,
    read_notebook,
)
from services.submission_service import (
    create_submission,
    file_precheck,
    runs_left,
    submission_gate,
)
from services.submission_status import INFRA_FAILURE
from utils.cache_utils import LockUnavailableError, renewing_lock
from utils.dates import iso_z, utcnow
from utils.error_utils import err, service_busy, with_retry_after
from utils.ipynb import notebook_cells, preview_cells

ErrorResult = tuple[Response, int]

# Renewed while the request works, so a crashed worker frees it within a minute
SUBMIT_LOCK_TTL = 60
SUBMIT_RETRY_SECONDS = 10


def submit_lock(user_id: Any, task: Task) -> str:
    """One submit at a time per user and task, so a run is checked and stored once."""
    return f"submit:user_{user_id}:task_{task.id}"


def busy_lock() -> ErrorResult:
    return with_retry_after(err("ERR_SUBMIT_LOCKED", 429), SUBMIT_RETRY_SECONDS)


def precheck(task: Task, user_id: Any, role: str, sha256: str) -> ErrorResult | None:
    """Quota and duplicate from the hash, then end the transaction before the slow steps."""
    refused = file_precheck(task, task.challenge, user_id, role, sha256)
    db.session.commit()
    return refused


def parsed_notebook(path: str) -> dict[str, Any] | ErrorResult:
    problem, notebook = read_notebook(path)
    if notebook is None:
        return err("ERR_PARSING_FAILED", 400, message=f"Invalid notebook file: {problem}")
    return notebook


def submit_files(
    task: Task,
    user_id: Any,
    role: str,
    files: SubmissionFiles,
    rules: ParquetRules,
    origin: str,
    run_id: str | None = None,
) -> Submission | ErrorResult:
    """Check the Parquet with no transaction open, then queue through the one submission path."""
    invalid = check_submission_parquet(files.artifact_path, rules)
    if invalid:
        return invalid
    return create_submission(
        task, task.challenge, user_id, role, [], files=files, origin=origin, run_id=run_id
    )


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


def _earlier(user_id: Any, task: Task, run_id: str) -> Submitted | None:
    """The submission this run already made; a platform failure frees the run for a new try."""
    row: Submission | None = Submission.query.filter_by(
        user_id=user_id, task_id=task.id, workspace_run_id=run_id
    ).first()
    if row is not None and row.detailed_status == INFRA_FAILURE:
        row.workspace_run_id = None
        row = None
    # No transaction stays open into the slow export and check
    db.session.commit()
    return Submitted(row, replayed=True) if row is not None else None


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
        cells = SelectedCellsSchema(selected_cells=chosen).selected_cells
    except ValidationError:
        return err("ERR_INVALID_SELECTED_CELLS", 400)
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
    rules = parquet_rules(task)
    db.session.commit()
    metas = environment_service.export_describe(source, [SUBMISSION_PARQUET, SOLUTION_NOTEBOOK])
    if not isinstance(metas, list):
        return metas
    refused = precheck(task, user_id, role, metas[0].sha256)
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
        # LavBench's button names no run: the exported one is the key
        earlier = _earlier(user_id, task, prepared.run_id) if run_id is None else None
        if earlier is not None:
            return earlier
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
            cells=preview_cells(parsed),
            directory=directory,
        )
        result = submit_files(task, user_id, role, files, rules, ORIGIN_WORKSPACE, prepared.run_id)
        return result if isinstance(result, tuple) else Submitted(result, replayed=False)
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def submit_from_workspace(
    task: Task, user_id: Any, role: str, run_id: str | None
) -> Submitted | ErrorResult:
    """Submit the task folder's prepared files once per run: a repeated run is replayed."""
    blocked = submission_gate(task, task.challenge, user_id, role)
    if blocked:
        return blocked
    try:
        with renewing_lock(submit_lock(user_id, task), ttl=SUBMIT_LOCK_TTL, strict=True) as got:
            if not got:
                return busy_lock()
            # A retry of a known run is answered before any export
            earlier = _earlier(user_id, task, run_id) if run_id is not None else None
            if earlier is not None:
                return earlier
            submit = _submit_file_task if task.is_file_mode else _submit_notebook_task
            return submit(task, user_id, role, run_id)
    except LockUnavailableError:
        return service_busy()


def answer(
    submitted: Submitted, task: Task, user_id: Any, role: str
) -> tuple[dict[str, Any], dict[str, str]]:
    """The body and headers both submit routes send: the run, its queue and the runs left."""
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
    return body, ({"Idempotent-Replayed": "true"} if submitted.replayed else {})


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
    env = environment_service.environment_for_task(task)
    row: Workspace | None = (
        Workspace.query.filter_by(environment_id=env.id, user_id=user.id).first() if env else None
    )
    if row is None or row.workspace_id != workspace_id:
        return err("ERR_WORKSPACE_EXPORT_UNAVAILABLE", 409)
    return Student(task, user)
