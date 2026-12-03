"""Tests for the streamed task data routes."""

import hashlib
import io
import json
import os
from datetime import timedelta
from unittest.mock import patch

import pandas as pd
import pytest

from config import Config
from models import Environment, Task, WorkspaceSetting
from utils.auth_utils import generate_token
from utils.dates import utcnow


@pytest.fixture(autouse=True)
def _isolated(redis_flush, app, tmp_path, monkeypatch):
    monkeypatch.setitem(app.config, "UPLOAD_FOLDER", str(tmp_path))
    monkeypatch.setattr(Config, "UPLOAD_FOLDER", str(tmp_path))
    with patch("routes.task_data.schedule_baseline") as requeued:
        yield requeued


@pytest.fixture
def admin(tokens, csrf_headers):
    return csrf_headers(tokens.admin)


def _raw(headers, content_type="application/octet-stream"):
    return {**headers, "Content-Type": content_type}


def _task(db_session, challenge, title="BERT", folder="bert", mode="notebook", stage=None):
    task = Task(
        challenge_id=challenge.id,
        title=title,
        folder_name=folder,
        evaluation_mode=mode,
        stage_id=stage.id if stage else None,
    )
    db_session.add(task)
    db_session.commit()
    return task


def _environments_on(db_session, challenge):
    db_session.add(WorkspaceSetting(challenge_id=challenge.id, enabled=True, image_id="py"))
    db_session.commit()


def _publish(db_session, challenge):
    env = Environment(
        challenge_id=challenge.id,
        enabled=True,
        image_id="py",
        event_id="e1",
        published_at=utcnow() - timedelta(minutes=1),
    )
    db_session.add(env)
    db_session.commit()


# ── Task data files ──


def _put_file(client, headers, task, name, data, visibility="public", reason=None):
    query = {"visibility": visibility, **({"reason": reason} if reason else {})}
    return client.put(
        f"/api/tasks/{task.id}/files/{name}",
        data=data,
        query_string=query,
        headers=_raw(headers),
    )


CSV = b"id\n1\n"


def test_the_body_must_be_raw_with_a_length(client, admin, db_session, sample_challenge):
    task = _task(db_session, sample_challenge)
    url = f"/api/tasks/{task.id}/files/train.csv?visibility=public"
    multipart = client.put(
        url,
        data={"file": (io.BytesIO(CSV), "train.csv")},
        headers=admin,
        content_type="multipart/form-data",
    )
    assert multipart.status_code == 415
    assert multipart.get_json()["code"] == "ERR_UPLOAD_CONTENT_TYPE"
    empty = client.put(
        url, data=b"", headers=_raw(admin), environ_overrides={"CONTENT_LENGTH": "0"}
    )
    assert empty.get_json()["code"] == "ERR_NO_DATA_PROVIDED"
    chunked = client.put(
        url,
        input_stream=io.BytesIO(CSV),
        headers={**_raw(admin), "Transfer-Encoding": "chunked"},
    )
    assert chunked.status_code == 411
    assert chunked.get_json()["code"] == "ERR_UPLOAD_LENGTH_REQUIRED"


def test_admin_and_jury_upload_but_competitors_do_not(
    client, tokens, csrf_headers, db_session, sample_challenge, create_user
):
    task = _task(db_session, sample_challenge)
    student = _put_file(client, csrf_headers(tokens.competitor), task, "train.csv", CSV)
    assert student.status_code == 403
    jury = create_user(username="jury_files", role="jury", jury_challenges=[sample_challenge])
    db_session.commit()
    jury_headers = csrf_headers(generate_token(jury.id, "jury"))
    allowed = _put_file(client, jury_headers, task, "train.csv", CSV)
    assert allowed.status_code == 200, allowed.get_json()


def test_the_projected_package_must_fit_the_caps(
    client, admin, db_session, sample_challenge, monkeypatch
):
    _environments_on(db_session, sample_challenge)
    task = _task(db_session, sample_challenge)
    monkeypatch.setattr(Config, "NANOCOLAB_PACKAGE_MAX_BYTES", 100)
    response = _put_file(client, admin, task, "big.csv", b"id\n" + b"1\n" * 250)
    assert response.status_code == 413
    body = response.get_json()
    assert body["code"] == "ERR_ENVIRONMENT_PACKAGE_TOO_LARGE"
    assert "larger than" in body["error"]
    assert body["limit"]


def test_without_environments_the_package_caps_do_not_apply(
    client, admin, db_session, sample_challenge, monkeypatch
):
    task = _task(db_session, sample_challenge)
    monkeypatch.setattr(Config, "NANOCOLAB_PACKAGE_MAX_BYTES", 1)
    assert _put_file(client, admin, task, "train.csv", CSV).status_code == 200


def test_a_streamed_file_is_stored_hashed_and_replaced_only_when_checked(
    client, admin, db_session, sample_challenge
):
    task = _task(db_session, sample_challenge)
    first = _put_file(client, admin, task, "train.csv", b"id\n1\n")
    assert first.status_code == 200, first.get_json()
    entry = first.get_json()["files"][0]
    assert entry["sha256"] == hashlib.sha256(b"id\n1\n").hexdigest()
    assert entry["size_bytes"] == 5
    folder = os.path.join(Config.UPLOAD_FOLDER, f"task_{task.id}")
    assert os.listdir(folder) == [entry["saved_name"]]
    second = _put_file(client, admin, task, "train.csv", b"id\n2\n")
    saved = second.get_json()["files"][0]["saved_name"]
    assert saved != entry["saved_name"]
    assert os.listdir(folder) == [saved]


def test_a_refused_labels_file_keeps_the_old_one(client, admin, db_session, sample_challenge):
    task = _task(db_session, sample_challenge)
    good = io.BytesIO()
    pd.DataFrame({"id": [1, 2], "label": [0, 1]}).to_parquet(good, index=False)
    stored = _put_file(client, admin, task, "labels.parquet", good.getvalue(), "hidden")
    assert stored.status_code == 200, stored.get_json()
    before = stored.get_json()["files"]
    bad = io.BytesIO()
    pd.DataFrame({"row": [1]}).to_parquet(bad, index=False)
    refused = _put_file(client, admin, task, "labels.parquet", bad.getvalue(), "hidden")
    assert refused.get_json()["code"] == "ERR_INVALID_LABELS_SCHEMA"
    db_session.expire_all()
    assert json.loads(db_session.get(Task, task.id).files) == before
    folder = os.path.join(Config.UPLOAD_FOLDER, f"task_{task.id}")
    assert os.listdir(folder) == [before[0]["saved_name"]]


def test_file_limits_names_and_count(client, admin, db_session, sample_challenge, monkeypatch):
    task = _task(db_session, sample_challenge)
    monkeypatch.setattr(Config, "TASK_FILE_MAX_BYTES", 3)
    too_big = _put_file(client, admin, task, "a.csv", b"1234")
    assert (too_big.status_code, too_big.get_json()["code"]) == (413, "ERR_FILE_TOO_LARGE")
    assert too_big.get_json()["limit"]
    monkeypatch.setattr(Config, "TASK_FILE_MAX_BYTES", 100)
    assert _put_file(client, admin, task, "run.exe", b"x").get_json()["code"] == (
        "ERR_INVALID_FILE_TYPE"
    )
    assert _put_file(client, admin, task, "con.txt", b"x").get_json()["code"] == (
        "ERR_INVALID_FILENAME"
    )
    # Hidden files never ship, so only the basic name rules apply
    assert _put_file(client, admin, task, "con.txt", b"x", "hidden").status_code == 200
    for index in range(4):
        assert _put_file(client, admin, task, f"f{index}.csv", b"x").status_code == 200
    sixth = _put_file(client, admin, task, "f9.csv", b"x")
    assert sixth.get_json()["code"] == "ERR_TOO_MANY_FILES"
    assert _put_file(client, admin, task, "f0.csv", b"y").status_code == 200


def test_public_files_count_in_the_projected_package(
    client, admin, db_session, sample_challenge, monkeypatch
):
    _environments_on(db_session, sample_challenge)
    task = _task(db_session, sample_challenge)
    monkeypatch.setattr(Config, "NANOCOLAB_PACKAGE_MAX_BYTES", 10)
    public = _put_file(client, admin, task, "big.csv", b"x" * 20)
    assert public.get_json()["code"] == "ERR_ENVIRONMENT_PACKAGE_TOO_LARGE"
    assert _put_file(client, admin, task, "big.csv", b"x" * 20, "hidden").status_code == 200


def test_a_file_is_removed_with_its_own_route(client, admin, db_session, sample_challenge):
    task = _task(db_session, sample_challenge)
    stored = _put_file(client, admin, task, "train.csv", b"id\n1\n").get_json()["files"][0]
    missing = client.delete(f"/api/tasks/{task.id}/files/other.csv", headers=admin)
    assert missing.status_code == 404
    removed = client.delete(f"/api/tasks/{task.id}/files/train.csv", headers=admin)
    assert removed.status_code == 200
    assert removed.get_json()["files"] == []
    folder = os.path.join(Config.UPLOAD_FOLDER, f"task_{task.id}")
    assert stored["saved_name"] not in os.listdir(folder)


def test_the_form_refuses_large_notebooks(client, admin, sample_challenge, monkeypatch):
    monkeypatch.setattr(Config, "MAX_NOTEBOOK_BYTES", 10)
    response = client.post(
        f"/api/challenges/{sample_challenge.id}/tasks",
        data={"title": "T", "baseline_notebook": (io.BytesIO(b"x" * 11), "b.ipynb")},
        headers=admin,
        content_type="multipart/form-data",
    )
    assert (response.status_code, response.get_json()["code"]) == (413, "ERR_FILE_TOO_LARGE")
    assert response.get_json()["field"] == "baseline_notebook"
