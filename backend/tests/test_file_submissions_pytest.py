"""Tests for workspace and upload submissions, JupyterLab's signed submit, checks and quotas."""

import hashlib
import io
import json
import logging
import os
import re
import time
import uuid
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from sqlalchemy import event

from config import Config
from models import (
    AuditLog,
    Environment,
    Submission,
    Task,
    Workspace,
    db,
)
from models.submission import submission_files_dir
from routes import nanocolab_hooks
from services import (
    environment_package,
    environment_service,
    file_submission,
    nanocolab_client,
    scoring,
    submission_fetch,
    submission_service,
)
from services.environment_service import environment_for_task
from services.notebook_mode import ExecutionEnvironment
from services.submission_service import (
    quota_counted,
    sent_today,
    submit_paths,
    upload_origin,
)
from services.submission_status import INFRA_FAILURE, QUEUED, RUNNING, transition
from tests.helpers.nanocolab_fake import install
from tests.helpers.task_files import LABELLED
from utils.auth_utils import generate_token
from utils.dates import utcnow
from utils.limited_launcher import SANDBOX_UNAVAILABLE_EXIT
from utils.limited_process import LimitedResult
from utils.webhook_signature import signature

FOLDER = "image-classification"
# Run and submit in JupyterLab copies the files it ran here; LavBench reads only these
SUBMITTED = f"{FOLDER}/.submission"
SOLUTION_CELLS = [
    {"cell_type": "markdown", "source": ["# Solution"], "metadata": {}},
    {
        "cell_type": "code",
        "source": ["import pandas as pd\n", "!ls"],
        "metadata": {},
        "outputs": [],
    },
]
IDS = [1, 2, 3, 4]
PREPARED_AT = "2026-12-07T14:05:00Z"


def parquet(frame: pd.DataFrame) -> bytes:
    buffer = io.BytesIO()
    frame.to_parquet(buffer, index=False)
    return buffer.getvalue()


RUN_ID = "0123456789abcdef0123456789abcdef"


def prepared(data: bytes, cells=SOLUTION_CELLS, run_id: str = RUN_ID) -> dict:
    """A notebook as Run and submit leaves it next to the Parquet ``data``."""
    run = {
        "parquet_sha256": hashlib.sha256(data).hexdigest(),
        "prepared_at": PREPARED_AT,
        "run_id": run_id,
    }
    return {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {"lavbench_submission": run},
        "cells": list(cells),
    }


GOOD = parquet(pd.DataFrame({"id": IDS, "prediction": [0, 1, 0, 1]}))
NOTEBOOK = json.dumps(prepared(GOOD)).encode()
LABELS = parquet(pd.DataFrame({"id": IDS, "label": [0, 1, 1, 1]}))


@pytest.fixture(autouse=True)
def _clean_redis(redis_flush):
    return None


@pytest.fixture(autouse=True)
def _private_uploads(monkeypatch, tmp_path):
    # Label id caches written outside a request land in Config.UPLOAD_FOLDER
    monkeypatch.setattr(Config, "UPLOAD_FOLDER", str(tmp_path / "uploads"))


@pytest.fixture
def fake(monkeypatch, tmp_path, app):
    installed = install(monkeypatch, tmp_path)
    monkeypatch.setitem(app.config, "UPLOAD_FOLDER", Config.UPLOAD_FOLDER)
    monkeypatch.setattr(nanocolab_client.time, "sleep", lambda _s: None)
    return installed


@pytest.fixture
def executed():
    with patch("tasks.execute_submission.apply_async") as mocked:
        yield mocked


@pytest.fixture(autouse=True)
def fetch_jobs():
    with patch("tasks.fetch_submission.apply_async") as mocked:
        yield mocked


@pytest.fixture
def enqueued(executed):
    # File submissions skip the workers: they go straight to the score service
    with patch("tasks.score_submission.apply_async") as mocked:
        yield mocked


def _write_task_files(task, files):
    folder = os.path.join(Config.UPLOAD_FOLDER, f"task_{task.id}")
    os.makedirs(folder, exist_ok=True)
    entries = []
    for index, (name, data, visibility) in enumerate(files):
        saved = f"{index}_{name}"
        with open(os.path.join(folder, saved), "wb") as handle:
            handle.write(data)
        entries.append(
            {
                "filename": name,
                "saved_name": saved,
                "size_bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "visibility": visibility,
            }
        )
    task.files = json.dumps(entries)


@pytest.fixture
def file_task(db_session, sample_challenge, fake):
    task = Task(
        challenge_id=sample_challenge.id,
        title="Image Classification",
        folder_name=FOLDER,
        evaluation_mode="file",
        metrics_config={"accuracy": {"weight": 1.0, "higher_is_better": True}},
    )
    db_session.add(task)
    db_session.flush()
    _write_task_files(
        task,
        [
            ("train.csv", b"id,x\n1,2\n", "public"),
            ("labels.parquet", LABELS, "hidden"),
            ("baseline_submission.parquet", GOOD, "hidden"),
        ],
    )
    db_session.commit()
    return task


@pytest.fixture
def environment(db_session, sample_challenge, fake):
    env = Environment(
        challenge_id=sample_challenge.id,
        enabled=True,
        image_id="env-ready",
        event_id="event-1",
        published_at=utcnow() - timedelta(minutes=5),
    )
    db_session.add(env)
    db_session.commit()
    return env


def _open_workspace(db_session, fake, env, user, workspace_id):
    db_session.add(Workspace(environment_id=env.id, user_id=user.id, workspace_id=workspace_id))
    db_session.commit()
    fake.workspaces[workspace_id] = {
        "external_id": f"challenge-{env.challenge_id}",
        "external_user_id": str(user.id).lower(),
        "requested_at": utcnow().isoformat(),
    }


@pytest.fixture
def workspace(db_session, fake, environment, sample_competitor):
    _open_workspace(db_session, fake, environment, sample_competitor, "ws-competitor")
    _put_prepared(fake, "ws-competitor", GOOD)
    return "ws-competitor"


def commitment(data: bytes, notebook: bytes) -> dict:
    """The four commitment members of latest.json and JupyterLab's call for one run."""
    return {
        "parquet_sha256": hashlib.sha256(data).hexdigest(),
        "parquet_size": len(data),
        "notebook_sha256": hashlib.sha256(notebook).hexdigest(),
        "notebook_size": len(notebook),
    }


def _put_prepared(fake, workspace_id, data, run_id=RUN_ID, notebook=None):
    """Lay out a run as Run and submit does: its own folder, then latest.json naming it."""
    notebook = notebook if notebook is not None else json.dumps(prepared(data, run_id=run_id))
    notebook = notebook.encode() if isinstance(notebook, str) else notebook
    fake.put_file(workspace_id, f"{SUBMITTED}/{run_id}/submission.parquet", data)
    fake.put_file(workspace_id, f"{SUBMITTED}/{run_id}/solution.ipynb", notebook)
    latest = {"run_id": run_id, "prepared_at": PREPARED_AT, **commitment(data, notebook)}
    fake.put_file(workspace_id, f"{SUBMITTED}/latest.json", json.dumps(latest).encode())


def _submit(client, headers, task, body=None):
    # Buffered, the test client closes the response as a server does, which sends the fetch
    return client.post(
        f"/api/tasks/{task.id}/submit-workspace", headers=headers, json=body, buffered=True
    )


def _student(tokens, csrf_headers):
    return csrf_headers(tokens.competitor)


def _incoming_files():
    root = os.path.join(Config.UPLOAD_FOLDER, "submission_files", ".incoming")
    return [name for _dirs, _sub, names in os.walk(root) for name in names]


def _fetched(submission_id):
    """Run the fetch step of a received row and return the row."""
    attempt = db.session.get(Submission, submission_id).celery_task_id
    submission_fetch.run_fetch_step(str(submission_id), attempt)
    db.session.expire_all()
    return db.session.get(Submission, submission_id)


def _submitted(client, headers, task):
    """Press LavBench's button and run the fetch, as the fetch worker would."""
    response = _submit(client, headers, task)
    assert response.status_code == 202, response.get_json()
    _fetched(response.get_json()["submission_id"])
    return response


def _scored(response):
    """Run the fetch and score steps of the submission a submit created and return its row."""
    assert response.status_code == 202, response.get_json()
    submission_id = response.get_json()["submission_id"]
    row = db.session.get(Submission, submission_id)
    if row.status == "received":
        row = _fetched(submission_id)
        if row.status != "queued":
            return row
    scoring.run_score_step(submission_id, row.celery_task_id)
    db.session.expire_all()
    return db.session.get(Submission, submission_id)


def _assert_refused(row, code, reason=None):
    assert (row.status, row.detailed_status, row.failure_code) == ("failed", "refused", code)
    if reason is not None:
        assert row.workspace_meta["refusal"]["reason"] == reason
    # A refused file never uses a run
    assert quota_counted(Submission.query.filter_by(id=row.id)).count() == 0


# ── Workspace submit ──


def test_submit_workspace_uses_only_the_students_own_workspace(
    client,
    tokens,
    csrf_headers,
    file_task,
    workspace,
    fake,
    enqueued,
    fetch_jobs,
    db_session,
    sample_other_competitor,
    environment,
):
    _open_workspace(db_session, fake, environment, sample_other_competitor, "ws-other")
    other = parquet(pd.DataFrame({"id": IDS, "prediction": [1, 1, 1, 1]}))
    _put_prepared(fake, "ws-other", other)
    # Paths and workspace ids from the client are ignored: both come from the server
    hostile = {"workspace_id": "ws-other", "path": "../../etc/passwd", "folder": ".."}
    response = _submit(client, _student(tokens, csrf_headers), file_task, hostile)
    assert response.status_code == 202, response.get_json()
    assert response.get_json()["status"] == "received"
    # The request reads nothing from nanoColab: the fetch queue does
    assert fake.export_requests == []
    submission = db_session.get(Submission, response.get_json()["submission_id"])
    assert (submission.origin, submission.queue_name) == ("workspace", "fetch")
    assert submission.workspace_run_id is None
    assert fetch_jobs.call_args.kwargs["queue"] == "fetch"
    assert fetch_jobs.call_args.kwargs["task_id"] == submission.celery_task_id
    fetched = _fetched(submission.id)
    assert fetched.status == "queued"
    assert (fetched.workspace_run_id, fetched.artifact_size) == (RUN_ID, len(GOOD))
    with open(fetched.artifact_path, "rb") as handle:
        assert handle.read() == GOOD
    assert fetched.notebook_path.endswith("solution.ipynb")
    # latest.json names the run, then each file is read from that run's own folder
    assert [(ws, body["path"], body.get("run_id")) for ws, body in fake.export_requests] == [
        ("ws-competitor", f"{SUBMITTED}/latest.json", None),
        ("ws-competitor", f"{SUBMITTED}/submission.parquet", RUN_ID),
        ("ws-competitor", f"{SUBMITTED}/solution.ipynb", RUN_ID),
    ]
    assert fetched.workspace_meta["source"] == "LIVE"
    assert fetched.workspace_meta["prepared_at"] == PREPARED_AT
    assert fetched.queue_name == "score"
    assert enqueued.call_args.kwargs["queue"] == "score"
    assert enqueued.call_args.kwargs["args"] == [str(submission.id)]
    assert enqueued.call_args.kwargs["task_id"] == fetched.celery_task_id
    assert AuditLog.query.filter_by(action_type="export").count() == 2
    assert _incoming_files() == []
    # The score step keeps the notebook's code cells, unchecked by the AST rules: nothing runs them
    scored = _scored(response)
    assert scored.status == "completed", scored.logs
    assert json.loads(scored.code_cells) == [
        {"id": 1, "type": "code", "source": "import pandas as pd\n!ls", "output": None}
    ]


def test_a_student_without_a_workspace_never_reads_anothers(
    client, tokens, csrf_headers, file_task, workspace, fake, enqueued
):
    response = _submit(client, csrf_headers(tokens.other), file_task)
    assert response.status_code == 409
    assert response.get_json()["code"] == "ERR_WORKSPACE_EXPORT_UNAVAILABLE"
    assert response.headers["Retry-After"]
    assert fake.export_requests == []
    assert Submission.query.count() == 0


def test_a_broken_transfer_is_retried_and_stores_nothing(
    client, file_task, workspace, fake, enqueued, secret_file, sample_competitor
):
    response = _call(client, _body(file_task, sample_competitor))
    fake.raw_body = b"x" * len(GOOD)
    submission_id = response.get_json()["submission_id"]
    attempt = db.session.get(Submission, submission_id).celery_task_id
    # A body that is not what its headers promised is a broken transfer: tried again later
    with pytest.raises(submission_fetch.FetchRetryError):
        submission_fetch.run_fetch_step(submission_id, attempt)
    assert db.session.get(Submission, submission_id).status == "received"
    assert _incoming_files() == []


def test_a_file_over_the_export_cap_is_refused_without_counting(
    client, tokens, csrf_headers, file_task, workspace, monkeypatch, enqueued
):
    monkeypatch.setattr(Config, "NANOCOLAB_EXPORT_MAX_BYTES", 100)
    response = _submit(client, _student(tokens, csrf_headers), file_task)
    row = _fetched(response.get_json()["submission_id"])
    assert (row.status, row.detailed_status, row.failure_code) == (
        "failed",
        "refused",
        "file_too_large",
    )
    assert quota_counted(Submission.query.filter_by(id=row.id)).count() == 0
    assert "does not count" in row.logs


@pytest.mark.parametrize(
    ("problem", "status", "outcome"),
    [
        ("ARCHIVE_NOT_READY", None, "retry"),
        ("SERVER_NOT_RUNNING", None, "retry"),
        ("EXPORTS_BUSY", None, "retry"),
        ("ARCHIVE_STORAGE_UNAVAILABLE", None, "retry"),
        (None, 503, "retry"),
        (None, 429, "retry"),
        ("WORKSPACE_PURGED", None, "platform"),
        ("WORKSPACE_NOT_FOUND", None, "platform"),
        ("FILE_NOT_FOUND", None, "files_missing"),
    ],
)
def test_export_failures_are_retried_flagged_or_refused(
    client,
    file_task,
    workspace,
    fake,
    enqueued,
    secret_file,
    sample_competitor,
    problem,
    status,
    outcome,
):
    response = _call(client, _body(file_task, sample_competitor))
    submission_id = response.get_json()["submission_id"]
    attempt = db.session.get(Submission, submission_id).celery_task_id
    retryable = outcome == "retry" and problem is not None
    retry = {"retry_after_seconds": 30} if retryable else {}
    fake.fail("POST", "/v1/workspaces/{workspace_id}/export/raw", problem, status=status, **retry)
    if outcome == "files_missing":
        assert submission_fetch.run_fetch_step(submission_id, attempt) == "failed"
        row = db.session.get(Submission, submission_id)
        assert (row.detailed_status, row.failure_code) == ("refused", "files_missing")
        return
    expected = (
        submission_fetch.FetchRetryError
        if outcome == "retry"
        else submission_fetch.FetchPlatformError
    )
    with pytest.raises(expected) as raised:
        submission_fetch.run_fetch_step(submission_id, attempt)
    if retry:
        assert raised.value.retry_after == 30
    # Nothing is lost or counted: the row waits, received, for the next delivery
    assert db.session.get(Submission, submission_id).status == "received"


def test_an_unreachable_nanocolab_never_blocks_the_submit(
    client, tokens, csrf_headers, file_task, workspace, fake, enqueued, monkeypatch
):
    tried = []

    def unreachable(*args, **_kwargs):
        tried.append(args)
        raise nanocolab_client.NanoColabUnavailableError(503, "nanoColab is unreachable")

    monkeypatch.setattr(nanocolab_client.NanoColabClient, "export_raw", unreachable)
    response = _submit(client, _student(tokens, csrf_headers), file_task)
    # The submit never calls nanoColab: it is received, and the fetch tries again later
    assert (response.status_code, fake.calls, tried) == (202, [], [])
    submission_id = response.get_json()["submission_id"]
    attempt = db.session.get(Submission, submission_id).celery_task_id
    with pytest.raises(submission_fetch.FetchRetryError):
        submission_fetch.run_fetch_step(submission_id, attempt)
    assert tried
    assert db.session.get(Submission, submission_id).status == "received"


def test_a_file_task_without_a_published_environment_is_refused(
    client, tokens, csrf_headers, file_task, environment, db_session, enqueued
):
    environment.published_at = None
    db_session.commit()
    response = _submit(client, _student(tokens, csrf_headers), file_task)
    assert response.status_code == 409
    assert response.get_json()["code"] == "ERR_TASK_NOT_WORKSPACE_BACKED"


@pytest.mark.parametrize("name", ["submission.parquet", "solution.ipynb"])
def test_missing_run_files_are_refused_without_counting(
    client, tokens, csrf_headers, file_task, workspace, fake, enqueued, name
):
    del fake.files[(workspace, f"{SUBMITTED}/{RUN_ID}/{name}")]
    response = _submit(client, _student(tokens, csrf_headers), file_task)
    row = _fetched(response.get_json()["submission_id"])
    assert (row.detailed_status, row.failure_code) == ("refused", "files_missing")
    assert quota_counted(Submission.query.filter_by(id=row.id)).count() == 0
    assert "Run and submit" in row.logs


def test_the_working_files_of_the_task_folder_are_never_read(
    client, tokens, csrf_headers, file_task, workspace, fake, enqueued
):
    for name, data in (("submission.parquet", GOOD), ("solution.ipynb", NOTEBOOK)):
        fake.put_file(workspace, f"{FOLDER}/{name}", data)
        fake.put_file(workspace, f"{SUBMITTED}/{name}", data)
        del fake.files[(workspace, f"{SUBMITTED}/{RUN_ID}/{name}")]
    response = _submit(client, _student(tokens, csrf_headers), file_task)
    row = _fetched(response.get_json()["submission_id"])
    assert row.failure_code == "files_missing"
    assert all(body.get("run_id") == RUN_ID for _ws, body in fake.export_requests[1:])


@pytest.mark.parametrize("other", ["parquet", "metadata"])
def test_a_pair_not_prepared_together_uses_no_run(
    client, tokens, csrf_headers, file_task, workspace, fake, enqueued, other
):
    if other == "parquet":
        # A file swapped in after Run and submit no longer matches what latest.json committed
        changed = parquet(pd.DataFrame({"id": IDS, "prediction": [1, 1, 1, 1]}))
        fake.put_file(workspace, f"{SUBMITTED}/{RUN_ID}/submission.parquet", changed)
        expected = "files_changed"
    else:
        hand_made = json.dumps({**prepared(GOOD), "metadata": {}}).encode()
        _put_prepared(fake, workspace, GOOD, notebook=hand_made)
        expected = "not_prepared"
    row = _scored(_submit(client, _student(tokens, csrf_headers), file_task))
    assert (row.detailed_status, row.failure_code) == ("refused", expected)
    assert quota_counted(Submission.query.filter_by(id=row.id)).count() == 0
    assert _incoming_files() == []


def test_a_refused_submit_is_logged_with_its_code(
    client,
    tokens,
    csrf_headers,
    file_task,
    workspace,
    enqueued,
    sample_competitor,
    sample_challenge,
    db_session,
    caplog,
):
    sample_challenge.end_time = utcnow() - timedelta(hours=1)
    db_session.commit()
    with caplog.at_level(logging.INFO, logger="utils.request_helpers"):
        response = _submit(client, _student(tokens, csrf_headers), file_task)
    body = response.get_json()
    logged = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Submit refused")]
    assert logged == [
        f"Submit refused: {body['code']} ({response.status_code}), "
        f"reason {body.get('reason')}, user {sample_competitor.id}, task {file_task.id}, "
        "origin workspace"
    ]


def test_the_receipt_shows_the_prepared_time_and_notebook(
    client, tokens, csrf_headers, file_task, workspace, fake, enqueued
):
    cells = [
        {"cell_type": "markdown", "source": "# Notes", "metadata": {}},
        {
            "cell_type": "code",
            "source": "print(42)",
            "metadata": {},
            "execution_count": 1,
            "outputs": [{"output_type": "stream", "name": "stdout", "text": "42\n"}],
        },
    ]
    _put_prepared(fake, workspace, GOOD, notebook=json.dumps(prepared(GOOD, cells)))
    headers = _student(tokens, csrf_headers)
    submission_id = _scored(_submit(client, headers, file_task)).id

    receipt = client.get(f"/api/submissions/{submission_id}", headers=headers).get_json()
    assert receipt["prepared_at"] == PREPARED_AT
    shown = json.loads(receipt["code_cells"])
    assert [(cell["source"], cell["output"]) for cell in shown] == [("print(42)", "42")]


# A cell source must be text: joining a list with a number in it used to answer 500
NOT_TEXT = json.dumps(
    prepared(GOOD, [{"cell_type": "code", "source": ["x = 1", 5], "metadata": {}, "outputs": []}])
).encode()


def test_a_cell_source_that_is_not_text_is_refused_on_upload(
    client, tokens, csrf_headers, file_task, enqueued
):
    response = _upload(client, _student(tokens, csrf_headers), file_task, notebook=NOT_TEXT)
    row = _scored(response)
    _assert_refused(row, "invalid_file", "invalid_notebook")
    assert "list of strings" in row.logs


def _outputs(outputs: object) -> bytes:
    cell = {"cell_type": "code", "source": "x = 1", "metadata": {}, "outputs": outputs}
    return json.dumps(prepared(GOOD, [cell])).encode()


# Outputs must be a list of objects: previewing any other value used to answer 500
BAD_OUTPUTS = {"number": _outputs(5), "text_items": _outputs(["1"])}


@pytest.mark.parametrize("case", sorted(BAD_OUTPUTS))
def test_cell_outputs_that_are_not_objects_are_refused_on_upload(
    client, tokens, csrf_headers, file_task, enqueued, case
):
    student = _student(tokens, csrf_headers)
    row = _scored(_upload(client, student, file_task, notebook=BAD_OUTPUTS[case]))
    _assert_refused(row, "invalid_file", "invalid_notebook")
    assert "list of objects" in row.logs


@pytest.mark.parametrize("case", ["not_json", "not_text", *sorted(BAD_OUTPUTS)])
def test_a_workspace_notebook_is_checked_like_an_upload(
    client, tokens, csrf_headers, file_task, workspace, fake, enqueued, case
):
    notebook = {"not_json": b"not json", "not_text": NOT_TEXT, **BAD_OUTPUTS}[case]
    _put_prepared(fake, workspace, GOOD, notebook=notebook)
    row = _scored(_submit(client, _student(tokens, csrf_headers), file_task))
    _assert_refused(row, "invalid_file", "invalid_notebook")


def _nested() -> bytes:
    return parquet(pd.DataFrame({"id": [[1], [2], [3], [4]], "prediction": [0, 1, 0, 1]}))


HOSTILE = {
    "not_parquet": b"id,prediction\n1,0\n",
    "truncated": GOOD[: len(GOOD) // 2],
    "empty": parquet(pd.DataFrame({"id": pd.Series([], dtype="int64"), "prediction": []})),
    "missing_ids": parquet(pd.DataFrame({"id": [1, 2], "prediction": [0, 1]})),
    "extra_ids": parquet(pd.DataFrame({"id": [*IDS, 99], "prediction": [0, 1, 0, 1, 1]})),
    "duplicate_ids": parquet(pd.DataFrame({"id": [1, 1, 2, 3], "prediction": [0, 1, 0, 1]})),
    "nan_id": parquet(pd.DataFrame({"id": [1.0, 2.0, float("nan"), 4.0], "prediction": [0] * 4})),
    "wrong_type": parquet(pd.DataFrame({"id": ["1", "2", "3", "4"], "prediction": [0] * 4})),
    "nested": _nested(),
    "no_id_column": parquet(pd.DataFrame({"row": IDS, "prediction": [0] * 4})),
    "no_prediction": parquet(pd.DataFrame({"id": IDS})),
}


@pytest.mark.parametrize("way", ["button", "jupyterlab"])
def test_a_refused_run_submitted_again_is_answered_with_its_refusal(
    client,
    tokens,
    csrf_headers,
    file_task,
    workspace,
    fake,
    enqueued,
    secret_file,
    sample_competitor,
    sample_challenge,
    way,
):
    _put_prepared(fake, workspace, HOSTILE["missing_ids"])
    headers = _student(tokens, csrf_headers)
    refused = _scored(_submit(client, headers, file_task))
    _assert_refused(refused, "invalid_file", "row_count")
    # Same run, same files, same verdict: nothing is checked or counted again
    if way == "button":
        # The button names no run: the fetch finds latest.json naming the refused one
        again = _submit(client, headers, file_task)
        assert again.status_code == 202
        fetched = _fetched(again.get_json()["submission_id"])
        assert (fetched.detailed_status, fetched.failure_code) == ("refused", "duplicate")
    else:
        again = _call(client, _body(file_task, sample_competitor))
        assert (again.status_code, again.headers["Idempotent-Replayed"]) == (200, "true")
        assert again.get_json()["submission_id"] == refused.id
        assert Submission.query.count() == 1
    assert enqueued.call_count == 1
    assert (
        sent_today(sample_competitor.id, sample_challenge, file_task, utcnow(), None).refused == 1
    )


def test_a_new_run_of_a_refused_parquet_is_checked_again(
    client, tokens, csrf_headers, file_task, workspace, fake, enqueued
):
    data = HOSTILE["missing_ids"]
    _put_prepared(fake, workspace, data)
    headers = _student(tokens, csrf_headers)
    _scored(_submit(client, headers, file_task))
    # The same Parquet from a new run: its notebook may now pass, so it is scored again
    _put_prepared(fake, workspace, data, run_id="fedcba9876543210fedcba9876543210")
    again = _scored(_submit(client, headers, file_task))
    _assert_refused(again, "invalid_file", "row_count")
    assert enqueued.call_count == 2


@pytest.mark.parametrize("case", sorted(HOSTILE))
def test_hostile_parquet_is_refused_in_the_score_step_and_uses_no_run(
    client, tokens, csrf_headers, file_task, workspace, fake, enqueued, sample_challenge, case
):
    _put_prepared(fake, workspace, HOSTILE[case])
    response = _submit(client, _student(tokens, csrf_headers), file_task)
    _assert_refused(_scored(response), "invalid_file")
    status = client.get(
        f"/api/challenges/{sample_challenge.id}/my-status", headers=_student(tokens, csrf_headers)
    ).get_json()
    assert status["tasks"][0]["runs_used_today"] == 0


def test_id_mismatch_reports_counts_only(
    client, tokens, csrf_headers, file_task, workspace, fake, enqueued
):
    swapped = parquet(pd.DataFrame({"id": [1, 2, 3, 987654321], "prediction": [0, 1, 0, 1]}))
    _put_prepared(fake, workspace, swapped)
    headers = _student(tokens, csrf_headers)
    row = _scored(_submit(client, headers, file_task))
    _assert_refused(row, "invalid_file", "ids_mismatch")
    shown = client.get(f"/api/submissions/{row.id}", headers=headers).get_json()
    assert shown["refusal"] == {
        "reason": "ids_mismatch",
        "missing_ids": 1,
        "unexpected_ids": 1,
        "expected_ids": 4,
    }
    assert "987654321" not in row.logs


@pytest.mark.parametrize(
    ("limit", "value"),
    [("MAX_PARQUET_ROWS", 2), ("MAX_PARQUET_UNCOMPRESSED_BYTES", 10)],
)
def test_oversized_parquet_is_refused_from_its_footer(
    client, tokens, csrf_headers, file_task, workspace, monkeypatch, enqueued, limit, value
):
    monkeypatch.setattr(Config, limit, value)
    row = _scored(_submit(client, _student(tokens, csrf_headers), file_task))
    _assert_refused(row, "invalid_file", "size_limits")


@pytest.mark.parametrize(
    ("status", "detailed", "outcome"),
    [
        ("queued", "queued", "already_submitted"),
        ("running", "running_inference", "already_submitted"),
        ("completed", "completed", "already_submitted"),
        ("failed", INFRA_FAILURE, "queued"),
        ("failed", "failed", "already_submitted"),
        ("failed", "refused", "duplicate"),
    ],
)
def test_a_second_press_of_an_accepted_run_is_already_submitted(
    client,
    tokens,
    csrf_headers,
    file_task,
    workspace,
    enqueued,
    db_session,
    status,
    detailed,
    outcome,
):
    headers = _student(tokens, csrf_headers)
    first = _submitted(client, headers, file_task)
    row = db_session.get(Submission, first.get_json()["submission_id"])
    row.status, row.detailed_status = status, detailed
    db_session.commit()
    # The button names no run, so the fetch finds that latest.json names one already submitted;
    # a refused run is not accepted, so pressing again is a duplicate (decision 18)
    second = _submit(client, headers, file_task)
    assert second.status_code == 202, second.get_json()
    fetched = _fetched(second.get_json()["submission_id"])
    if outcome == "queued":
        assert (fetched.status, fetched.workspace_run_id) == ("queued", RUN_ID)
    else:
        _assert_refused(fetched, outcome)


def test_a_run_claimed_concurrently_is_already_submitted(
    client, tokens, csrf_headers, file_task, workspace, enqueued, monkeypatch
):
    headers = _student(tokens, csrf_headers)
    first = _submit(client, headers, file_task).get_json()["submission_id"]
    second = _submit(client, headers, file_task).get_json()["submission_id"]
    _fetched(first)
    # The second fetch checked before the first committed; the unique index then decides
    real, missed = submission_service.run_submission, []

    def looked_up(*args):
        if not missed:
            missed.append(args)
            return None
        return real(*args)

    monkeypatch.setattr(submission_service, "run_submission", looked_up)
    monkeypatch.setattr("services.submission_fetch.is_duplicate", lambda *_args: False)
    fetched = _fetched(second)
    _assert_refused(fetched, "already_submitted")
    assert fetched.workspace_meta["refusal"]["submission_id"] == first


def test_the_detail_names_the_status_the_submitted_run_has_now(
    client, tokens, csrf_headers, file_task, workspace, enqueued, db_session
):
    headers = _student(tokens, csrf_headers)
    first = _submitted(client, headers, file_task).get_json()["submission_id"]
    second = _submitted(client, headers, file_task).get_json()["submission_id"]
    # Only the detail reads the status, so a list never shows one gone stale
    assert db_session.get(Submission, second).workspace_meta["refusal"] == {"submission_id": first}
    # Scoring then fails the run the press named
    db_session.get(Submission, first).status = "failed"
    db_session.commit()
    detail = client.get(f"/api/submissions/{second}", headers=headers).get_json()
    assert detail["refusal"] == {"submission_id": first, "status": "failed"}


def test_the_window_gate_applies_before_any_export(
    client, tokens, csrf_headers, file_task, workspace, fake, sample_challenge, db_session
):
    sample_challenge.end_time = utcnow() - timedelta(hours=1)
    db_session.commit()
    response = _submit(client, _student(tokens, csrf_headers), file_task)
    assert response.status_code == 400
    assert response.get_json()["code"] == "ERR_COMPETITION_ENDED"
    assert fake.export_requests == []


def test_cells_to_a_file_task_are_refused(client, tokens, csrf_headers, file_task, enqueued):
    response = client.post(
        f"/api/tasks/{file_task.id}/submit",
        headers=_student(tokens, csrf_headers),
        json={"selected_cells": [{"source": "print(1)"}]},
    )
    assert response.status_code == 409
    assert response.get_json()["code"] == "ERR_TASK_MODE_MISMATCH"


def test_export_routes_are_rate_limited(
    client, tokens, csrf_headers, file_task, environment, enqueued
):
    headers = _student(tokens, csrf_headers)
    codes = [_submit(client, headers, file_task).status_code for _ in range(11)]
    assert codes[-1] == 429
    assert 429 not in codes[:10]


# ── Quotas and routing ──


def test_quota_is_per_task_shared_across_routes_and_skips_baselines_and_platform_failures(
    client,
    tokens,
    csrf_headers,
    file_task,
    workspace,
    fake,
    enqueued,
    db_session,
    sample_challenge,
    sample_competitor,
):
    sample_challenge.max_eval_requests = 1
    file_task.emergency_upload_enabled = True
    # Workspaces are on, so the notebook upload is an emergency one
    notebook_task = Task(
        challenge_id=sample_challenge.id,
        title="Notebook",
        folder_name="nb",
        files=LABELLED,
        emergency_upload_enabled=True,
    )
    db_session.add(notebook_task)
    yesterday = utcnow() - timedelta(days=1, hours=1)
    db_session.add_all(
        [
            Submission(
                user_id=sample_competitor.id,
                challenge_id=sample_challenge.id,
                task_id=file_task.id,
                status="completed",
                created_at=yesterday,
            ),
            Submission(
                user_id=sample_competitor.id,
                challenge_id=sample_challenge.id,
                task_id=file_task.id,
                status="failed",
                detailed_status=INFRA_FAILURE,
            ),
            Submission(
                user_id=sample_competitor.id,
                challenge_id=sample_challenge.id,
                task_id=file_task.id,
                status="completed",
                is_baseline=True,
            ),
        ]
    )
    db_session.commit()
    headers = _student(tokens, csrf_headers)
    cells = client.post(
        f"/api/tasks/{notebook_task.id}/submit",
        headers=headers,
        json={"selected_cells": [{"source": "print(1)"}]},
    )
    assert cells.status_code == 202, cells.get_json()
    assert _submit(client, headers, file_task).status_code == 202
    other = parquet(pd.DataFrame({"id": IDS, "prediction": [1, 1, 1, 1]}))
    upload = client.post(
        f"/api/tasks/{file_task.id}/submit-file",
        headers=headers,
        data={
            "submission": (io.BytesIO(other), "submission.parquet"),
            "notebook": (io.BytesIO(NOTEBOOK), "solution.ipynb"),
        },
        content_type="multipart/form-data",
    )
    assert upload.status_code == 429
    assert upload.get_json()["code"] == "ERR_DAILY_LIMIT_REACHED"


def test_file_tasks_go_to_the_score_queue_with_no_image_whatever_the_compute(
    client, tokens, csrf_headers, file_task, workspace, enqueued, db_session, monkeypatch
):
    gpu = ExecutionEnvironment(image="unused", cpu_cores=4, memory_gib=16, gpu_type="nvidia-l4")
    monkeypatch.setattr("services.submission_service.execution_environment", lambda task: gpu)
    response = _submitted(client, _student(tokens, csrf_headers), file_task)
    submission = db_session.get(Submission, response.get_json()["submission_id"])
    assert (submission.queue_name, submission.environment_digest) == ("score", None)
    assert enqueued.call_args.kwargs["queue"] == "score"


def test_file_tasks_still_run_without_a_notebook_runner(
    client, tokens, csrf_headers, file_task, workspace, enqueued, executed, monkeypatch
):
    monkeypatch.setattr(Config, "NOTEBOOK_RUNNER", "none")
    _submitted(client, _student(tokens, csrf_headers), file_task)
    assert enqueued.call_args.kwargs["queue"] == "score"
    executed.assert_not_called()


# ── Upload ──


def _upload(client, headers, task, data=GOOD, notebook=NOTEBOOK):
    return client.post(
        f"/api/tasks/{task.id}/submit-file",
        headers=headers,
        data={
            "submission": (io.BytesIO(data), "submission.parquet"),
            "notebook": (io.BytesIO(notebook), "solution.ipynb"),
        },
        content_type="multipart/form-data",
    )


def _multipart(fields: dict[str, bytes]) -> tuple[bytes, str]:
    boundary = "lavbench-test"
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{name}"'
        f"\r\n\r\n".encode()
        + data
        + b"\r\n"
        for name, data in fields.items()
    ]
    return b"".join(parts) + f"--{boundary}--\r\n".encode(), boundary


def test_a_chunked_upload_past_the_body_limit_names_the_file_limit(
    client, tokens, csrf_headers, file_task, monkeypatch, enqueued
):
    monkeypatch.setattr(Config, "NANOCOLAB_EXPORT_MAX_BYTES", 64)
    monkeypatch.setattr(Config, "MULTIPART_FRAMING_BYTES", 32)
    body, boundary = _multipart({"submission": b"x" * 400, "notebook": NOTEBOOK})
    # No Content-Length: Werkzeug stops the body while the form is parsed
    response = client.post(
        f"/api/tasks/{file_task.id}/submit-file",
        headers={
            **_student(tokens, csrf_headers),
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        input_stream=io.BytesIO(body),
        environ_overrides={"wsgi.input_terminated": True},
    )
    assert (response.status_code, response.get_json()["code"]) == (
        413,
        "ERR_WORKSPACE_FILE_TOO_LARGE",
    )


@pytest.mark.parametrize(
    ("setting", "fields"),
    [
        ("MAX_FORM_PARTS", {"a": b"1", "b": b"2", "c": b"3"}),
        ("MAX_FORM_MEMORY_SIZE", {"comment": b"x" * 100}),
    ],
)
def test_a_form_limit_on_upload_is_not_called_a_file_too_large(
    client, tokens, csrf_headers, file_task, monkeypatch, app, enqueued, setting, fields
):
    monkeypatch.setitem(app.config, setting, 2)
    data = {key: value.decode() for key, value in fields.items()}
    response = client.post(
        f"/api/tasks/{file_task.id}/submit-file",
        headers=_student(tokens, csrf_headers),
        data={
            **data,
            "submission": (io.BytesIO(GOOD), "submission.parquet"),
            "notebook": (io.BytesIO(NOTEBOOK), "solution.ipynb"),
        },
        content_type="multipart/form-data",
    )
    assert (response.status_code, response.get_json()["code"]) == (413, "ERR_PAYLOAD_TOO_LARGE")


def _switch(client, headers, task, **body):
    return client.put(f"/api/tasks/{task.id}/emergency-upload", headers=headers, json=body)


def test_upload_is_the_way_in_without_workspaces(
    client, tokens, csrf_headers, file_task, db_session, enqueued
):
    student = _student(tokens, csrf_headers)
    assert submit_paths(file_task, environment_for_task(file_task), "competitor") == ["upload"]
    accepted = _upload(client, student, file_task)
    assert accepted.status_code == 202, accepted.get_json()
    row = db_session.get(Submission, accepted.get_json()["submission_id"])
    assert row.origin == "upload"
    # Both the whole notebook and its code cells are stored with the Parquet
    with open(row.notebook_path, "rb") as handle:
        assert handle.read() == NOTEBOOK
    assert row.notebook_sha256 == hashlib.sha256(NOTEBOOK).hexdigest()
    scored = _scored(accepted)
    assert [cell["source"] for cell in json.loads(scored.code_cells)] == [
        "import pandas as pd\n!ls"
    ]
    # Without workspaces the switch means nothing, so it cannot be turned on
    switched = _switch(client, csrf_headers(tokens.admin), file_task, enabled=True, reason="Outage")
    assert (switched.status_code, switched.get_json()["code"]) == (
        409,
        "ERR_EMERGENCY_NOT_APPLICABLE",
    )


def test_emergency_upload_in_a_workspace_round_is_off_by_default_and_admin_only(
    client,
    tokens,
    csrf_headers,
    file_task,
    environment,
    create_user,
    sample_challenge,
    db_session,
    enqueued,
):
    student = _student(tokens, csrf_headers)
    refused = _upload(client, student, file_task)
    assert (refused.status_code, refused.get_json()["code"]) == (
        403,
        "ERR_EMERGENCY_UPLOAD_DISABLED",
    )
    # An assigned jury member still may not switch the emergency upload
    jury = create_user(username="jury_switch", role="jury", jury_challenges=[sample_challenge])
    db_session.commit()
    jury_headers = csrf_headers(generate_token(jury.id, "jury"))
    assert (
        _switch(client, jury_headers, file_task, enabled=True, reason="Outage").status_code == 403
    )
    admin = csrf_headers(tokens.admin)
    no_reason = _switch(client, admin, file_task, enabled=True)
    assert no_reason.get_json()["code"] == "ERR_REASON_REQUIRED"
    switched = _switch(client, admin, file_task, enabled=True, reason="nanoColab is down")
    assert switched.status_code == 200
    assert switched.get_json()["emergency_upload_enabled"] is True
    entry = AuditLog.query.filter_by(action_type="emergency_upload").one()
    assert entry.reason == "nanoColab is down"
    accepted = _upload(client, student, file_task)
    assert accepted.status_code == 202, accepted.get_json()
    row = _scored(accepted)
    assert row.origin == "emergency_upload"
    assert row.notebook_path and json.loads(row.code_cells)


def test_upload_is_capped(client, tokens, csrf_headers, file_task, monkeypatch, enqueued):
    monkeypatch.setattr(Config, "NANOCOLAB_EXPORT_MAX_BYTES", 100)
    response = _upload(client, _student(tokens, csrf_headers), file_task)
    assert response.status_code == 413
    assert response.get_json()["limit"]


@pytest.mark.parametrize(
    "cells",
    [
        [],
        [{"cell_type": "markdown", "source": "Only notes", "metadata": {}}],
    ],
)
def test_a_notebook_without_code_cells_is_refused_in_the_score_step_and_uses_no_run(
    client,
    tokens,
    csrf_headers,
    file_task,
    sample_challenge,
    db_session,
    enqueued,
    no_web_parquet,
    cells,
):
    sample_challenge.max_eval_requests = 1
    db_session.commit()
    empty = {"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": cells}
    student = _student(tokens, csrf_headers)
    response = client.post(
        f"/api/tasks/{file_task.id}/submit-file",
        headers=student,
        data={
            "submission": (io.BytesIO(GOOD), "submission.parquet"),
            "notebook": (io.BytesIO(json.dumps(empty).encode()), "solution.ipynb"),
        },
        content_type="multipart/form-data",
    )
    _assert_refused(_scored(response), "invalid_file", "no_code_cells")
    # Refused before the sandboxed Parquet check took a child process
    assert no_web_parquet == []
    # The refused file used no run, so the one run of the day still takes the same Parquet
    assert _upload(client, student, file_task).status_code == 202


# Over the per-cell (1 MiB) and total (5 MB) cell limits, six times over once escaped as ASCII
CYRILLIC_CODE = "ж" * (1024 * 1024)
BIG_CYRILLIC = json.dumps(
    prepared(
        GOOD,
        [
            {"cell_type": "code", "source": f"# {CYRILLIC_CODE}", "metadata": {}, "outputs": []},
            {"cell_type": "code", "source": "print(1)", "metadata": {}, "outputs": []},
        ],
    ),
    ensure_ascii=False,
).encode()


@pytest.mark.parametrize("way", ["workspace", "upload"])
def test_a_file_task_notebook_over_the_cell_limits_submits_and_keeps_its_cells(
    client, tokens, csrf_headers, file_task, fake, enqueued, db_session, monkeypatch, request, way
):
    # A file task is bounded by the notebook's size alone; nothing selects or runs its cells
    monkeypatch.setattr(Config, "MAX_SELECTED_CELLS", 1)
    headers = _student(tokens, csrf_headers)
    if way == "workspace":
        workspace = request.getfixturevalue("workspace")
        _put_prepared(fake, workspace, GOOD, notebook=BIG_CYRILLIC)
        response = _submit(client, headers, file_task)
    else:
        response = _upload(client, headers, file_task, notebook=BIG_CYRILLIC)
    row = _scored(response)
    stored = json.loads(row.code_cells)
    assert [cell["source"] for cell in stored] == [f"# {CYRILLIC_CODE}", "print(1)"]
    # Stored as UTF-8, the measure the cell limits use, not as ASCII escapes
    with open(row.code_storage_path, "rb") as handle:
        assert len(handle.read()) < 2 * len(CYRILLIC_CODE) + 1024


def test_cyrillic_cells_within_the_limits_store_as_measured(
    client, tokens, csrf_headers, notebook_task, executed, db_session
):
    # 1.8 MB as UTF-8, within the 5 MB total; as ASCII escapes it would be 5.4 MB
    cells = [{"source": "ж" * 300_000} for _ in range(3)]
    body = json.dumps({"selected_cells": cells}, ensure_ascii=False).encode()
    response = client.post(
        f"/api/tasks/{notebook_task.id}/submit",
        headers={**csrf_headers(tokens.admin), "Content-Type": "application/json"},
        data=body,
    )
    assert response.status_code == 202, response.get_json()
    row = db_session.get(Submission, response.get_json()["submission_id"])
    with open(row.code_storage_path, "rb") as handle:
        stored = handle.read()
    assert json.loads(stored) == cells
    assert len(stored) < Config.MAX_CODE_CELLS_CHARS


def test_a_failure_after_the_files_moved_leaves_no_files_behind(
    client, tokens, csrf_headers, file_task, enqueued, monkeypatch
):
    attach = file_submission.SubmissionFiles.attach

    def broken(self, submission):
        attach(self, submission)
        raise RuntimeError("storage failed")

    monkeypatch.setattr(file_submission.SubmissionFiles, "attach", broken)
    with pytest.raises(RuntimeError, match="storage failed"):
        _upload(client, _student(tokens, csrf_headers), file_task)
    assert Submission.query.count() == 0
    root = os.path.join(Config.UPLOAD_FOLDER, "submission_files")
    assert [name for name in os.listdir(root) if name != ".incoming"] == []
    assert _incoming_files() == []


def test_a_failed_code_write_leaves_no_row_and_no_files(
    client, tokens, csrf_headers, notebook_task, executed, monkeypatch
):
    import builtins

    from models import submission as submission_model

    def full_disk(path, mode, *args, **kwargs):
        # The code file exists by then, as after a write that ran out of space
        with builtins.open(path, mode, *args, **kwargs):
            pass
        raise OSError("No space left on device")

    monkeypatch.setattr(submission_model, "open", full_disk, raising=False)
    with pytest.raises(OSError, match="No space left"):
        client.post(
            f"/api/tasks/{notebook_task.id}/submit",
            headers=csrf_headers(tokens.admin),
            json={"selected_cells": [{"source": "print(1)"}]},
        )
    assert Submission.query.count() == 0
    assert os.listdir(os.path.join(Config.UPLOAD_FOLDER, "submissions")) == []


# ── Readiness: missing labels ──


def _not_ready_codes(response):
    assert response.status_code == 403, response.get_json()
    body = response.get_json()
    assert body["code"] == "ERR_TASK_NOT_READY"
    return [problem["code"] for problem in body["problems"]]


def test_a_notebook_task_without_labels_refuses_with_no_row_and_no_quota(
    client, tokens, csrf_headers, sample_challenge, db_session, executed
):
    sample_challenge.max_eval_requests = 1
    task = Task(challenge_id=sample_challenge.id, title="Cells", folder_name="cells")
    db_session.add(task)
    db_session.commit()
    body = {"selected_cells": [{"source": "print(1)"}]}
    student = _student(tokens, csrf_headers)
    refused = client.post(f"/api/tasks/{task.id}/submit", headers=student, json=body)
    assert _not_ready_codes(refused) == ["ERR_TASK_LABELS_MISSING"]
    assert Submission.query.filter_by(task_id=task.id).count() == 0
    executed.assert_not_called()
    task.files = LABELLED
    db_session.commit()
    accepted = client.post(f"/api/tasks/{task.id}/submit", headers=student, json=body)
    assert accepted.status_code == 202, accepted.get_json()


def test_staff_runs_and_baselines_keep_their_gate_without_labels(
    client, tokens, csrf_headers, sample_challenge, sample_admin, db_session, enqueued
):
    from services.submission_service import create_submission

    task = Task(challenge_id=sample_challenge.id, title="Cells", folder_name="cells")
    db_session.add(task)
    db_session.commit()
    cells = [{"source": "print(1)"}]
    # Staff runs pass the readiness gate like competitors; baselines skip it
    staff = client.post(
        f"/api/tasks/{task.id}/submit",
        headers=csrf_headers(tokens.admin),
        json={"selected_cells": cells},
    )
    assert _not_ready_codes(staff) == ["ERR_TASK_LABELS_MISSING"]
    baseline = create_submission(
        task, sample_challenge, sample_admin.id, "admin", cells, origin="baseline", is_baseline=True
    )
    assert isinstance(baseline, Submission)
    assert Submission.query.filter_by(task_id=task.id).one().is_baseline


def test_a_file_task_without_labels_refuses_at_the_gate_before_the_file_check(
    client, tokens, csrf_headers, file_task, db_session, enqueued
):
    file_task.files = json.dumps(
        [e for e in json.loads(file_task.files) if e["filename"] != "labels.parquet"]
    )
    db_session.commit()
    refused = _upload(client, _student(tokens, csrf_headers), file_task)
    assert _not_ready_codes(refused) == ["ERR_TASK_LABELS_MISSING"]
    assert Submission.query.count() == 0


def test_a_file_task_without_its_baseline_refuses_but_its_baseline_run_does_not(
    client, tokens, csrf_headers, file_task, sample_challenge, sample_admin, db_session, enqueued
):
    from services.submission_service import create_submission

    entries = json.loads(file_task.files)
    baseline = next(e for e in entries if e["filename"] == "baseline_submission.parquet")
    file_task.files = json.dumps([e for e in entries if e is not baseline])
    db_session.commit()
    for token in (tokens.competitor, tokens.admin):
        refused = _upload(client, csrf_headers(token), file_task)
        assert _not_ready_codes(refused) == ["ERR_BASELINE_SUBMISSION_MISSING"]
    assert Submission.query.count() == 0
    path = os.path.join(Config.UPLOAD_FOLDER, f"task_{file_task.id}", baseline["saved_name"])
    files = file_submission.SubmissionFiles(
        artifact_path=path,
        artifact_sha256="0" * 64,
        artifact_size=os.path.getsize(path),
        owned=False,
    )
    queued = create_submission(
        file_task,
        sample_challenge,
        sample_admin.id,
        "admin",
        [],
        origin="baseline",
        is_baseline=True,
        files=files,
    )
    assert isinstance(queued, Submission) and queued.is_baseline


def test_a_baseline_mismatch_refusal_carries_its_id_counts(
    client, tokens, csrf_headers, file_task, db_session, enqueued
):
    counts = {"expected_ids": 4, "missing_ids": 2, "unexpected_ids": 1}
    detail = "2 of the 4 expected ids are missing and 1 ids are not in the task."
    file_task.problem_codes = ["ERR_BASELINE_SUBMISSION_MISMATCH"]
    file_task.problem_fields = {"ERR_BASELINE_SUBMISSION_MISMATCH": {"detail": detail, **counts}}
    db_session.commit()
    refused = _upload(client, _student(tokens, csrf_headers), file_task)
    assert _not_ready_codes(refused) == ["ERR_BASELINE_SUBMISSION_MISMATCH"]
    problem = refused.get_json()["problems"][0]
    assert {key: problem[key] for key in counts} == counts
    assert problem["detail"] == detail
    assert detail in problem["message"]


# ── Notebook mode: load from the workspace ──


def test_workspace_notebook_fills_the_cell_picker(
    client, tokens, csrf_headers, file_task, workspace, fake, db_session
):
    file_task.evaluation_mode = "notebook"
    db_session.commit()
    notebook = prepared(
        GOOD, [{"cell_type": "code", "source": ["print(1)"], "metadata": {}, "outputs": []}]
    )
    _put_prepared(fake, workspace, GOOD, notebook=json.dumps(notebook).encode())
    url = f"/api/tasks/{file_task.id}/workspace-notebook"
    response = client.post(url, headers=_student(tokens, csrf_headers))
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["cells"][0]["source"] == "print(1)"
    del fake.files[(workspace, f"{SUBMITTED}/latest.json")]
    missing = client.post(url, headers=_student(tokens, csrf_headers))
    assert missing.get_json()["code"] == "ERR_WORKSPACE_NOTEBOOK_MISSING"
    assert Submission.query.count() == 0


# ── Jury downloads ──


def test_jury_downloads_by_alias_while_double_blind(
    client,
    tokens,
    csrf_headers,
    file_task,
    workspace,
    enqueued,
    create_user,
    sample_challenge,
    db_session,
    sample_competitor,
):
    sample_competitor.set_demographics("Jane", "Doe", "12", "School", "City")
    db_session.commit()
    created = _submitted(client, _student(tokens, csrf_headers), file_task)
    submission_id = created.get_json()["submission_id"]
    jury = create_user(username="jury_dl", role="jury", jury_challenges=[sample_challenge])
    outsider = create_user(username="jury_out", role="jury")
    db_session.commit()
    jury_headers = csrf_headers(generate_token(jury.id, "jury"))
    parquet_file = client.get(
        f"/api/submissions/{submission_id}/files/parquet", headers=jury_headers
    )
    assert parquet_file.status_code == 200
    assert parquet_file.data == GOOD
    disposition = parquet_file.headers["Content-Disposition"]
    assert sample_competitor.alias_id in disposition
    assert "Jane" not in disposition and "Doe" not in disposition
    notebook = client.get(f"/api/submissions/{submission_id}/files/notebook", headers=jury_headers)
    assert notebook.data == NOTEBOOK
    admin = client.get(
        f"/api/submissions/{submission_id}/files/parquet", headers=csrf_headers(tokens.admin)
    )
    assert "Jane" in admin.headers["Content-Disposition"]
    stranger = client.get(
        f"/api/submissions/{submission_id}/files/parquet",
        headers=csrf_headers(generate_token(outsider.id, "jury")),
    )
    assert stranger.status_code == 403
    competitor = client.get(
        f"/api/submissions/{submission_id}/files/parquet", headers=csrf_headers(tokens.other)
    )
    assert competitor.status_code == 403
    own = client.get(
        f"/api/challenges/{sample_challenge.id}/tasks/{file_task.id}/users/"
        f"{sample_competitor.alias_id}/download",
        headers=jury_headers,
    )
    assert own.status_code == 404
    db_session.get(Submission, submission_id).status = "completed"
    db_session.commit()
    by_id = client.get(
        f"/api/challenges/{sample_challenge.id}/tasks/{file_task.id}/users/"
        f"{sample_competitor.id}/download",
        headers=jury_headers,
    )
    # The jury judging by alias cannot name a competitor by id
    assert by_id.status_code == 404
    best = client.get(
        f"/api/challenges/{sample_challenge.id}/tasks/{file_task.id}/users/"
        f"{sample_competitor.alias_id}/download",
        headers=jury_headers,
    )
    assert best.status_code == 200, best.get_json()
    assert best.data == NOTEBOOK
    assert "Jane" not in best.headers["Content-Disposition"]


# ── Hidden files ──


def test_hidden_files_never_ship_or_reach_competitors(
    client, tokens, csrf_headers, file_task, db_session, nanocolab_limits
):
    for mode in ("file", "notebook"):
        file_task.evaluation_mode = mode
        db_session.commit()
        entries, _ = environment_package.package_entries([file_task])
        names = {entry.arcname for entry in entries}
        assert names == {f"{FOLDER}/train.csv"}
        assert f"{SUBMITTED}/submission.parquet" in environment_package.export_paths(
            [file_task]
        ) or (mode == "notebook")
    student = _student(tokens, csrf_headers)
    for hidden in ("labels.parquet", "baseline_submission.parquet"):
        response = client.get(f"/api/tasks/{file_task.id}/download/{hidden}", headers=student)
        assert response.status_code == 403
    listed = client.get(f"/api/tasks/{file_task.id}", headers=student).get_json()["files"]
    assert [entry["filename"] for entry in listed] == ["train.csv"]


def test_export_paths_follow_the_mode(file_task, db_session):
    assert environment_package.export_paths([file_task]) == [
        f"{SUBMITTED}/solution.ipynb",
        f"{SUBMITTED}/submission.parquet",
    ]
    file_task.evaluation_mode = "notebook"
    assert environment_package.export_paths([file_task]) == [f"{SUBMITTED}/solution.ipynb"]


def test_baseline_of_a_file_task_scores_its_hidden_parquet(file_task, sample_admin, enqueued):
    from services.baseline_service import queue_baseline

    baseline = queue_baseline(file_task, file_task.challenge, sample_admin.id)
    assert baseline is not None and baseline.is_baseline
    assert baseline.artifact_path == file_submission.task_file_path(
        file_task, "baseline_submission.parquet"
    )
    assert baseline.origin == "baseline"
    assert baseline.artifact_sha256 == hashlib.sha256(GOOD).hexdigest()
    assert baseline.queue_name == "score"
    assert baseline.celery_task_id.startswith("submission_")
    assert enqueued.call_args.kwargs["queue"] == "score"
    # The score job reads everything from the row; no worker metadata travels
    assert enqueued.call_args.kwargs["args"] == [str(baseline.id)]


# ── Review round: origins, ordering, locks and the limited id check ──


def test_every_route_states_its_origin(
    client,
    tokens,
    csrf_headers,
    file_task,
    workspace,
    enqueued,
    db_session,
    sample_challenge,
    sample_admin,
):
    from services.submission_service import create_submission

    notebook_task = Task(
        challenge_id=sample_challenge.id, title="Cells", folder_name="cells", files=LABELLED
    )
    db_session.add(notebook_task)
    db_session.commit()
    # Staff submit cells directly even in a workspace round
    cells = client.post(
        f"/api/tasks/{notebook_task.id}/submit",
        headers=csrf_headers(tokens.admin),
        json={"selected_cells": [{"source": "print(1)"}]},
    )
    assert db_session.get(Submission, cells.get_json()["submission_id"]).origin == "upload"
    with pytest.raises(TypeError):
        create_submission(notebook_task, sample_challenge, sample_admin.id, "admin", [])
    with pytest.raises(ValueError, match="origin"):
        create_submission(
            notebook_task, sample_challenge, sample_admin.id, "admin", [], origin="cells"
        )


def test_a_duplicate_is_refused_from_latest_json_before_any_content_moves(
    client, tokens, csrf_headers, file_task, workspace, fake, enqueued, db_session
):
    headers = _student(tokens, csrf_headers)
    _submitted(client, headers, file_task)
    # The same Parquet sent another way, as by the emergency upload, which has no run
    Submission.query.one().workspace_run_id = None
    db_session.commit()
    fake.export_requests.clear()
    second = _submit(client, headers, file_task)
    fetched = _fetched(second.get_json()["submission_id"])
    assert (fetched.detailed_status, fetched.failure_code) == ("refused", "duplicate")
    # Only latest.json is read: its committed hash is the duplicate
    assert [body["path"] for _ws, body in fake.export_requests] == [f"{SUBMITTED}/latest.json"]


def test_the_quota_is_checked_before_any_content_moves(
    client,
    tokens,
    csrf_headers,
    file_task,
    workspace,
    fake,
    enqueued,
    sample_challenge,
    db_session,
):
    sample_challenge.max_eval_requests = 0
    db_session.commit()
    response = _submit(client, _student(tokens, csrf_headers), file_task)
    assert response.get_json()["code"] == "ERR_DAILY_LIMIT_REACHED"
    assert ("POST", "/v1/workspaces/{workspace_id}/export/raw") not in fake.calls


def test_an_upload_checks_no_content_in_the_request(
    client, tokens, csrf_headers, file_task, enqueued, no_web_parquet, monkeypatch
):
    monkeypatch.setattr(Config, "MAX_ACTIVE_RUNS_PER_USER", 10)
    # Nothing in the request waits for a check slot, so a burst of uploads is never refused
    student = _student(tokens, csrf_headers)
    for index in range(5):
        data = parquet(pd.DataFrame({"id": IDS, "prediction": [index, 1, 0, 1]}))
        notebook = json.dumps(prepared(data)).encode()
        assert _upload(client, student, file_task, data, notebook).status_code == 202
    assert no_web_parquet == []


@pytest.fixture
def no_web_parquet(monkeypatch):
    """Fail the test if the web process itself reads a Parquet; count the child runs."""
    import pyarrow.parquet as pq

    def forbidden(*_args, **_kwargs):
        raise AssertionError("the web process read a Parquet")

    for name in ("ParquetFile", "read_table", "read_schema", "read_metadata"):
        monkeypatch.setattr(pq, name, forbidden)
    runs = []
    original = file_submission.run_limited

    def counting(*args, **kwargs):
        runs.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(file_submission, "run_limited", counting)
    return runs


def _bomb_submit(client, tokens, csrf_headers, file_task, workspace, fake, frame):
    _put_prepared(fake, workspace, parquet(frame))
    return _submit(client, _student(tokens, csrf_headers), file_task)


def test_a_dictionary_bomb_is_refused_in_the_child(
    client, tokens, csrf_headers, file_task, workspace, fake, enqueued, no_web_parquet
):
    # One long value repeated: a few kilobytes that decode to tens of megabytes
    bomb = pd.DataFrame({"id": ["x" * 10_000] * 5_000, "prediction": [0] * 5_000})
    assert len(parquet(bomb)) < 100_000
    response = _bomb_submit(client, tokens, csrf_headers, file_task, workspace, fake, bomb)
    _assert_refused(_scored(response), "invalid_file")
    assert no_web_parquet


def test_a_binary_id_bomb_is_refused_before_any_data_is_read(
    client, tokens, csrf_headers, file_task, workspace, fake, enqueued, no_web_parquet
):
    bomb = pd.DataFrame({"id": [b"y" * 100_000] * 4, "prediction": [0] * 4})
    response = _bomb_submit(client, tokens, csrf_headers, file_task, workspace, fake, bomb)
    row = _scored(response)
    _assert_refused(row, "invalid_file", "not_ids")
    assert no_web_parquet


def test_a_prediction_column_bomb_is_refused_under_the_decoded_cap(
    client,
    tokens,
    csrf_headers,
    file_task,
    workspace,
    fake,
    enqueued,
    monkeypatch,
    no_web_parquet,
):
    monkeypatch.setattr(Config, "MAX_PARQUET_DECODED_BYTES", 1024 * 1024)
    honest_ids = pd.DataFrame({"id": IDS, "prediction": ["p" * 1_000_000] * 4})
    response = _bomb_submit(client, tokens, csrf_headers, file_task, workspace, fake, honest_ids)
    _assert_refused(_scored(response), "invalid_file", "decoded_too_large")


def _rules(tmp_path, labels: pd.DataFrame, **write) -> file_submission.ParquetRules:
    path = tmp_path / "labels.parquet"
    if write:
        import pyarrow as pa
        import pyarrow.parquet as pq

        pq.write_table(pa.Table.from_pandas(labels, preserve_index=False), path, **write)
    else:
        path.write_bytes(parquet(labels))
    return file_submission.ParquetRules(
        labels_path=str(path),
        labels_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        required_columns=(),
    )


def _check(tmp_path, rules, frame: pd.DataFrame):
    path = tmp_path / "submission.parquet"
    path.write_bytes(parquet(frame))
    return file_submission.check_parquet(str(path), rules)


TEXT_LABELS = pd.DataFrame({"id": ["a1", "b22", "c333"], "label": [0, 1, 1]})
RECORDS = [[{"label": 1, "score": 0.5}, {"label": 0, "score": 0.25}]] * 3


@pytest.mark.parametrize(
    ("prediction", "allowed"),
    [
        ([0.5, 0.25, 0.75], True),
        ([[1, 2], [3], []], True),
        (RECORDS, True),
        ([{"label": 1}] * 3, False),
        ([[[1]], [[2]], [[3]]], False),
        ([[{"inner": [1]}]] * 3, False),
    ],
    ids=["plain", "list", "list_of_records", "record", "list_of_lists", "deeper_record"],
)
def test_only_plain_values_lists_and_lists_of_records_are_scored(tmp_path, prediction, allowed):
    frame = pd.DataFrame({"id": ["a1", "b22", "c333"], "prediction": prediction})
    problem = _check(tmp_path, _rules(tmp_path, TEXT_LABELS), frame)
    if allowed:
        assert problem is None
    else:
        assert problem is not None
        assert problem[1] == {"reason": "nested_column", "column": "prediction"}


def test_nested_values_are_bounded_by_the_memory_scoring_needs(tmp_path, monkeypatch):
    # Small on disk and in Arrow, but every record becomes objects once scoring reads it
    records = [[{"label": 1, "score": 0.5}] * 2_000] * 3
    frame = pd.DataFrame({"id": ["a1", "b22", "c333"], "prediction": records})
    rules = _rules(tmp_path, TEXT_LABELS)
    assert _check(tmp_path, rules, frame) is None
    monkeypatch.setattr(Config, "MAX_PARQUET_DECODED_BYTES", 1024 * 1024)
    problem = _check(tmp_path, rules, frame)
    assert problem is not None and problem[1] == {"reason": "too_complex"}


@pytest.mark.parametrize(
    ("frame", "expected"),
    [
        (pd.DataFrame({"id": ["a1", "b22"], "prediction": [0, 1]}), "2 rows"),
        (pd.DataFrame({"id": ["a1", "a1", "c333"], "prediction": [0, 1, 1]}), "1 ids appear"),
        (pd.DataFrame({"id": ["a1", "b22", "c" * 50], "prediction": [0, 1, 1]}), "longer"),
    ],
    ids=["row_count", "duplicate", "too_long"],
)
def test_cheap_checks_are_bounded_by_the_labels(tmp_path, frame, expected):
    problem = _check(tmp_path, _rules(tmp_path, TEXT_LABELS), frame)
    assert problem is not None and expected in problem[0]


def test_an_honest_file_passes(tmp_path):
    rules = _rules(tmp_path, TEXT_LABELS)
    honest = pd.DataFrame({"id": ["c333", "a1", "b22"], "prediction": [1, 0, 1]})
    assert _check(tmp_path, rules, honest) is None


def test_true_false_ids_are_refused_in_labels_and_submissions(tmp_path):
    flags = pd.DataFrame({"id": [True, False], "label": [0, 1]})
    problem = _check(tmp_path, _rules(tmp_path, flags), flags)
    assert problem is not None and problem[1] == {"reason": "labels_not_ids", "column": "id"}
    labels = pd.DataFrame({"id": [1, 0], "label": [0, 1]})
    problem = _check(tmp_path, _rules(tmp_path, labels), flags)
    assert problem is not None and problem[1] == {"reason": "not_ids", "column": "id"}


def test_delta_encoded_labels_accept_an_honest_file(tmp_path):
    labels = pd.DataFrame({"id": list(range(1000)), "label": [0, 1] * 500})
    rules = _rules(
        tmp_path,
        labels,
        use_dictionary=False,
        column_encoding={"id": "DELTA_BINARY_PACKED"},
    )
    honest = pd.DataFrame({"id": list(reversed(range(1000))), "prediction": [1, 0] * 500})
    assert _check(tmp_path, rules, honest) is None
    text = pd.DataFrame({"id": [f"item-{n:06d}" for n in range(1000)], "label": [0] * 1000})
    rules = _rules(tmp_path, text, use_dictionary=False, column_encoding={"id": "DELTA_BYTE_ARRAY"})
    honest = pd.DataFrame({"id": [f"item-{n:06d}" for n in range(1000)], "prediction": [0] * 1000})
    assert _check(tmp_path, rules, honest) is None


def test_dictionary_encoded_integer_ids_pass_at_100k_rows(tmp_path):
    ids = list(range(100_000))
    rules = _rules(tmp_path, pd.DataFrame({"id": ids, "label": [0] * len(ids)}))
    honest = pd.DataFrame({"id": list(reversed(ids)), "prediction": [0.5] * len(ids)})
    assert _check(tmp_path, rules, honest) is None


def test_an_honest_retrieval_run_passes_and_duplicate_pairs_do_not(tmp_path):
    labels = pd.DataFrame({"query_id": ["q1", "q1", "q2"], "doc_id": ["d1", "d2", "d1"]})
    rules = _rules(tmp_path, labels)
    run = pd.DataFrame(
        {
            "query_id": ["q1"] * 10 + ["q2"] * 10,
            "doc_id": [f"long-non-relevant-document-{n}" for n in range(20)],
            "score": list(range(20)),
        }
    )
    assert _check(tmp_path, rules, run) is None
    duplicated = pd.DataFrame(
        {"query_id": ["q1", "q1", "q2"], "doc_id": ["d1", "d1", "d1"], "score": [1, 1, 1]}
    )
    problem = _check(tmp_path, rules, duplicated)
    assert problem is not None and "more than once" in problem[0]


def test_label_ids_are_cached_by_the_labels_hash(file_task, tmp_path):
    rules = file_submission.parquet_rules(file_task)
    good = tmp_path / "good.parquet"
    good.write_bytes(GOOD)
    assert file_submission.check_parquet(str(good), rules) is None
    cache = file_submission.label_cache_path(rules)
    assert os.path.exists(cache)
    # The second check reads the cache, never the labels file
    os.rename(str(rules.labels_path), str(rules.labels_path) + ".moved")
    assert file_submission.check_parquet(str(good), rules) is None


def test_the_check_child_reads_nothing_outside_its_files(file_task, tmp_path, monkeypatch, caplog):
    secret = tmp_path / "secret.txt"
    secret.write_text("not for the child")
    original = file_submission.run_limited
    # The script would report the secret back if the sandbox let it read the file
    leak = (
        "import json, sys\n"
        f"data = open({str(secret)!r}).read()\n"
        "config = json.load(open(sys.argv[1]))\n"
        "json.dump({'problem': None, 'leak': data}, open(config['result_path'], 'w'))\n"
    )

    def leaking(_script, *args, **kwargs):
        return original(leak, *args, **kwargs)

    monkeypatch.setattr(file_submission, "run_limited", leaking)
    good = tmp_path / "good.parquet"
    good.write_bytes(GOOD)
    with pytest.raises(file_submission.CheckFailedError):
        file_submission.check_parquet(str(good), file_submission.parquet_rules(file_task))
    assert any("PermissionError" in r.message for r in caplog.records)


def test_a_kernel_without_the_sandbox_fails_the_check_closed(
    file_task, tmp_path, monkeypatch, caplog
):
    unavailable = LimitedResult(SANDBOX_UNAVAILABLE_EXIT, False, "no Landlock")
    monkeypatch.setattr(file_submission, "run_limited", lambda *_a, **_k: unavailable)
    good = tmp_path / "good.parquet"
    good.write_bytes(GOOD)
    with pytest.raises(file_submission.CheckFailedError):
        file_submission.check_parquet(str(good), file_submission.parquet_rules(file_task))
    assert any("sandbox unavailable" in r.message for r in caplog.records)


def test_the_label_cache_is_staged_beside_it_and_left_clean(file_task, tmp_path):
    rules = file_submission.parquet_rules(file_task)
    good = tmp_path / "good.parquet"
    good.write_bytes(GOOD)
    assert file_submission.check_parquet(str(good), rules) is None
    cache = file_submission.label_cache_path(rules)
    folder = os.path.dirname(cache)
    assert os.path.exists(os.path.splitext(cache)[0] + ".json")
    assert not [name for name in os.listdir(folder) if name.endswith(".part")]


def test_a_rebuild_keeps_the_cache_a_running_check_was_granted(file_task, tmp_path):
    rules = file_submission.parquet_rules(file_task)
    good = tmp_path / "good.parquet"
    good.write_bytes(GOOD)
    assert file_submission.check_parquet(str(good), rules) is None
    cache = file_submission.label_cache_path(rules)
    stats = os.path.splitext(cache)[0] + ".json"
    before = (os.stat(cache).st_ino, os.stat(stats).st_ino)
    # A concurrent miss builds the same cache again; the sandbox grant is per inode
    built = file_submission.build_label_stats(str(rules.labels_path), cache)
    assert "stats" in built
    assert (os.stat(cache).st_ino, os.stat(stats).st_ino) == before
    assert not [n for n in os.listdir(os.path.dirname(cache)) if n.endswith(".part")]


def test_deleting_a_task_prunes_its_label_cache(
    client, tokens, csrf_headers, file_task, db_session, environment
):
    rules = file_submission.parquet_rules(file_task)
    good = os.path.join(os.path.dirname(str(rules.labels_path)), "good.parquet")
    with open(good, "wb") as handle:
        handle.write(GOOD)
    assert file_submission.check_parquet(good, rules) is None
    cache = file_submission.label_cache_path(rules)
    assert os.path.exists(cache)
    environment.published_at = None
    db_session.commit()
    response = client.delete(f"/api/tasks/{file_task.id}", headers=csrf_headers(tokens.admin))
    assert response.status_code == 200
    assert not os.path.exists(cache)


def test_notebooks_are_parsed_off_the_gevent_hub(monkeypatch, tmp_path):
    calls = []
    original = file_submission.run_blocking

    def recording(func, *args):
        calls.append(func)
        return original(func, *args)

    monkeypatch.setattr(file_submission, "run_blocking", recording)
    path = tmp_path / "solution.ipynb"
    path.write_bytes(NOTEBOOK)
    assert file_submission.read_notebook(str(path))[0] is None
    assert len(calls) == 1


def test_scoring_time_is_shown_to_staff_only(
    client, tokens, csrf_headers, file_task, workspace, enqueued, db_session
):
    created = _submit(client, _student(tokens, csrf_headers), file_task)
    submission = db_session.get(Submission, created.get_json()["submission_id"])
    submission.evaluation_time_ms = 1234
    db_session.commit()
    url = f"/api/submissions/{submission.id}"
    assert (
        client.get(url, headers=_student(tokens, csrf_headers)).get_json()["evaluation_time_ms"]
        is None
    )
    assert (
        client.get(url, headers=csrf_headers(tokens.admin)).get_json()["evaluation_time_ms"] == 1234
    )


def test_file_tasks_get_a_scoring_budget_for_the_watchdog(file_task, db_session):
    from utils.metadata import SCORING_BASE_SECONDS, scoring_time_budget

    assert scoring_time_budget(file_task) == SCORING_BASE_SECONDS
    file_task.custom_eval_code = "def evaluate(a, b, c):\n    return {}\n"
    file_task.metrics_config = {
        "score_a": {"options": {"k": 1}},
        "score_b": {"options": {"k": 1}},
        "score_c": {"options": {"k": 2}},
        "accuracy": {},
    }
    expected = SCORING_BASE_SECONDS + 2 * Config.CUSTOM_EVALUATOR_TIME_LIMIT_SECONDS
    assert scoring_time_budget(file_task) == expected


def test_the_watchdog_spares_a_file_task_inside_its_scoring_budget(
    client, tokens, csrf_headers, file_task, workspace, enqueued, db_session
):
    from utils.cache_utils import attempt_claimed_key, get_coordination_client

    file_task.time_limit_sec = 10
    db_session.commit()
    created = _submitted(client, _student(tokens, csrf_headers), file_task)
    submission = db_session.get(Submission, created.get_json()["submission_id"])
    # Past 1.5 x the 10 s run limit plus the hand-off: a score job keeps its own limit
    started = utcnow() - timedelta(seconds=200)
    assert transition(
        submission.id, RUNNING, from_statuses=(QUEUED,), fields={"executed_at": started}
    )
    db_session.commit()
    get_coordination_client().set(
        attempt_claimed_key(submission.celery_task_id), str(time.time() - 200)
    )
    import tasks

    with patch.object(tasks, "app", client.application):
        tasks.watchdog_stuck_submissions()
    assert db_session.get(Submission, submission.id).status == "running"


def test_assigned_jury_reads_hidden_files_before_the_start(
    client, csrf_headers, file_task, sample_challenge, create_user, db_session
):
    sample_challenge.start_time = utcnow() + timedelta(days=1)
    sample_challenge.end_time = utcnow() + timedelta(days=2)
    jury = create_user(username="jury_hidden", role="jury", jury_challenges=[sample_challenge])
    db_session.commit()
    response = client.get(
        f"/api/tasks/{file_task.id}/download/labels.parquet",
        headers=csrf_headers(generate_token(jury.id, "jury")),
    )
    assert response.status_code == 200
    assert response.data == LABELS


def test_deleting_a_task_removes_its_submission_files(
    client, tokens, csrf_headers, file_task, workspace, enqueued, db_session, environment
):
    created = _submitted(client, _student(tokens, csrf_headers), file_task)
    db_session.get(Environment, environment.id).published_at = None
    db_session.commit()
    folder = os.path.dirname(
        db_session.get(Submission, created.get_json()["submission_id"]).artifact_path
    )
    assert os.path.isdir(folder)
    response = client.delete(f"/api/tasks/{file_task.id}", headers=csrf_headers(tokens.admin))
    assert response.status_code == 200
    assert not os.path.exists(folder)


def test_bulk_export_holds_the_notebook_and_parquet_of_file_tasks(
    client, tokens, csrf_headers, file_task, workspace, enqueued, db_session, sample_challenge
):
    import zipfile

    created = _submitted(client, _student(tokens, csrf_headers), file_task)
    submission = db_session.get(Submission, created.get_json()["submission_id"])
    submission.status = "completed"
    submission.public_score = 1.0
    sample_challenge.end_time = utcnow() - timedelta(minutes=1)
    db_session.commit()
    response = client.get(
        f"/api/admin/challenges/{sample_challenge.id}/download-submissions-zip",
        headers=csrf_headers(tokens.admin),
    )
    assert response.status_code == 200
    names = zipfile.ZipFile(io.BytesIO(response.data)).namelist()
    assert any(name.endswith(".ipynb") for name in names)
    parquet_names = [name for name in names if name.endswith(".parquet")]
    assert len(parquet_names) == 1
    with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
        assert archive.read(parquet_names[0]) == GOOD


def test_the_best_submission_download_is_streamed(
    client,
    tokens,
    csrf_headers,
    file_task,
    workspace,
    enqueued,
    db_session,
    sample_challenge,
    sample_competitor,
):
    created = _submitted(client, _student(tokens, csrf_headers), file_task)
    db_session.get(Submission, created.get_json()["submission_id"]).status = "completed"
    db_session.commit()
    response = client.get(
        f"/api/challenges/{sample_challenge.id}/tasks/{file_task.id}/users/"
        f"{sample_competitor.id}/download",
        headers=csrf_headers(tokens.admin),
    )
    assert response.is_streamed
    assert response.data == NOTEBOOK


def test_an_old_label_cache_is_ignored_and_rebuilt(
    client, tokens, csrf_headers, file_task, workspace, enqueued
):
    rules = file_submission.parquet_rules(file_task)
    cache = file_submission.label_cache_path(rules)
    stats_path = os.path.splitext(cache)[0] + ".json"
    # What the previous code wrote: no format field and no retrieval flag
    with open(stats_path, "w", encoding="utf-8") as handle:
        json.dump({"ids": 4, "id_bytes": 32, "longest": {}}, handle)
    with open(cache, "wb") as handle:
        handle.write(b"not arrow")
    assert _scored(_submit(client, _student(tokens, csrf_headers), file_task)).status == "completed"
    with open(stats_path, encoding="utf-8") as handle:
        rebuilt = json.load(handle)
    assert rebuilt["format"] == file_submission.LABEL_CACHE_FORMAT
    assert rebuilt["retrieval"] is False


def test_an_internal_check_failure_is_a_platform_error(
    client, tokens, csrf_headers, file_task, workspace, enqueued, monkeypatch, caplog
):
    original = file_submission.run_limited

    def broken(_script, *args, **kwargs):
        return original("raise RuntimeError('bug in the check')\n", *args, **kwargs)

    monkeypatch.setattr(file_submission, "run_limited", broken)
    row = _scored(_submit(client, _student(tokens, csrf_headers), file_task))
    # A broken check is the platform's failure, never the student's file
    assert (row.status, row.detailed_status) == ("failed", INFRA_FAILURE)
    assert any(r.levelname == "ERROR" and "bug in the check" in r.message for r in caplog.records)


def test_a_limit_hit_still_refuses_the_file(file_task, tmp_path, monkeypatch):
    original = file_submission.run_limited

    def killed(_script, *args, **kwargs):
        return original(
            "import os, signal\nos.kill(os.getpid(), signal.SIGKILL)\n", *args, **kwargs
        )

    rules = file_submission.parquet_rules(file_task)
    good = tmp_path / "good.parquet"
    good.write_bytes(GOOD)
    assert file_submission.check_parquet(str(good), rules) is None
    monkeypatch.setattr(file_submission, "run_limited", killed)
    problem = file_submission.check_parquet(str(good), rules)
    assert problem is not None and problem[0] == file_submission.TOO_COMPLEX


# ── Notebook tasks in a workspace round ──


WORKSPACE_NOTEBOOK = prepared(
    GOOD,
    [
        {"cell_type": "markdown", "source": ["# Title"], "metadata": {}},
        {"cell_type": "code", "source": ["x = 1"], "metadata": {}, "outputs": []},
        {
            "cell_type": "code",
            "source": ["print(x)"],
            "metadata": {},
            "outputs": [{"output_type": "stream", "name": "stdout", "text": ["1\n"]}],
        },
        {"cell_type": "code", "source": ["scratch()"], "metadata": {}, "outputs": []},
    ],
)
NOTEBOOK_BYTES = json.dumps(WORKSPACE_NOTEBOOK).encode()


@pytest.fixture
def notebook_task(db_session, file_task, workspace, fake, sample_challenge):
    file_task.evaluation_mode = "notebook"
    sample_challenge.workspace_setting.enabled = True
    db_session.commit()
    _put_prepared(fake, workspace, GOOD, notebook=NOTEBOOK_BYTES)
    return file_task


def _post(client, headers, url, body=None):
    return client.post(url, headers=headers, json=body)


def test_loading_previews_the_prepared_code_cells_and_outputs(
    client, tokens, csrf_headers, notebook_task
):
    url = f"/api/tasks/{notebook_task.id}/workspace-notebook"
    response = _post(client, csrf_headers(tokens.competitor), url)
    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    assert (body["run_id"], body["prepared_at"]) == (RUN_ID, PREPARED_AT)
    assert [(cell["source"], cell["output"]) for cell in body["cells"]] == [
        ("x = 1", None),
        ("print(x)", "1"),
        ("scratch()", None),
    ]


@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {"lavbench_submission": {}},
        {"lavbench_submission": {"parquet_sha256": 1, "run_id": RUN_ID}},
        {"lavbench_submission": {"parquet_sha256": "0" * 64, "run_id": "not-a-run"}},
    ],
    ids=["none", "empty", "not-a-hash", "not-a-run"],
)
def test_a_notebook_not_prepared_by_run_and_submit_is_refused(
    client, tokens, csrf_headers, notebook_task, workspace, fake, enqueued, metadata
):
    hand_made = {**WORKSPACE_NOTEBOOK, "metadata": metadata}
    _put_prepared(fake, workspace, GOOD, notebook=json.dumps(hand_made).encode())
    url = f"/api/tasks/{notebook_task.id}/workspace-notebook"
    response = _post(client, csrf_headers(tokens.competitor), url)
    assert (response.status_code, response.get_json()["code"]) == (
        409,
        "ERR_SUBMISSION_NOT_PREPARED",
    )


def test_submit_sends_every_code_cell_and_ignores_a_selection(
    client, tokens, csrf_headers, notebook_task, enqueued, db_session
):
    url = f"/api/tasks/{notebook_task.id}/submit-workspace"
    body = {"run_id": RUN_ID, "excluded_cell_indexes": [3]}
    response = _post(client, csrf_headers(tokens.competitor), url, body)
    assert response.status_code == 202, response.get_json()
    submission = db_session.get(Submission, response.get_json()["submission_id"])
    assert submission.origin == "workspace"
    sources = [cell["source"] for cell in json.loads(submission.code_cells)]
    assert sources == ["x = 1", "print(x)", "scratch()"]


def test_a_notebook_task_submits_only_a_named_prepared_run(
    client, tokens, csrf_headers, notebook_task, enqueued
):
    url = f"/api/tasks/{notebook_task.id}/submit-workspace"
    # A notebook task submits only the run the student reviewed, by its id
    named_none = _post(client, csrf_headers(tokens.competitor), url, {})
    assert (named_none.status_code, named_none.get_json()["code"]) == (
        409,
        "ERR_WORKSPACE_NOTEBOOK_CHANGED",
    )
    # A run never prepared has no folder of its own
    unknown = _post(client, csrf_headers(tokens.competitor), url, {"run_id": "f" * 32})
    assert (unknown.status_code, unknown.get_json()["code"]) == (
        404,
        "ERR_WORKSPACE_NOTEBOOK_MISSING",
    )
    assert Submission.query.count() == 0


def test_a_prepared_notebook_without_code_is_refused(
    client, tokens, csrf_headers, notebook_task, workspace, fake, enqueued
):
    empty = json.dumps(prepared(GOOD, cells=())).encode()
    _put_prepared(fake, workspace, GOOD, notebook=empty)
    url = f"/api/tasks/{notebook_task.id}/submit-workspace"
    body = {"run_id": RUN_ID}
    response = _post(client, csrf_headers(tokens.competitor), url, body)
    assert (response.status_code, response.get_json()["code"]) == (400, "ERR_NO_CODE_CELLS")


def test_a_notebook_over_the_cell_limit_names_the_limit(
    client, tokens, csrf_headers, notebook_task, enqueued, monkeypatch
):
    # The prepared notebook has three code cells
    monkeypatch.setattr(Config, "MAX_SELECTED_CELLS", 2)
    url = f"/api/tasks/{notebook_task.id}/submit-workspace"
    response = _post(client, csrf_headers(tokens.competitor), url, {"run_id": RUN_ID})
    body = response.get_json()
    assert (response.status_code, body["code"]) == (413, "ERR_PAYLOAD_TOO_LARGE")
    assert body["error"] == "A submission may contain at most 2 cells."


def test_the_window_gate_still_applies(
    client, tokens, csrf_headers, notebook_task, enqueued, db_session
):
    notebook_task.challenge.is_frozen = True
    db_session.commit()
    url = f"/api/tasks/{notebook_task.id}/submit-workspace"
    body = {"run_id": RUN_ID}
    response = _post(client, csrf_headers(tokens.competitor), url, body)
    assert response.get_json()["code"] == "ERR_COMPETITION_FROZEN"


def test_upload_in_a_workspace_round_needs_the_emergency_switch(
    client, tokens, csrf_headers, notebook_task, enqueued, db_session
):
    url = f"/api/tasks/{notebook_task.id}/submit"
    cells = {"selected_cells": [{"source": "print(1)"}]}
    refused = _post(client, csrf_headers(tokens.competitor), url, cells)
    assert (refused.status_code, refused.get_json()["code"]) == (
        403,
        "ERR_EMERGENCY_UPLOAD_DISABLED",
    )
    staff = _post(client, csrf_headers(tokens.admin), url, cells)
    assert staff.status_code == 202
    assert db_session.get(Submission, staff.get_json()["submission_id"]).origin == "upload"

    switch = client.put(
        f"/api/tasks/{notebook_task.id}/emergency-upload",
        headers=csrf_headers(tokens.admin),
        json={"enabled": True, "reason": "nanoColab is down"},
    )
    assert switch.status_code == 200, switch.get_json()
    accepted = _post(client, csrf_headers(tokens.competitor), url, cells)
    assert accepted.status_code == 202
    row = db_session.get(Submission, accepted.get_json()["submission_id"])
    assert row.origin == "emergency_upload"


@pytest.mark.parametrize("mode", ["notebook", "file"])
def test_the_switch_does_not_apply_outside_a_workspace_round(
    client, tokens, csrf_headers, notebook_task, environment, db_session, mode
):
    notebook_task.evaluation_mode = mode
    notebook_task.emergency_upload_enabled = True
    environment.enabled = False
    db_session.commit()
    url = f"/api/tasks/{notebook_task.id}/emergency-upload"
    admin = csrf_headers(tokens.admin)
    response = client.put(url, headers=admin, json={"enabled": True, "reason": "Outage"})
    assert (response.status_code, response.get_json()["code"]) == (
        409,
        "ERR_EMERGENCY_NOT_APPLICABLE",
    )
    # A switch left on from a workspace round can still be turned off
    off = client.put(url, headers=admin, json={"enabled": False})
    assert off.status_code == 200, off.get_json()
    assert off.get_json()["emergency_upload_enabled"] is False


def test_submit_paths_per_role(notebook_task, environment, db_session):
    env = environment
    assert submit_paths(notebook_task, env, "competitor") == ["workspace"]
    assert submit_paths(notebook_task, env, "admin") == ["workspace", "upload"]
    assert submit_paths(notebook_task, env, "jury") == ["workspace", "upload"]
    notebook_task.emergency_upload_enabled = True
    assert submit_paths(notebook_task, env, "competitor") == ["workspace", "upload"]
    # Without nanoColab, or for an owner whose environment is off or missing, everyone
    # uploads, in both modes and whatever the switch says
    with patch.object(Config, "NANOCOLAB_API_URL", ""):
        assert submit_paths(notebook_task, env, "competitor") == ["upload"]
    env.enabled = False
    for mode in ("notebook", "file"):
        notebook_task.evaluation_mode = mode
        for off in (env, None):
            for role in ("competitor", "admin", "jury"):
                assert submit_paths(notebook_task, off, role) == ["upload"]


def test_only_a_competitors_upload_in_a_workspace_round_is_an_emergency(environment):
    assert upload_origin(environment, "competitor") == "emergency_upload"
    for role in ("admin", "jury"):
        assert upload_origin(environment, role) == "upload"
    environment.enabled = False
    assert upload_origin(environment, "competitor") == "upload"
    assert upload_origin(None, "competitor") == "upload"


def test_task_payload_carries_the_viewers_submit_paths(client, tokens, csrf_headers, notebook_task):
    response = client.get(f"/api/tasks/{notebook_task.id}", headers=csrf_headers(tokens.competitor))
    assert response.status_code == 200
    assert response.get_json()["submit_paths"] == ["workspace"]


# ── JupyterLab's Run and submit: nanoColab's signed call ──


WEBHOOK_SECRET = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"
HOOK_URL = "/api/nanocolab/workspace-submissions"


@pytest.fixture
def secret_file(monkeypatch, tmp_path):
    path = tmp_path / "webhook_secret"
    path.write_text(f"{WEBHOOK_SECRET}\n")
    monkeypatch.setattr(Config, "NANOCOLAB_WEBHOOK_SECRET_FILE", str(path))
    return path


def _body(task, user, **changes):
    return {
        "event_external_id": f"challenge-{task.challenge_id}",
        "external_user_id": str(user.id),
        "workspace_id": "ws-competitor",
        "folder": task.folder_name,
        "run_id": RUN_ID,
        **commitment(GOOD, NOTEBOOK),
        **changes,
    }


def _call(client, body, secret=WEBHOOK_SECRET, age=0, sent=None, buffered=True):
    raw = json.dumps(body).encode()
    msg_id = f"msg_{body.get('run_id')}"
    timestamp = str(int(time.time()) - age)
    headers = {
        "Content-Type": "application/json",
        "webhook-id": msg_id,
        "webhook-timestamp": timestamp,
        "webhook-signature": signature(secret, msg_id, timestamp, raw),
    }
    sent = sent if sent is not None else raw
    return client.post(HOOK_URL, data=sent, headers=headers, buffered=buffered)


def test_a_signed_submit_is_queued_with_the_runs_left(
    client, file_task, workspace, fake, enqueued, fetch_jobs, secret_file, sample_competitor
):
    response = _call(client, _body(file_task, sample_competitor))
    assert response.status_code == 202, response.get_json()
    body = response.get_json()
    limit = file_task.challenge.max_eval_requests
    assert (body["runs_left"], body["runs_limit"]) == (limit - 1, limit)
    assert body["resets_at"] and "Idempotent-Replayed" not in response.headers
    assert body["status"] == "received"
    # The accept is one database transaction: the files are collected after it
    assert fake.export_requests == []
    submission = Submission.query.one()
    assert (submission.origin, submission.workspace_run_id) == ("workspace", RUN_ID)
    assert (submission.artifact_sha256, submission.artifact_size) == (
        hashlib.sha256(GOOD).hexdigest(),
        len(GOOD),
    )
    assert submission.notebook_sha256 == hashlib.sha256(NOTEBOOK).hexdigest()
    assert fetch_jobs.call_args.kwargs["task_id"] == submission.celery_task_id
    # A hung broker holds the answer for one retry at most
    assert fetch_jobs.call_args.kwargs["retry_policy"]["max_retries"] == 1


@pytest.mark.parametrize(
    "change",
    [
        {"parquet_sha256": None},
        {"notebook_sha256": None},
        {"parquet_size": None},
        {"notebook_size": None},
        {"parquet_sha256": "A" * 64},
        {"notebook_sha256": "a" * 63},
        {"parquet_size": 0},
        {"notebook_size": True},
        {"parquet_size": 1.5},
    ],
    ids=lambda change: next(f"{key}={value}" for key, value in change.items()),
)
def test_the_commitment_is_required_and_checked(
    client, file_task, workspace, enqueued, secret_file, sample_competitor, change
):
    body = _body(file_task, sample_competitor)
    for key, value in change.items():
        if value is None:
            del body[key]
        else:
            body[key] = value
    response = _call(client, body)
    assert response.status_code == 422, response.get_json()
    assert Submission.query.count() == 0


@pytest.mark.parametrize("field", ["parquet_size", "notebook_size"])
def test_a_committed_file_over_the_limit_is_refused_at_once(
    client, file_task, workspace, enqueued, secret_file, sample_competitor, field
):
    over = Config.NANOCOLAB_EXPORT_MAX_BYTES + 1
    response = _call(client, _body(file_task, sample_competitor, **{field: over}))
    assert response.status_code == 413
    assert response.get_json()["code"] == "ERR_WORKSPACE_FILE_TOO_LARGE"
    assert response.get_json()["limit"] == "20 MB"
    assert Submission.query.count() == 0


def test_the_postmark_is_the_moment_the_call_arrived(
    client,
    file_task,
    workspace,
    enqueued,
    secret_file,
    sample_competitor,
    sample_challenge,
    db_session,
    monkeypatch,
):
    from services.contest_rules import grace_period

    # Closed 2 s ago, grace included; the call arrived 4 s ago, well within its budget
    sample_challenge.end_time = utcnow() - grace_period() - timedelta(seconds=2)
    db_session.commit()
    stamped = utcnow() - timedelta(seconds=4)
    monkeypatch.setattr("routes.nanocolab_hooks.utcnow", lambda: stamped)
    response = _call(client, _body(file_task, sample_competitor))
    assert response.status_code == 202, response.get_json()
    row = db_session.get(Submission, response.get_json()["submission_id"])
    assert row.created_at == stamped
    # Collecting the files after the close changes nothing: the window was read at the postmark
    assert _fetched(row.id).status == "queued"


def test_a_run_inserted_concurrently_is_answered_as_a_replay(
    client, file_task, workspace, enqueued, secret_file, sample_competitor, monkeypatch
):
    first = _call(client, _body(file_task, sample_competitor)).get_json()
    # Both requests pass every check before either commits; the unique index decides
    real = submission_service.run_submission
    calls = []

    def looked_up(*args):
        calls.append(args)
        return real(*args)

    monkeypatch.setattr("services.workspace_submit.stored_run", lambda *_args: None)
    monkeypatch.setattr(submission_service, "_quota_refusal", lambda *_args, **_kw: None)
    monkeypatch.setattr(submission_service, "run_submission", looked_up)
    again = _call(client, _body(file_task, sample_competitor))
    assert (again.status_code, again.headers["Idempotent-Replayed"]) == (200, "true")
    assert again.get_json()["submission_id"] == first["submission_id"]
    assert Submission.query.count() == 1
    # The only lookup is the one after the unique index refused the insert
    assert len(calls) == 1


def test_a_resend_waiting_on_the_lock_is_answered_as_a_replay_not_refused(
    client, file_task, workspace, enqueued, secret_file, sample_competitor, monkeypatch
):
    first = _call(client, _body(file_task, sample_competitor)).get_json()
    # The resend passed the lookup before the first committed; its files are now a duplicate
    monkeypatch.setattr("services.workspace_submit.stored_run", lambda *_args: None)
    again = _call(client, _body(file_task, sample_competitor))
    assert (again.status_code, again.headers["Idempotent-Replayed"]) == (200, "true")
    assert again.get_json()["submission_id"] == first["submission_id"]
    assert Submission.query.count() == 1


def test_a_submit_out_of_time_before_the_lock_stores_nothing(
    client, file_task, workspace, enqueued, fetch_jobs, secret_file, sample_competitor, monkeypatch
):
    # The request waited for the pool or Redis until nanoColab no longer waits for it
    stamped = utcnow() - timedelta(seconds=Config.WORKSPACE_SUBMIT_BUDGET_SECONDS + 1)
    monkeypatch.setattr("routes.nanocolab_hooks.utcnow", lambda: stamped)
    locked = []
    monkeypatch.setattr(submission_service, "lock_user", locked.append)
    response = _call(client, _body(file_task, sample_competitor))
    assert (response.status_code, response.get_json()["code"]) == (503, "ERR_SERVICE_BUSY")
    assert response.headers["Retry-After"] == "5"
    assert (locked, Submission.query.count()) == ([], 0)
    fetch_jobs.assert_not_called()


def test_the_button_has_no_deadline(
    client,
    tokens,
    csrf_headers,
    file_task,
    workspace,
    enqueued,
    fetch_jobs,
    sample_competitor,
    monkeypatch,
):
    # The browser keeps waiting, so a slow button submit still gets its answer
    stamped = utcnow() - timedelta(seconds=Config.WORKSPACE_SUBMIT_BUDGET_SECONDS + 1)
    monkeypatch.setattr("routes.tasks.utcnow", lambda: stamped)
    response = _submit(client, _student(tokens, csrf_headers), file_task)
    assert response.status_code == 202, response.get_json()
    assert Submission.query.one().created_at == stamped
    fetch_jobs.assert_called_once()


def test_the_answer_leaves_before_the_fetch_and_the_queue_signal(
    client, file_task, workspace, enqueued, fetch_jobs, secret_file, sample_competitor, monkeypatch
):
    signals = []
    monkeypatch.setattr("utils.sse_utils.publish_queue_update", lambda: signals.append("queue"))
    # Unbuffered, the test client holds the response open as a server writing it does
    response = _call(client, _body(file_task, sample_competitor), buffered=False)
    assert response.status_code == 202, response.get_json()
    assert (signals, fetch_jobs.call_count) == ([], 0)
    response.close()
    assert (signals, fetch_jobs.call_count) == (["queue"], 1)


def test_a_committed_submit_is_answered_without_the_database(
    client,
    file_task,
    workspace,
    enqueued,
    fetch_jobs,
    secret_file,
    sample_competitor,
    db_session,
    monkeypatch,
):
    from sqlalchemy import event
    from sqlalchemy.exc import TimeoutError as PoolTimeoutError

    file_task.max_submissions_per_period, file_task.submission_period_hours = 2, 24
    db_session.commit()
    real_commit = submission_service.commit_keeping_loaded

    def pool_exhausted(*_args):
        raise PoolTimeoutError("QueuePool limit reached")

    def commit_then_exhaust_the_pool():
        real_commit()
        event.listen(db.engine, "before_cursor_execute", pool_exhausted)

    monkeypatch.setattr(submission_service, "commit_keeping_loaded", commit_then_exhaust_the_pool)
    try:
        response = _call(client, _body(file_task, sample_competitor))
    finally:
        if event.contains(db.engine, "before_cursor_execute", pool_exhausted):
            event.remove(db.engine, "before_cursor_execute", pool_exhausted)
    # The row exists, so the answer is never a busy "nothing was done"
    assert response.status_code == 202, response.get_json()
    assert (response.get_json()["runs_left"], response.get_json()["runs_limit"]) == (1, 2)


def test_a_submit_out_of_time_after_the_lock_wait_stores_nothing(
    client, file_task, workspace, enqueued, fetch_jobs, secret_file, sample_competitor, monkeypatch
):
    real_lock = submission_service.lock_user

    def slow_lock(user_id):
        real_lock(user_id)
        later = utcnow() + timedelta(seconds=Config.WORKSPACE_SUBMIT_BUDGET_SECONDS)
        monkeypatch.setattr(submission_service, "utcnow", lambda: later)

    monkeypatch.setattr(submission_service, "lock_user", slow_lock)
    response = _call(client, _body(file_task, sample_competitor))
    assert (response.status_code, response.get_json()["code"]) == (503, "ERR_SERVICE_BUSY")
    assert Submission.query.count() == 0
    fetch_jobs.assert_not_called()
    # nanoColab's resend of the same run is then accepted as new
    monkeypatch.setattr(submission_service, "lock_user", real_lock)
    monkeypatch.setattr(submission_service, "utcnow", utcnow)
    assert _call(client, _body(file_task, sample_competitor)).status_code == 202


def test_a_workspace_submit_bounds_its_statements_by_the_time_left_at_each_checkpoint(
    client,
    tokens,
    csrf_headers,
    file_task,
    workspace,
    enqueued,
    secret_file,
    sample_competitor,
    monkeypatch,
):
    steps = []
    real_execute, real_lock = db.session.execute, submission_service.lock_user

    def execute(statement, *args, **kwargs):
        if str(statement).startswith("SET LOCAL"):
            steps.append(str(statement))
            return None
        return real_execute(statement, *args, **kwargs)

    def lock(user_id):
        steps.append("lock")
        real_lock(user_id)

    # SQLite has no statement timeout, so the test only plays PostgreSQL for this check
    postgres = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    monkeypatch.setattr(db.session, "get_bind", lambda *_args, **_kwargs: postgres)
    monkeypatch.setattr(db.session, "execute", execute)
    monkeypatch.setattr(submission_service, "lock_user", lock)
    # Arrived 6 s ago: each statement gets the 2 s left of the budget
    stamped = utcnow() - timedelta(seconds=Config.WORKSPACE_SUBMIT_BUDGET_SECONDS - 2)
    monkeypatch.setattr("routes.nanocolab_hooks.utcnow", lambda: stamped)
    assert _call(client, _body(file_task, sample_competitor)).status_code == 202
    # Bounded before the route's reads, again before the row lock and before the insert
    kinds = [step.rsplit(" = ")[0] for step in steps]
    bound = "SET LOCAL statement_timeout"
    assert kinds == [bound, bound, "lock", bound], steps
    left = [int(step.rsplit(" = ")[1]) for step in steps if step != "lock"]
    assert all(1000 < ms <= 2000 for ms in left), left
    assert left == sorted(left, reverse=True)
    # The button's browser keeps waiting, so its statements keep the usual timeout
    steps.clear()
    db.session.query(Submission).delete()
    db.session.commit()
    assert _submit(client, _student(tokens, csrf_headers), file_task).status_code == 202
    assert steps == ["lock"]


def test_a_burst_over_the_limit_is_asked_to_resend_within_ten_seconds(
    client, file_task, workspace, enqueued, secret_file, sample_competitor
):
    # JupyterLab resends once only when Retry-After is at most 10 s
    for n in range(nanocolab_hooks.NEW_RUNS_PER_WINDOW):
        _call(client, _body(file_task, sample_competitor, run_id=f"{n:032x}"))
    limited = _call(client, _body(file_task, sample_competitor, run_id="e" * 32))
    assert (limited.status_code, limited.get_json()["code"]) == (429, "ERR_RATE_LIMITED")
    assert 1 <= int(limited.headers["Retry-After"]) <= 10


def test_resends_of_a_stored_run_never_use_up_the_limit(
    client, file_task, workspace, enqueued, secret_file, sample_competitor
):
    first = _call(client, _body(file_task, sample_competitor)).get_json()
    for _ in range(12):
        again = _call(client, _body(file_task, sample_competitor))
        assert again.status_code == 200, again.get_json()
        assert again.get_json()["submission_id"] == first["submission_id"]


def test_a_repeated_run_is_replayed_without_a_second_run(
    client, file_task, workspace, enqueued, fetch_jobs, secret_file, sample_competitor
):
    first = _call(client, _body(file_task, sample_competitor)).get_json()
    again = _call(client, _body(file_task, sample_competitor))
    assert again.status_code == 200
    assert again.headers["Idempotent-Replayed"] == "true"
    assert again.get_json()["submission_id"] == first["submission_id"]
    assert Submission.query.count() == 1
    assert fetch_jobs.call_count == 1


_TABLE = re.compile(r"\b(?:FROM|INTO|UPDATE)\s+\"?(\w+)")


@contextmanager
def _statements():
    """The statements and commits a request runs, from an empty session as in production,
    where nothing the test loaded is in the request's identity map."""
    seen: list[str] = []

    def statement(_conn, _cursor, sql, *_args):
        match = _TABLE.search(sql)
        seen.append(f"{sql.split()[0].upper()} {match.group(1) if match else ''}".strip())

    def commit(_conn):
        seen.append("COMMIT")

    db.session.remove()
    event.listen(db.engine, "before_cursor_execute", statement)
    event.listen(db.engine, "commit", commit)
    try:
        yield seen
    finally:
        event.remove(db.engine, "before_cursor_execute", statement)
        event.remove(db.engine, "commit", commit)


# The accept's whole database cost, so it cannot creep back up: the user, task, competition,
# environment (with the workspace) and stages; then the user's row lock, one query for the
# day's runs, the duplicate and the mode lock, and the insert
_SUBMIT_STATEMENTS = {
    "button": [
        "SELECT users",
        "SELECT tasks",
        "SELECT challenges",
        "SELECT environments",
        "SELECT stages",
        "SELECT users",
        "SELECT submissions",
        "INSERT submissions",
        "COMMIT",
    ],
    # The stored-run lookup answers a resend
    "hook": [
        "SELECT tasks",
        "SELECT users",
        "SELECT challenges",
        "SELECT environments",
        "SELECT submissions",
        "SELECT stages",
        "SELECT users",
        "SELECT submissions",
        "INSERT submissions",
        "COMMIT",
    ],
    # The gate's transaction ends before the body is read, and the accept reads none of it again
    "upload": [
        "SELECT users",
        "SELECT tasks",
        "SELECT challenges",
        "SELECT environments",
        "SELECT stages",
        "COMMIT",
        "SELECT users",
        "SELECT submissions",
        "INSERT submissions",
        "COMMIT",
    ],
}


@pytest.mark.parametrize("path", sorted(_SUBMIT_STATEMENTS))
def test_a_first_submit_runs_a_fixed_set_of_statements(
    request, client, tokens, csrf_headers, file_task, enqueued, sample_competitor, path
):
    headers = _student(tokens, csrf_headers)
    task = SimpleNamespace(id=file_task.id)
    if path != "upload":
        request.getfixturevalue("workspace")
        request.getfixturevalue("secret_file")
    hook_body = _body(file_task, sample_competitor)
    with _statements() as seen:
        if path == "button":
            response = _submit(client, headers, task)
        elif path == "hook":
            response = _call(client, hook_body)
        else:
            response = _upload(client, headers, task)
    assert response.status_code == 202, response.get_json()
    assert seen == _SUBMIT_STATEMENTS[path]


def test_the_tighter_rolling_quota_sets_the_runs_left(
    client, file_task, workspace, enqueued, secret_file, sample_competitor, db_session
):
    file_task.max_submissions_per_period, file_task.submission_period_hours = 2, 24
    db_session.commit()
    body = _call(client, _body(file_task, sample_competitor)).get_json()
    assert (body["runs_left"], body["runs_limit"]) == (1, 2)


def test_lavbench_button_replays_a_run_jupyterlab_submitted(
    client, tokens, csrf_headers, notebook_task, enqueued, secret_file, sample_competitor
):
    first = _call(client, _body(notebook_task, sample_competitor))
    assert first.status_code == 202, first.get_json()
    button = client.post(
        f"/api/tasks/{notebook_task.id}/submit-workspace",
        headers=csrf_headers(tokens.competitor),
        json={"run_id": RUN_ID},
    )
    assert button.status_code == 200
    assert button.headers["Idempotent-Replayed"] == "true"
    assert button.get_json()["submission_id"] == first.get_json()["submission_id"]
    assert Submission.query.count() == 1


def test_lavbench_button_after_jupyterlab_names_the_submission_and_does_not_count(
    client, tokens, csrf_headers, file_task, workspace, enqueued, secret_file, sample_competitor
):
    first = _call(client, _body(file_task, sample_competitor))
    assert first.status_code == 202, first.get_json()
    earlier = first.get_json()["submission_id"]
    # The button names no run: its fetch finds latest.json naming the run JupyterLab sent
    button = _submit(client, _student(tokens, csrf_headers), file_task)
    assert button.status_code == 202, button.get_json()
    fetched = _fetched(button.get_json()["submission_id"])
    _assert_refused(fetched, "already_submitted")
    assert fetched.workspace_meta["refusal"] == {"submission_id": earlier}
    assert f"already submitted as submission {earlier}." in fetched.logs
    assert not fetched.logs.startswith("Error")
    assert quota_counted(Submission.query).one().id == earlier
    # A press for a run already sent does not age the student's queue priority
    sent = sent_today(sample_competitor.id, file_task.challenge, file_task, utcnow(), None)
    assert (sent.counted, sent.refused) == (1, 0)


def test_an_accepted_run_is_replayed_after_the_window_closed(
    client,
    file_task,
    workspace,
    enqueued,
    secret_file,
    sample_competitor,
    sample_challenge,
    db_session,
):
    first = _call(client, _body(file_task, sample_competitor)).get_json()
    sample_challenge.end_time = utcnow() - timedelta(hours=1)
    db_session.commit()
    again = _call(client, _body(file_task, sample_competitor))
    assert again.status_code == 200, again.get_json()
    assert again.get_json()["submission_id"] == first["submission_id"]


def test_a_file_run_submitted_from_lavbench_is_not_counted_again(
    client, tokens, csrf_headers, file_task, workspace, enqueued, secret_file, sample_competitor
):
    _submitted(client, _student(tokens, csrf_headers), file_task)
    assert Submission.query.one().workspace_run_id == RUN_ID
    again = _call(client, _body(file_task, sample_competitor))
    assert (again.status_code, again.headers["Idempotent-Replayed"]) == (200, "true")
    assert Submission.query.count() == 1


def test_a_platform_failure_frees_the_run_for_a_new_try(
    client, file_task, workspace, enqueued, secret_file, sample_competitor, db_session
):
    _call(client, _body(file_task, sample_competitor))
    failed = Submission.query.one()
    failed.status, failed.detailed_status = "failed", INFRA_FAILURE
    db_session.commit()
    retry = _call(client, _body(file_task, sample_competitor))
    assert retry.status_code == 202, retry.get_json()
    assert "Idempotent-Replayed" not in retry.headers
    # The failed row keeps its record; the unique index skips platform failures
    assert db_session.get(Submission, failed.id).workspace_run_id == RUN_ID
    assert Submission.query.filter_by(workspace_run_id=RUN_ID).count() == 2


@pytest.mark.parametrize("problem", ["wrong-secret", "stale", "changed-body", "unsigned"])
def test_an_unsigned_or_stale_call_is_refused(
    client, file_task, workspace, enqueued, secret_file, sample_competitor, problem
):
    body = _body(file_task, sample_competitor)
    if problem == "wrong-secret":
        response = _call(client, body, secret="whsec_" + "QUJDREVGR0hJSktMTU5PUFFSU1RVVldY")
    elif problem == "stale":
        response = _call(client, body, age=301)
    elif problem == "changed-body":
        other = json.dumps({**body, "folder": "other-task"}).encode()
        response = _call(client, body, sent=other)
    else:
        response = client.post(HOOK_URL, json=body)
    assert (response.status_code, response.get_json()["code"]) == (
        401,
        "ERR_NANOCOLAB_SIGNATURE_INVALID",
    )
    assert Submission.query.count() == 0


def test_the_second_secret_of_a_rotation_is_accepted(
    client, file_task, workspace, enqueued, secret_file, sample_competitor
):
    secret_file.write_text(f"whsec_QUJDREVGR0hJSktMTU5PUFFSU1RVVldY\n{WEBHOOK_SECRET}\n")
    assert _call(client, _body(file_task, sample_competitor)).status_code == 202


@pytest.mark.parametrize("setting", ["unset", "missing", "no-secret"])
def test_an_unconfigured_receiver_asks_to_retry(
    client, file_task, workspace, monkeypatch, tmp_path, sample_competitor, setting
):
    # A 503, not a 4xx, so JupyterLab sends the student to LavBench's button
    path = tmp_path / "webhook_secret"
    if setting == "no-secret":
        path.write_text("not-a-secret\n")
    monkeypatch.setattr(
        Config, "NANOCOLAB_WEBHOOK_SECRET_FILE", "" if setting == "unset" else str(path)
    )
    response = _call(client, _body(file_task, sample_competitor))
    assert (response.status_code, response.get_json()["code"]) == (503, "ERR_NANOCOLAB_UNAVAILABLE")
    assert int(response.headers["Retry-After"]) > 0


def test_a_large_body_is_refused_before_it_is_read(
    client, file_task, workspace, enqueued, secret_file, sample_competitor
):
    body = _body(file_task, sample_competitor, padding="x" * 5000)
    response = _call(client, body)
    assert (response.status_code, response.get_json()["code"]) == (413, "ERR_PAYLOAD_TOO_LARGE")
    assert Submission.query.count() == 0


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"folder": "another-task"}, (404, "ERR_WORKSPACE_TASK_UNKNOWN")),
        ({"event_external_id": f"challenge-{uuid.uuid4()}"}, (404, "ERR_WORKSPACE_TASK_UNKNOWN")),
        ({"event_external_id": "event-1"}, (404, "ERR_WORKSPACE_TASK_UNKNOWN")),
        ({"external_user_id": str(uuid.uuid4())}, (404, "ERR_WORKSPACE_TASK_UNKNOWN")),
        ({"workspace_id": "ws-someone-else"}, (404, "ERR_WORKSPACE_TASK_UNKNOWN")),
    ],
    ids=["folder", "event", "event-format", "student", "workspace"],
)
def test_the_student_and_task_come_from_lavbench_records(
    client, file_task, workspace, enqueued, secret_file, sample_competitor, change, expected
):
    response = _call(client, _body(file_task, sample_competitor, **change))
    assert (response.status_code, response.get_json()["code"]) == expected
    assert Submission.query.count() == 0


def test_staff_cannot_submit_from_jupyterlab(
    client, file_task, workspace, enqueued, secret_file, sample_admin
):
    response = _call(client, _body(file_task, sample_admin))
    assert (response.status_code, response.get_json()["code"]) == (403, "ERR_ACCESS_DENIED")


def test_a_newer_staged_run_is_not_submitted_for_an_older_one(
    client, file_task, workspace, fake, enqueued, secret_file, sample_competitor
):
    response = _call(client, _body(file_task, sample_competitor))
    # Run and submit staged a newer run after JupyterLab sent the older one
    newer = parquet(pd.DataFrame({"id": IDS, "prediction": [1, 1, 1, 1]}))
    _put_prepared(fake, workspace, newer, run_id="f" * 32)
    row = _fetched(response.get_json()["submission_id"])
    assert (row.status, row.workspace_run_id) == ("queued", RUN_ID)
    with open(row.artifact_path, "rb") as handle:
        assert handle.read() == GOOD
    assert all(body.get("run_id") == RUN_ID for _ws, body in fake.export_requests)


def test_a_refusal_carries_lavbench_code_and_message(
    client, file_task, workspace, enqueued, secret_file, sample_competitor, db_session
):
    file_task.challenge.is_frozen = True
    db_session.commit()
    response = _call(client, _body(file_task, sample_competitor))
    body = response.get_json()
    assert body["code"] == "ERR_COMPETITION_FROZEN" and body["error"]
    assert Submission.query.count() == 0


def test_the_prepared_notebook_of_another_run_is_not_paired(
    client, file_task, workspace, fake, enqueued, secret_file, sample_competitor
):
    notebook = json.dumps(prepared(GOOD, run_id="e" * 32)).encode()
    _put_prepared(fake, workspace, GOOD, notebook=notebook)
    body = {**_body(file_task, sample_competitor), **commitment(GOOD, notebook)}
    row = _scored(_call(client, body))
    _assert_refused(row, "not_prepared")


# ── The fetch queue ──

RAW_EXPORT = "/v1/workspaces/{workspace_id}/export/raw"


@pytest.fixture
def fetch_worker(monkeypatch, app):
    import tasks

    monkeypatch.setattr(tasks, "app", app)
    monkeypatch.setattr(tasks, "RUNS_FETCH", True)
    return tasks


def _received(client, tokens, csrf_headers, task):
    response = _submit(client, _student(tokens, csrf_headers), task)
    assert response.status_code == 202, response.get_json()
    return db.session.get(Submission, response.get_json()["submission_id"])


def _reloaded(row):
    db.session.expire_all()
    return db.session.get(Submission, row.id)


@pytest.mark.parametrize(("asked", "waited"), [(30, 30), (3600, 300)])
def test_the_fetch_waits_at_least_the_retry_after_nanocolab_asks(
    client,
    tokens,
    csrf_headers,
    file_task,
    workspace,
    fake,
    enqueued,
    fetch_worker,
    mocker,
    asked,
    waited,
):
    row = _received(client, tokens, csrf_headers, file_task)
    fake.fail("POST", RAW_EXPORT, "ARCHIVE_STORAGE_UNAVAILABLE", retry_after_seconds=asked)
    retry = mocker.spy(fetch_worker.fetch_submission, "retry")
    fetch_worker.fetch_submission.apply(args=[str(row.id)], task_id=row.celery_task_id)
    countdowns = [call.kwargs["countdown"] for call in retry.call_args_list]
    # The last call only finds the retries used up
    assert len(countdowns) == fetch_worker.FETCH_MAX_RETRIES + 1
    # Up to five minutes, so a waiting retry never looks dead to the watchdog
    assert waited <= min(countdowns) <= max(countdowns) <= 300
    # Out of retries the row waits, received, for the watchdog: never failed for the platform
    assert _reloaded(row).status == "received"


def test_a_stopped_workspace_is_fetched_once_its_archive_is_ready(
    client,
    tokens,
    csrf_headers,
    file_task,
    workspace,
    fake,
    enqueued,
    fetch_worker,
    monkeypatch,
):
    # nanoColab answers ARCHIVE_NOT_READY with Retry-After 30 until a stopped workspace is archived
    row = _received(client, tokens, csrf_headers, file_task)
    fake.fail("POST", RAW_EXPORT, "ARCHIVE_NOT_READY", retry_after_seconds=30)
    task = fetch_worker.fetch_submission
    retry = task.retry
    countdowns = []

    def archived_meanwhile(*args, **kwargs):
        countdowns.append(kwargs["countdown"])
        fake.failures.clear()
        return retry(*args, **kwargs)

    monkeypatch.setattr(task, "retry", archived_meanwhile)
    task.apply(args=[str(row.id)], task_id=row.celery_task_id)
    assert len(countdowns) == 1
    assert 30 <= countdowns[0] <= 300
    fetched = _reloaded(row)
    assert (fetched.status, fetched.failure_code) == ("queued", None)
    assert enqueued.call_count == 1


def test_a_fetch_only_an_operator_can_fix_flags_the_system_status(
    client, tokens, csrf_headers, file_task, workspace, fake, enqueued, fetch_worker, mocker
):
    from utils.cache_utils import FETCH_PLATFORM_ERROR_KEY, get_coordination_client

    row = _received(client, tokens, csrf_headers, file_task)
    fake.fail("POST", RAW_EXPORT, "WORKSPACE_PURGED")
    retry = mocker.spy(fetch_worker.fetch_submission, "retry")
    fetch_worker.fetch_submission.apply(args=[str(row.id)], task_id=row.celery_task_id)
    retry.assert_not_called()
    flagged = json.loads(get_coordination_client().get(FETCH_PLATFORM_ERROR_KEY))
    assert "WORKSPACE_PURGED" in flagged["reason"]
    assert _reloaded(row).status == "received"


def test_a_second_delivery_of_a_fetched_row_changes_nothing(
    client, tokens, csrf_headers, file_task, workspace, fake, enqueued
):
    row = _received(client, tokens, csrf_headers, file_task)
    attempt = row.celery_task_id
    assert submission_fetch.run_fetch_step(str(row.id), attempt) == "queued"
    assert submission_fetch.run_fetch_step(str(row.id), attempt) == "stale"
    assert enqueued.call_count == 1


def test_files_of_a_row_ended_during_its_fetch_are_removed(
    client, tokens, csrf_headers, file_task, workspace, fake, enqueued, monkeypatch
):
    row = _received(client, tokens, csrf_headers, file_task)
    audit = environment_service.audit_exports

    def ended_meanwhile(source, files):
        # Staff end the row while its files are being collected
        transition(row.id, "failed", from_statuses=("received",), detailed_status=INFRA_FAILURE)
        db.session.commit()
        audit(source, files)

    monkeypatch.setattr(environment_service, "audit_exports", ended_meanwhile)
    assert submission_fetch.run_fetch_step(str(row.id), row.celery_task_id) == "stale"
    assert not os.path.exists(submission_files_dir(row.id))
    assert enqueued.call_count == 0


def test_a_fetched_row_waits_in_the_queue_from_its_files_arrival(
    client, tokens, csrf_headers, file_task, workspace, fake, enqueued, db_session
):
    from services.status_service import _submission_counts

    row = _received(client, tokens, csrf_headers, file_task)
    row.created_at = utcnow() - timedelta(minutes=20)
    db_session.commit()
    assert _fetched(row.id).status == "queued"
    # The collection time is the oldest-received alert's, not the scoring queue's
    counts = _submission_counts(utcnow(), 1)
    assert counts["oldest_queued_seconds"] < 60


def test_a_folder_without_latest_json_is_not_prepared(
    client, tokens, csrf_headers, file_task, workspace, fake, enqueued
):
    del fake.files[(workspace, f"{SUBMITTED}/latest.json")]
    row = _fetched(_received(client, tokens, csrf_headers, file_task).id)
    _assert_refused(row, "not_prepared")
    assert "Run and submit" in row.logs


def test_an_invalid_latest_json_is_not_prepared(
    client, tokens, csrf_headers, file_task, workspace, fake, enqueued
):
    fake.put_file(workspace, f"{SUBMITTED}/latest.json", json.dumps({"run_id": RUN_ID}).encode())
    row = _fetched(_received(client, tokens, csrf_headers, file_task).id)
    _assert_refused(row, "not_prepared")


FETCH_WORKER = "fetch@host"
CONNECTION = "connection-now"


def _sent_ago(row, minutes):
    """Give the row's fetch an attempt id sent *minutes* ago and return it."""
    sent = int((utcnow() - timedelta(minutes=minutes)).timestamp() * 1000)
    row.celery_task_id = f"fetch_{sent:016d}_{row.id}"
    db.session.commit()
    return row.celery_task_id


def _heartbeat(r, age_seconds=5, connection=CONNECTION):
    from utils.cache_utils import redis_time, worker_spec_key

    spec = {
        "name": FETCH_WORKER,
        "last_seen": redis_time(r) - age_seconds,
        "connection_id": connection,
    }
    r.set(worker_spec_key(FETCH_WORKER), json.dumps(spec))


def _taken(r, attempt, connection=CONNECTION, minutes_ago=0):
    """The worker took the attempt's message on *connection* and holds it unacknowledged."""
    from utils.cache_utils import fetch_holder_key, record_fetch_holder, redis_time

    record_fetch_holder(attempt, FETCH_WORKER, connection)
    r.hset(fetch_holder_key(attempt), "at", redis_time(r) - minutes_ago * 60)
    _unacked(r, attempt)


def _unacked(r, attempt):
    r.hset("unacked", "tag", json.dumps([{"headers": {"id": attempt}}, "", "fetch"]))


@pytest.fixture
def broker(fetch_worker):
    from utils.cache_utils import FETCH_QUEUE, get_coordination_client

    r = get_coordination_client()
    _heartbeat(r)
    yield r
    r.delete("unacked", FETCH_QUEUE)


@pytest.mark.parametrize(
    ("case", "resent"),
    [
        # Docker restarted the worker, or its consumer reconnected: the old connection's
        # messages stay unacknowledged for the visibility timeout
        ("taken_on_a_connection_that_ended", True),
        ("worker_heartbeat_stale", True),
        # Kombu put the old connection's message back on the queue
        ("put_back_on_the_queue", False),
        ("waiting_in_the_queue", False),
        ("running_on_a_live_worker", False),
        # Its live worker ended it without moving the row (out of retries): ten minutes apart
        ("ended_on_a_live_worker", False),
        # Lost before any worker took it: found by the ten-minute rule
        ("never_taken", False),
    ],
)
def test_the_fetch_watchdog_sends_a_fetch_whose_connection_ended_again_within_minutes(
    client,
    tokens,
    csrf_headers,
    file_task,
    workspace,
    fake,
    enqueued,
    fetch_jobs,
    fetch_worker,
    broker,
    case,
    resent,
):
    from utils.cache_utils import FETCH_QUEUE

    row = _received(client, tokens, csrf_headers, file_task)
    # Three minutes after the send, well within the ten-minute rule
    old_attempt = _sent_ago(row, 3)
    if case == "worker_heartbeat_stale":
        _heartbeat(broker, age_seconds=120)
    if case in ("waiting_in_the_queue", "put_back_on_the_queue"):
        broker.lpush(FETCH_QUEUE, json.dumps({"headers": {"id": old_attempt}}))
    if case in ("running_on_a_live_worker", "worker_heartbeat_stale"):
        _taken(broker, old_attempt)
    if case in ("taken_on_a_connection_that_ended", "put_back_on_the_queue"):
        _taken(broker, old_attempt, connection="connection-before")
    if case == "ended_on_a_live_worker":
        _taken(broker, old_attempt, minutes_ago=2)
        broker.delete("unacked")
    fetch_jobs.reset_mock()
    result = fetch_worker.watchdog_stalled_fetches()
    if not resent:
        assert result["refetched"] == 0
        fetch_jobs.assert_not_called()
        assert _reloaded(row).celery_task_id == old_attempt
        return
    assert result["refetched"] == 1
    again = _reloaded(row)
    assert again.status == "received"
    assert fetch_jobs.call_args.kwargs["task_id"] == again.celery_task_id != old_attempt


@pytest.mark.parametrize(
    "taken",
    [
        "never",
        # Taken, but the broker went away before its holder was written and the worker died
        "without_a_holder_record",
        # Its live worker ended it without moving the row (out of retries, or an operator)
        "by_a_live_worker_that_ended_it",
    ],
)
def test_a_fetch_nothing_happened_to_for_ten_minutes_is_sent_again(
    client,
    tokens,
    csrf_headers,
    file_task,
    workspace,
    fake,
    enqueued,
    fetch_jobs,
    fetch_worker,
    broker,
    taken,
):
    row = _received(client, tokens, csrf_headers, file_task)
    old_attempt = _sent_ago(row, 20)
    if taken == "without_a_holder_record":
        _unacked(broker, old_attempt)
    if taken == "by_a_live_worker_that_ended_it":
        _taken(broker, old_attempt, minutes_ago=11)
        broker.delete("unacked")
    fetch_jobs.reset_mock()
    assert fetch_worker.watchdog_stalled_fetches()["refetched"] == 1
    assert _reloaded(row).celery_task_id != old_attempt


def test_a_delivery_that_starts_long_after_it_was_taken_is_not_sent_again(
    client,
    tokens,
    csrf_headers,
    file_task,
    workspace,
    fake,
    enqueued,
    fetch_jobs,
    fetch_worker,
    broker,
):
    row = _received(client, tokens, csrf_headers, file_task)
    attempt = _sent_ago(row, 20)
    # Taken 15 minutes ago, it waited for a free slot and starts now
    _taken(broker, attempt, minutes_ago=15)
    fake.fail("POST", RAW_EXPORT, "WORKSPACE_PURGED")
    fetch_worker.fetch_submission.apply(args=[str(row.id)], task_id=attempt)
    _unacked(broker, attempt)
    fetch_jobs.reset_mock()
    assert fetch_worker.watchdog_stalled_fetches()["refetched"] == 0
    fetch_jobs.assert_not_called()


def test_a_fetch_taken_between_the_two_looks_is_not_sent_again(
    client,
    tokens,
    csrf_headers,
    file_task,
    workspace,
    fake,
    enqueued,
    fetch_jobs,
    fetch_worker,
    broker,
    monkeypatch,
):
    from utils import cache_utils

    row = _received(client, tokens, csrf_headers, file_task)
    attempt = _sent_ago(row, 20)
    reads = []

    def taken_meanwhile(queue_names):
        # The worker popped the message before this read and records its holder after it
        reads.append(queue_names)
        if len(reads) == 1:
            _taken(broker, attempt)
        return set()

    monkeypatch.setattr(cache_utils, "broker_waiting_ids", taken_meanwhile)
    fetch_jobs.reset_mock()
    assert fetch_worker.watchdog_stalled_fetches()["refetched"] == 0
    assert len(reads) == 1


def test_the_fetch_watchdog_reads_no_queue_while_live_workers_hold_every_fetch(
    client,
    tokens,
    csrf_headers,
    file_task,
    workspace,
    fake,
    enqueued,
    fetch_jobs,
    fetch_worker,
    broker,
    monkeypatch,
):
    from utils import cache_utils

    row = _received(client, tokens, csrf_headers, file_task)
    _taken(broker, _sent_ago(row, 20), minutes_ago=1)
    queue_reads = MagicMock(return_value=set())
    monkeypatch.setattr(cache_utils, "broker_waiting_ids", queue_reads)
    assert fetch_worker.watchdog_stalled_fetches()["refetched"] == 0
    queue_reads.assert_not_called()


def test_a_fetch_worker_records_which_connection_took_a_fetch(fetch_worker, monkeypatch):
    from celery.signals import task_received

    from tasks.task_modules import submission_runner
    from utils.cache_utils import fetch_holder_key, get_coordination_client

    monkeypatch.setattr(submission_runner, "_connection_id", CONNECTION)
    r = get_coordination_client()
    for name in ("tasks.fetch_submission", "tasks.score_submission"):
        request = SimpleNamespace(name=name, id=f"attempt-{name}", hostname=FETCH_WORKER)
        task_received.send(sender=None, request=request)
    holder = r.hgetall(fetch_holder_key("attempt-tasks.fetch_submission"))
    assert (holder[b"worker"], holder[b"connection"]) == (
        FETCH_WORKER.encode(),
        CONNECTION.encode(),
    )
    assert not r.exists(fetch_holder_key("attempt-tasks.score_submission"))


def test_every_broker_connection_gets_a_new_id_before_any_message_and_in_the_heartbeat(
    fetch_worker, monkeypatch
):
    from celery.worker.consumer import Consumer

    from tasks.task_modules import submission_runner
    from utils.cache_utils import get_coordination_client, worker_spec_key

    monkeypatch.setattr(submission_runner, "_cached_worker_name", FETCH_WORKER)
    monkeypatch.setattr(submission_runner, "_cached_worker_spec", {"name": FETCH_WORKER})
    step = submission_runner.BrokerConnectionId(None)
    ids = []
    for _connect in range(2):
        step.start(None)
        spec = json.loads(get_coordination_client().get(worker_spec_key(FETCH_WORKER)))
        assert spec["connection_id"] == submission_runner.connection_id()
        ids.append(spec["connection_id"])
    assert ids[0] != ids[1]
    # The consumer runs it on every (re)connect, before its event loop takes any message
    blueprint = Consumer.Blueprint(steps=fetch_worker.celery.steps["consumer"])
    # As Blueprint.apply orders them, which puts the event loop last
    blueprint.steps = blueprint.claim_steps()
    order = [step.name for step in blueprint._finalize_steps(blueprint.steps)]
    assert order.index(submission_runner.BrokerConnectionId.name) < order.index(
        "celery.worker.consumer.consumer.Evloop"
    )


def test_the_fetch_watchdog_runs_every_minute(fetch_worker):
    entry = fetch_worker.celery.conf.beat_schedule["fetch-watchdog-every-1m"]
    assert entry["task"] == "tasks.watchdog_stalled_fetches"
    assert (entry["schedule"], entry["options"]["queue"]) == (60.0, "internal")


def test_a_fetch_sent_again_mid_transfer_is_stored_and_scored_once(
    client, tokens, csrf_headers, file_task, workspace, fake, enqueued, monkeypatch
):
    row = _received(client, tokens, csrf_headers, file_task)
    old_attempt = row.celery_task_id
    audit = environment_service.audit_exports

    def sent_again_meanwhile(source, files):
        # The watchdog took the running fetch for a lost one
        monkeypatch.setattr(environment_service, "audit_exports", audit)
        assert submission_fetch.resend_fetch(row.id, old_attempt)
        audit(source, files)

    monkeypatch.setattr(environment_service, "audit_exports", sent_again_meanwhile)
    with patch("tasks.fetch_submission.apply_async"):
        assert submission_fetch.run_fetch_step(str(row.id), old_attempt) == "stale"
    new_attempt = _reloaded(row).celery_task_id
    assert submission_fetch.run_fetch_step(str(row.id), new_attempt) == "queued"
    # The first message, redelivered once kombu restores it, ends before calling nanoColab
    fake.calls.clear()
    assert submission_fetch.run_fetch_step(str(row.id), old_attempt) == "stale"
    assert fake.calls == []
    fetched = _reloaded(row)
    assert (fetched.status, enqueued.call_count) == ("queued", 1)
    assert os.path.exists(fetched.artifact_path)
    assert Submission.query.filter_by(user_id=row.user_id, task_id=row.task_id).count() == 1


def test_the_watchdog_looks_at_a_bounded_number_of_received_rows_oldest_first(
    client,
    tokens,
    csrf_headers,
    file_task,
    workspace,
    fake,
    enqueued,
    fetch_jobs,
    fetch_worker,
    db_session,
    monkeypatch,
):
    monkeypatch.setattr(fetch_worker, "STALLED_FETCH_SCAN_LIMIT", 1)
    rows = [_received(client, tokens, csrf_headers, file_task) for _ in range(2)]
    for minutes, row in zip((20, 30), rows, strict=True):
        sent = utcnow() - timedelta(minutes=minutes)
        row.created_at = sent
        row.celery_task_id = f"fetch_{int(sent.timestamp() * 1000):016d}_{row.id}"
    db_session.commit()
    fetch_jobs.reset_mock()
    assert fetch_worker.watchdog_stalled_fetches()["refetched"] == 1
    # The one waiting longest goes first
    assert _reloaded(rows[1]).celery_task_id == fetch_jobs.call_args.kwargs["task_id"]
