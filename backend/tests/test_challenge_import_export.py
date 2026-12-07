"""Tests for challenge import/export routes.

Covers:
  - GET  /api/challenges/<id>/export          JSON export (admin/jury)
  - POST /api/challenges/import               JSON import (admin only)
  - POST /api/admin/import-competitors-csv     CSV competitor import
"""

import io
import json
import os
import zipfile
from datetime import timedelta

import pytest

from models import Challenge, Stage, Task, User
from utils.dates import utcnow

# ── Fixtures ──

# An export's environment that takes nanoColab's defaults
NO_CHOICE = {"python_version": "", "requirements": "", "profile_id": "", "gpu_type": None}


@pytest.fixture
def challenge_with_stages_and_tasks(db_session, sample_challenge):
    ch = sample_challenge
    stage1 = Stage(
        challenge_id=ch.id,
        stage_number=1,
        title="Stage 1",
        start_time=utcnow() - timedelta(days=1),
        end_time=utcnow() + timedelta(days=1),
    )
    stage2 = Stage(
        challenge_id=ch.id,
        stage_number=2,
        title="Stage 2",
        start_time=utcnow() + timedelta(days=2),
        end_time=utcnow() + timedelta(days=5),
    )
    db_session.add_all([stage1, stage2])
    db_session.flush()

    task1 = Task(
        challenge_id=ch.id,
        stage_id=stage1.id,
        title="Task A",
        time_limit_sec=300,
    )
    task2 = Task(
        challenge_id=ch.id,
        title="Task B (no stage)",
        time_limit_sec=600,
    )
    db_session.add_all([task1, task2])
    db_session.flush()
    return ch


# ── Export challenge (GET /api/challenges/<id>/export) ──


class TestExportChallenge:
    """GET /api/challenges/<id>/export"""

    def test_export_challenge_as_admin(
        self, client, auth_headers, tokens, challenge_with_stages_and_tasks
    ):
        import io
        import zipfile

        ch = challenge_with_stages_and_tasks
        res = client.get(
            f"/api/challenges/{ch.id}/export",
            headers=auth_headers(tokens.admin),
        )
        assert res.status_code == 200
        assert res.headers["Content-Type"] == "application/zip"

        zip_buf = io.BytesIO(res.data)
        with zipfile.ZipFile(zip_buf, "r") as zf:
            assert "challenge.json" in zf.namelist()
            challenge_json = zf.read("challenge.json").decode("utf-8")
            data = json.loads(challenge_json)

            assert data["title"] == ch.title
            assert data["description"] == ch.description
            assert "tasks" in data
            assert "stages" in data
            assert len(data["tasks"]) == 2
            assert len(data["stages"]) == 2

    def test_export_challenge_as_jury(
        self,
        client,
        db_session,
        auth_headers,
        challenge_with_stages_and_tasks,
        create_user,
    ):
        import io
        import zipfile

        ch = challenge_with_stages_and_tasks
        jury = create_user(username="jury_export", role="jury", jury_challenges=[ch])
        from utils.auth_utils import generate_token

        jury_token = generate_token(jury.id, jury.role)
        res = client.get(
            f"/api/challenges/{ch.id}/export",
            headers=auth_headers(jury_token),
        )
        assert res.status_code == 200
        assert res.headers["Content-Type"] == "application/zip"

        zip_buf = io.BytesIO(res.data)
        with zipfile.ZipFile(zip_buf, "r") as zf:
            assert "challenge.json" in zf.namelist()
            challenge_json = zf.read("challenge.json").decode("utf-8")
            data = json.loads(challenge_json)
            assert data["title"] == ch.title

    def test_export_challenge_competitor_forbidden(
        self, client, auth_headers, tokens, sample_challenge
    ):
        res = client.get(
            f"/api/challenges/{sample_challenge.id}/export",
            headers=auth_headers(tokens.competitor),
        )
        assert res.status_code == 403
        assert "role" in res.get_json()["error"].lower()

    def test_export_challenge_not_found(self, client, auth_headers, tokens):
        res = client.get(
            "/api/challenges/99999/export",
            headers=auth_headers(tokens.admin),
        )
        assert res.status_code == 404

    def test_round_trip_preserves_same_named_notebooks(
        self, client, db_session, auth_headers, tokens, sample_challenge
    ):
        task = Task(challenge_id=sample_challenge.id, title="Notebook round trip")
        db_session.add(task)
        db_session.commit()
        task_dir = os.path.join(client.application.config["UPLOAD_FOLDER"], f"task_{task.id}")
        baseline_dir = os.path.join(task_dir, "baseline-" + "a" * 32)
        solution_dir = os.path.join(task_dir, "solution-" + "b" * 32)
        os.makedirs(baseline_dir)
        os.makedirs(solution_dir)
        task.baseline_notebook_path = os.path.join(baseline_dir, "answer.ipynb")
        task.solution_notebook_path = os.path.join(solution_dir, "answer.ipynb")
        with open(task.baseline_notebook_path, "wb") as baseline:
            baseline.write(b"public notebook")
        with open(task.solution_notebook_path, "wb") as solution:
            solution.write(b"private solution")
        db_session.commit()

        exported = client.get(
            f"/api/challenges/{sample_challenge.id}/export",
            headers=auth_headers(tokens.admin),
        )
        assert exported.status_code == 200
        with zipfile.ZipFile(io.BytesIO(exported.data)) as archive:
            names = archive.namelist()
            assert f"tasks/{task.id}/baseline-{'a' * 32}/answer.ipynb" in names
            assert f"tasks/{task.id}/solution-{'b' * 32}/answer.ipynb" in names

        imported = client.post(
            "/api/challenges/import",
            data={"file": (io.BytesIO(exported.data), "challenge.zip")},
            headers=auth_headers(tokens.admin),
        )
        assert imported.status_code == 201
        imported_challenge = db_session.get(Challenge, imported.get_json()["id"])
        assert imported_challenge is not None
        imported_task = imported_challenge.tasks[0]
        assert imported_task.baseline_notebook_path != imported_task.solution_notebook_path
        with open(imported_task.baseline_notebook_path, "rb") as baseline:
            assert baseline.read() == b"public notebook"
        with open(imported_task.solution_notebook_path, "rb") as solution:
            assert solution.read() == b"private solution"

    def test_round_trip_keeps_folder_names_and_numbers_clashes(
        self, client, db_session, auth_headers, tokens, sample_challenge
    ):
        stage = Stage(
            challenge_id=sample_challenge.id,
            stage_number=1,
            title="Round",
            start_time=sample_challenge.start_time,
            end_time=sample_challenge.end_time,
        )
        db_session.add(stage)
        db_session.flush()
        for folder_name, custom in (("my-folder", True), ("spam-filter", False)):
            db_session.add(
                Task(
                    challenge_id=sample_challenge.id,
                    stage_id=stage.id,
                    title="Spam Filter",
                    folder_name=folder_name,
                    folder_name_custom=custom,
                )
            )
        db_session.commit()
        headers = {"Authorization": f"Bearer {tokens.admin}"}
        exported = client.get(f"/api/challenges/{sample_challenge.id}/export", headers=headers)
        with zipfile.ZipFile(io.BytesIO(exported.data)) as archive:
            data = json.loads(archive.read("challenge.json"))
        folders = {(t["folder_name"], t["folder_name_custom"]) for t in data["tasks"]}
        assert folders == {("my-folder", True), ("spam-filter", False)}

        # A hand-set name that clashes is numbered
        data["tasks"].append(
            {
                "title": "Other",
                "stage_id": str(stage.id),
                "folder_name": "my-folder",
                "folder_name_custom": True,
            }
        )
        archive_bytes = io.BytesIO()
        with zipfile.ZipFile(archive_bytes, "w") as archive:
            archive.writestr("challenge.json", json.dumps(data))
        imported = client.post(
            "/api/challenges/import",
            data={"file": (io.BytesIO(archive_bytes.getvalue()), "challenge.zip")},
            headers=headers,
        )
        assert imported.status_code == 201, imported.get_json()
        copy = db_session.get(Challenge, imported.get_json()["id"])
        assert {(t.folder_name, t.folder_name_custom) for t in copy.tasks} == {
            ("my-folder", True),
            ("spam-filter", False),
            ("my-folder-2", True),
        }

        # Every export carries the folders, so a task without a valid one is refused
        for folder in (None, "Not Valid"):
            data["tasks"][-1]["folder_name"] = folder
            archive_bytes = io.BytesIO()
            with zipfile.ZipFile(archive_bytes, "w") as archive:
                archive.writestr("challenge.json", json.dumps(data))
            refused = client.post(
                "/api/challenges/import",
                data={"file": (io.BytesIO(archive_bytes.getvalue()), "challenge.zip")},
                headers=headers,
            )
            assert (refused.status_code, refused.get_json()["code"]) == (
                400,
                "ERR_INVALID_IMPORT_DATA",
            )


# ── Import challenge (POST /api/challenges/import) ──


class TestImportChallenge:
    """POST /api/challenges/import"""

    def test_import_rejects_unexpected_nested_file_area(self, client, tokens):
        task_id = "019efa69-ec26-718d-9fbc-d05408b246f3"
        payload = dict(self.EXPORT_PAYLOAD)
        payload["tasks"] = [{"id": task_id, "title": "Task", "folder_name": "task"}]
        archive_bytes = io.BytesIO()
        with zipfile.ZipFile(archive_bytes, "w") as archive:
            archive.writestr("challenge.json", json.dumps(payload))
            archive.writestr(f"tasks/{task_id}/other/answer.ipynb", b"data")
        archive_bytes.seek(0)
        response = client.post(
            "/api/challenges/import",
            data={"file": (archive_bytes, "challenge.zip")},
            headers={"Authorization": f"Bearer {tokens.admin}"},
        )
        assert response.status_code == 400
        assert response.get_json()["code"] == "ERR_INVALID_ARCHIVE"

    def test_import_cannot_use_solution_as_baseline(self, client, db_session, tokens):
        task_id = "019efa69-ec26-718d-9fbc-d05408b246f3"
        solution_path = f"/old/task_{task_id}/solution-{'b' * 32}/answer.ipynb"
        payload = dict(self.EXPORT_PAYLOAD)
        payload["tasks"] = [
            {
                "id": task_id,
                "stage_id": 100,
                "title": "Task",
                "folder_name": "task",
                "baseline_notebook_path": solution_path,
                "solution_notebook_path": solution_path,
            }
        ]
        archive_bytes = io.BytesIO()
        with zipfile.ZipFile(archive_bytes, "w") as archive:
            archive.writestr("challenge.json", json.dumps(payload))
            archive.writestr(f"tasks/{task_id}/solution-{'b' * 32}/answer.ipynb", b"private")
        archive_bytes.seek(0)
        response = client.post(
            "/api/challenges/import",
            data={"file": (archive_bytes, "challenge.zip")},
            headers={"Authorization": f"Bearer {tokens.admin}"},
        )
        assert response.status_code == 201
        imported = db_session.get(Challenge, response.get_json()["id"])
        assert imported is not None
        task = imported.tasks[0]
        assert task.baseline_notebook_path is None
        assert task.solution_notebook_path is not None
        with open(task.solution_notebook_path, "rb") as solution:
            assert solution.read() == b"private"

    EXPORT_PAYLOAD = {  # noqa: RUF012
        "title": "Imported Challenge",
        "description": "Created via import",
        "max_eval_requests": 20,
        "ram_limit_mb": 4096,
        "time_limit_sec": 300,
        "gpu_required": False,
        "double_blind": True,
        "timezone": "UTC",
        "start_time": (utcnow() + timedelta(hours=1)).isoformat(),
        "end_time": (utcnow() + timedelta(hours=24)).isoformat(),
        "workspace": NO_CHOICE,
        "stages": [
            {
                "id": 100,
                "stage_number": 1,
                "title": "Preliminary",
                "start_time": (utcnow() + timedelta(hours=1)).isoformat(),
                "end_time": (utcnow() + timedelta(hours=12)).isoformat(),
            }
        ],
        "tasks": [
            {
                "stage_id": 100,
                "title": "Task 1",
                "folder_name": "task-1",
                "description": "First task",
                "base_docker_image": "python:3.10-slim",
                "time_limit_sec": 300,
                "ram_limit_mb": 512,
                "max_submissions_per_period": 10,
                "submission_period_hours": 24,
            }
        ],
    }

    def _import_zip(self, client, headers, payload=None, filename="challenge.zip"):
        import io
        import zipfile

        if payload is None:
            payload = self.EXPORT_PAYLOAD

        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("challenge.json", json.dumps(payload))
        zip_buf.seek(0)

        return client.post(
            "/api/challenges/import",
            headers=headers,
            data={"file": (zip_buf, filename)},
        )

    def test_import_challenge_success_zip(self, client, tokens):
        headers = {
            "Authorization": f"Bearer {tokens.admin}",
            "X-CSRF-Token": "test-csrf-token",
            "Cookie": "csrf_token=test-csrf-token",
        }
        res = self._import_zip(client, headers)
        assert res.status_code == 201
        data = res.get_json()
        assert data["title"] == "Imported Challenge"
        assert data["description"] == "Created via import"
        assert data["max_eval_requests"] == 20
        # An older export's memory default is ignored: each stage's compute sets it now
        assert "ram_limit_mb" not in data

    def test_import_of_notebook_tasks_needs_notebook_mode(self, client, tokens, monkeypatch):
        monkeypatch.setattr("routes.challenges.notebook_mode_available", lambda: False)
        headers = {
            "Authorization": f"Bearer {tokens.admin}",
            "X-CSRF-Token": "test-csrf-token",
            "Cookie": "csrf_token=test-csrf-token",
        }
        # An export without a mode holds notebook tasks
        res = self._import_zip(client, headers)
        assert (res.status_code, res.get_json()["code"]) == (422, "ERR_NOTEBOOK_MODE_UNAVAILABLE")
        assert Challenge.query.filter_by(title="Imported Challenge").count() == 0
        file_only = {
            **self.EXPORT_PAYLOAD,
            "tasks": [{**self.EXPORT_PAYLOAD["tasks"][0], "evaluation_mode": "file"}],
        }
        assert self._import_zip(client, headers, payload=file_only).status_code == 201

    def test_import_challenge_over_the_size_limit_is_413_with_the_limit(
        self, client, tokens, monkeypatch
    ):
        from config import Config

        monkeypatch.setattr(Config, "CHALLENGE_ARCHIVE_MAX_COMPRESSED_BYTES", 2 * 1024 * 1024)
        res = client.post(
            "/api/challenges/import",
            data={"file": (io.BytesIO(b"x" * (3 * 1024 * 1024)), "big.zip")},
            headers={"Authorization": f"Bearer {tokens.admin}"},
        )
        assert res.status_code == 413
        body = res.get_json()
        assert body["code"] == "ERR_FILE_TOO_LARGE"
        assert body["limit"] == "2 MB"
        assert "2 MB" in body["error"]

    def test_import_challenge_success_file_upload(self, client, tokens):
        headers = {
            "Authorization": f"Bearer {tokens.admin}",
            "X-CSRF-Token": "test-csrf-token",
            "Cookie": "csrf_token=test-csrf-token",
        }
        res = self._import_zip(client, headers)
        assert res.status_code == 201
        data = res.get_json()
        assert data["title"] == "Imported Challenge"

    def test_import_challenge_stages_and_tasks_created(self, client, tokens, db_session):
        headers = {
            "Authorization": f"Bearer {tokens.admin}",
            "X-CSRF-Token": "test-csrf-token",
            "Cookie": "csrf_token=test-csrf-token",
        }
        res = self._import_zip(client, headers)
        assert res.status_code == 201
        ch_id = res.get_json()["id"]

        ch = db_session.get(Challenge, ch_id)
        assert ch is not None
        assert len(ch.tasks) == 1
        assert ch.tasks[0].title == "Task 1"
        assert len(ch.stages) == 1
        assert ch.stages[0].title == "Preliminary"
        assert ch.tasks[0].stage_id == ch.stages[0].id

    def test_import_refuses_a_task_without_a_stage_next_to_stages(self, client, tokens, db_session):
        payload = {**self.EXPORT_PAYLOAD}
        payload["tasks"] = [{**payload["tasks"][0], "stage_id": None}]
        res = self._import_zip(client, {"Authorization": f"Bearer {tokens.admin}"}, payload)
        assert (res.status_code, res.get_json()["code"]) == (400, "ERR_INVALID_IMPORT_DATA")
        assert Challenge.query.filter_by(title="Imported Challenge").count() == 0

    def test_import_challenge_missing_title(self, client, tokens):
        payload = dict(self.EXPORT_PAYLOAD)
        payload.pop("title")
        headers = {
            "Authorization": f"Bearer {tokens.admin}",
            "X-CSRF-Token": "test-csrf-token",
            "Cookie": "csrf_token=test-csrf-token",
        }
        res = self._import_zip(client, headers, payload)
        assert res.status_code == 400
        # The reason goes to the log, never the exception text to the client
        body = res.get_json()
        assert (body["code"], body["error"]) == (
            "ERR_INVALID_IMPORT_DATA",
            "The import data is invalid.",
        )

    def test_import_challenge_invalid_json(self, client, tokens):
        import io
        import zipfile

        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("challenge.json", b"not valid json")
        zip_buf.seek(0)
        headers = {
            "Authorization": f"Bearer {tokens.admin}",
            "X-CSRF-Token": "test-csrf-token",
            "Cookie": "csrf_token=test-csrf-token",
        }
        res = client.post(
            "/api/challenges/import",
            headers=headers,
            data={"file": (zip_buf, "challenge.zip")},
        )
        assert res.status_code == 400
        body = res.get_json()
        assert (body["code"], body["error"]) == (
            "ERR_INVALID_ARCHIVE",
            "Invalid or corrupt ZIP archive.",
        )

    def test_import_challenge_not_a_dict(self, client, tokens):
        import io
        import zipfile

        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("challenge.json", json.dumps(["not", "a", "dict"]))
        zip_buf.seek(0)
        headers = {
            "Authorization": f"Bearer {tokens.admin}",
            "X-CSRF-Token": "test-csrf-token",
            "Cookie": "csrf_token=test-csrf-token",
        }
        res = client.post(
            "/api/challenges/import",
            headers=headers,
            data={"file": (zip_buf, "challenge.zip")},
        )
        assert res.status_code == 400
        assert res.get_json()["code"] == "ERR_INVALID_IMPORT_DATA"

    def test_import_challenge_no_data(self, client, tokens):
        headers = {
            "Authorization": f"Bearer {tokens.admin}",
            "X-CSRF-Token": "test-csrf-token",
            "Cookie": "csrf_token=test-csrf-token",
        }
        res = client.post(
            "/api/challenges/import",
            data=b"",
            content_type="application/json",
            headers=headers,
        )
        assert res.status_code == 400
        assert "multipart" in res.get_json()["error"].lower()

    def test_import_challenge_no_file_in_form(self, client, tokens):
        headers = {
            "Authorization": f"Bearer {tokens.admin}",
            "X-CSRF-Token": "test-csrf-token",
            "Cookie": "csrf_token=test-csrf-token",
        }
        res = client.post(
            "/api/challenges/import",
            headers=headers,
            data={"wrong_field": (io.BytesIO(b"{}"), "challenge.zip")},
        )
        assert res.status_code == 400
        assert "no file" in res.get_json()["error"].lower()

    def test_import_challenge_wrong_extension(self, client, tokens):
        headers = {
            "Authorization": f"Bearer {tokens.admin}",
            "X-CSRF-Token": "test-csrf-token",
            "Cookie": "csrf_token=test-csrf-token",
        }
        res = client.post(
            "/api/challenges/import",
            headers=headers,
            data={"file": (io.BytesIO(b"{}"), "data.csv")},
        )
        assert res.status_code == 400
        assert "extension" in res.get_json()["error"].lower()

    def test_import_challenge_competitor_forbidden(self, client, tokens):
        headers = {
            "Authorization": f"Bearer {tokens.competitor}",
            "X-CSRF-Token": "test-csrf-token",
            "Cookie": "csrf_token=test-csrf-token",
        }
        res = self._import_zip(client, headers)
        assert res.status_code == 403
        assert "role" in res.get_json()["error"].lower()

    def test_import_challenge_jury_forbidden(
        self, client, db_session, challenge_with_stages_and_tasks, create_user
    ):
        jury = create_user(username="jury_noimport", role="jury")
        from utils.auth_utils import generate_token

        jury_token = generate_token(jury.id, jury.role)
        headers = {
            "Authorization": f"Bearer {jury_token}",
            "X-CSRF-Token": "test-csrf-token",
            "Cookie": "csrf_token=test-csrf-token",
        }
        res = self._import_zip(client, headers, self.EXPORT_PAYLOAD)
        assert res.status_code == 403
        assert "role" in res.get_json()["error"].lower()

    def test_import_challenge_with_zip_files(self, client, db_session, tokens):
        import io
        import os
        import zipfile

        from flask import current_app

        from models import Challenge

        zip_buf = io.BytesIO()
        old_task_uuid = "019efa69-ec26-718d-9fbc-d05408b246f3"
        manifest = {
            "title": "ZIP Import Challenge",
            "description": "ZIP description",
            "max_eval_requests": 15,
            "ram_limit_mb": 2048,
            "time_limit_sec": 120,
            "gpu_required": False,
            "timezone": "UTC",
            "workspace": NO_CHOICE,
            "stages": [],
            "tasks": [
                {
                    "id": old_task_uuid,
                    "title": "ZIP Task 1",
                    "folder_name": "zip-task-1",
                    "description": "ZIP Task 1 description",
                    "files": [
                        {
                            "filename": "labels.parquet",
                            "saved_name": "labels.parquet",
                            "size_bytes": 12,
                            "sha256": "0" * 64,
                        },
                        {
                            "filename": "absent.csv",
                            "saved_name": "absent.csv",
                            "size_bytes": 999,
                            "sha256": "1" * 64,
                        },
                    ],
                    "evaluator_script_path": f"/some/old/path/task_{old_task_uuid}/evaluator.py",
                    "baseline_notebook_path": (
                        f"/some/old/path/task_{old_task_uuid}/baseline_test.ipynb"
                    ),
                }
            ],
        }

        with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("challenge.json", json.dumps(manifest))
            eval_py = (
                b'METRIC_NAME = "import_metric"\n'
                b'SUBMISSION_COLUMNS = [{"name": "id", "type": "string"}]\n'
                b'LABELS_COLUMNS = [{"name": "id", "type": "string"}]\n'
                b'print("evaluator")\n'
            )
            zf.writestr(f"tasks/{old_task_uuid}/evaluator.py", eval_py)
            zf.writestr(f"tasks/{old_task_uuid}/baseline_test.ipynb", b"print('notebook')")
            zf.writestr(f"tasks/{old_task_uuid}/labels.parquet", b"labels_content")

        zip_buf.seek(0)

        headers = {
            "Authorization": f"Bearer {tokens.admin}",
            "X-CSRF-Token": "test-csrf-token",
            "Cookie": "csrf_token=test-csrf-token",
        }
        res = client.post(
            "/api/challenges/import",
            headers=headers,
            data={"file": (zip_buf, "challenge.zip")},
        )
        assert res.status_code == 201
        res_data = res.get_json()
        new_ch_id = res_data["id"]

        ch = db_session.get(Challenge, new_ch_id)
        assert ch is not None
        assert len(ch.tasks) == 1
        new_task = ch.tasks[0]
        assert new_task.title == "ZIP Task 1"

        upload_folder = current_app.config.get("UPLOAD_FOLDER")
        new_task_dir = os.path.join(upload_folder, f"task_{new_task.id}")
        assert os.path.isdir(new_task_dir)

        evaluator_local = os.path.join(new_task_dir, "evaluator.py")
        baseline_local = os.path.join(new_task_dir, "baseline_test.ipynb")
        labels_local = os.path.join(new_task_dir, "labels.parquet")

        assert os.path.isfile(evaluator_local)
        assert os.path.isfile(baseline_local)
        assert os.path.isfile(labels_local)

        with open(evaluator_local, "rb") as f:
            assert b"METRIC_NAME" in f.read()

        with open(baseline_local, "rb") as f:
            assert f.read() == b"print('notebook')"

        with open(labels_local, "rb") as f:
            assert f.read() == b"labels_content"

        assert new_task.evaluator_script_path == evaluator_local
        assert new_task.evaluator_metric_name == "import_metric"
        assert new_task.baseline_notebook_path == baseline_local
        # Size and sha256 are recomputed from the extracted bytes, not taken from the JSON
        import hashlib

        labels_entry, absent_entry = json.loads(new_task.files)
        assert labels_entry["size_bytes"] == len(b"labels_content")
        assert labels_entry["sha256"] == hashlib.sha256(b"labels_content").hexdigest()
        assert "size_bytes" not in absent_entry
        assert "sha256" not in absent_entry


# ── Import competitors CSV (POST /api/admin/import-competitors-csv) ──


class TestImportCompetitorsCsv:
    """POST /api/admin/import-competitors-csv"""

    VALID_CSV = (
        "name,surname,middle_name,birth_date,grade,school,city\n"
        "Alice,Smith,Marie,2008-05-14,10,High School A,New York\n"
        "Bob,Jones,Robert,2007-09-22,11,High School B,Los Angeles\n"
    )

    def _upload_csv(self, client, challenge_id, token, csv_data=None, filename="competitors.csv"):
        if csv_data is None:
            csv_data = self.VALID_CSV
        return client.post(
            f"/api/admin/import-competitors-csv?challenge_id={challenge_id}",
            headers={"Authorization": f"Bearer {token}"},
            data={"file": (io.BytesIO(csv_data.encode("utf-8")), filename)},
        )

    def test_import_competitors_success(self, client, tokens, sample_challenge):
        res = self._upload_csv(client, sample_challenge.id, tokens.admin)
        assert res.status_code == 201
        data = res.get_json()
        assert data["message"].startswith("Successfully imported")
        assert len(data["competitors"]) == 2
        assert data["competitors"][0]["name"] == "Alice"
        assert data["competitors"][1]["name"] == "Bob"

    def test_import_draws_new_suffixes_for_taken_or_repeated_names(
        self, client, db_session, tokens, sample_challenge, create_user, monkeypatch
    ):
        create_user(username="comp_ali_smi_aaaa", alias_id="Neon-Nova-aaaa")
        db_session.commit()
        csv_data = (
            "name,surname,middle_name,birth_date,grade,school,city\n"
            "Alice,Smith,Marie,2008-05-14,10,School A,Sofia\n"
            "Alice,Smith,Anne,2008-06-14,10,School A,Sofia\n"
        )
        # Both rows draw the taken name, then the same new one, then the second a free one
        suffixes = iter(["aaaa", "aaaa", "bbbb", "bbbb", "cccc"])
        monkeypatch.setattr("routes.admin.random_suffix", lambda: next(suffixes))
        aliases = iter(["Neon-Nova-aaaa", "Neon-Nova-bbbb", "Neon-Nova-cccc"])
        monkeypatch.setattr("routes.admin.generate_pseudonym", lambda: next(aliases))
        res = self._upload_csv(client, sample_challenge.id, tokens.admin, csv_data)
        assert res.status_code == 201
        imported = res.get_json()["competitors"]
        assert [c["generated_username"] for c in imported] == [
            "comp_ali_smi_bbbb",
            "comp_ali_smi_cccc",
        ]
        assert [c["alias_id"] for c in imported] == ["Neon-Nova-cccc", "Neon-Nova-bbbb"]

    def test_import_competitors_as_jury(
        self, client, db_session, sample_future_challenge, create_user
    ):
        jury = create_user(
            username="jury_csv", role="jury", jury_challenges=[sample_future_challenge]
        )
        from utils.auth_utils import generate_token

        jury_token = generate_token(jury.id, jury.role)
        res = self._upload_csv(client, sample_future_challenge.id, jury_token)
        assert res.status_code == 201
        assert len(res.get_json()["competitors"]) == 2

    def test_import_competitors_rejects_unassigned_jury(
        self, client, db_session, sample_future_challenge, create_user
    ):
        jury = create_user(username="unassigned_jury_csv", role="jury")
        from utils.auth_utils import generate_token

        jury_token = generate_token(jury.id, jury.role)
        res = self._upload_csv(client, sample_future_challenge.id, jury_token)

        assert res.status_code == 403
        assert res.get_json()["code"] == "ERR_ACCESS_DENIED"

    def test_import_competitors_creates_users_in_db(
        self, client, tokens, sample_challenge, db_session
    ):
        res = self._upload_csv(client, sample_challenge.id, tokens.admin)
        assert res.status_code == 201

        imported = res.get_json()["competitors"]
        assert len(imported) == 2
        for comp in imported:
            user = User.query.filter_by(username=comp["generated_username"]).first()
            assert user is not None
            assert user.challenge_id == sample_challenge.id

    def test_import_competitors_no_challenge_id(self, client, tokens):
        res = client.post(
            "/api/admin/import-competitors-csv",
            headers={"Authorization": f"Bearer {tokens.admin}"},
            data={"file": (io.BytesIO(self.VALID_CSV.encode("utf-8")), "competitors.csv")},
        )
        assert res.status_code == 400
        assert "challenge_id" in res.get_json()["error"].lower()

    def test_import_competitors_invalid_challenge(self, client, tokens):
        res = self._upload_csv(client, 99999, tokens.admin)
        assert res.status_code == 400
        assert "invalid challenge_id" in res.get_json()["error"].lower()

    def test_import_competitors_no_file(self, client, tokens, sample_challenge):
        res = client.post(
            f"/api/admin/import-competitors-csv?challenge_id={sample_challenge.id}",
            headers={"Authorization": f"Bearer {tokens.admin}"},
        )
        assert res.status_code == 400
        assert "no file" in res.get_json()["error"].lower()

    def test_import_competitors_wrong_extension(self, client, tokens, sample_challenge):
        res = client.post(
            f"/api/admin/import-competitors-csv?challenge_id={sample_challenge.id}",
            headers={"Authorization": f"Bearer {tokens.admin}"},
            data={"file": (io.BytesIO(b"a,b\n1,2"), "data.json")},
        )
        assert res.status_code == 400
        assert "extension" in res.get_json()["error"].lower()

    def test_import_competitors_csv_over_the_limit_is_413(
        self, client, tokens, sample_challenge, monkeypatch
    ):
        monkeypatch.setattr("routes.admin.MAX_COMPETITOR_CSV_BYTES", 1024 * 1024)
        res = self._upload_csv(client, sample_challenge.id, tokens.admin, "a,b\n" * 300_000)
        assert res.status_code == 413
        body = res.get_json()
        assert body["code"] == "ERR_FILE_TOO_LARGE"
        assert body["limit"] == "1 MB"

    def test_import_competitors_invalid_csv(self, client, tokens, sample_challenge):
        res = client.post(
            f"/api/admin/import-competitors-csv?challenge_id={sample_challenge.id}",
            headers={"Authorization": f"Bearer {tokens.admin}"},
            data={"file": (io.BytesIO(b"\xff\xfe\x00\x01"), "competitors.csv")},
        )
        assert res.status_code == 400

    def test_import_competitors_failure_keeps_the_exception_out_of_the_response(
        self, client, tokens, sample_challenge, monkeypatch
    ):
        def fail(*_args):
            raise RuntimeError("connection to /var/run/postgresql refused")

        monkeypatch.setattr("routes.admin.generate_unique_username", fail)
        res = self._upload_csv(client, sample_challenge.id, tokens.admin)
        assert res.status_code == 400
        body = res.get_json()
        assert (body["code"], body["error"]) == (
            "ERR_CSV_PARSE_FAILED",
            "Failed to parse CSV file.",
        )

    def test_import_competitors_missing_columns(self, client, tokens, sample_challenge):
        csv_data = "name,grade\nAlice,10\n"
        res = self._upload_csv(client, sample_challenge.id, tokens.admin, csv_data)
        assert res.status_code == 400
        assert "column" in res.get_json()["error"].lower()

    def test_import_competitors_competitor_forbidden(self, client, tokens, sample_challenge):
        res = self._upload_csv(client, sample_challenge.id, tokens.competitor)
        assert res.status_code == 403
        assert "role" in res.get_json()["error"].lower()

    def test_import_competitors_skips_empty_rows(self, client, tokens, sample_challenge):
        csv_data = (
            "name,surname,middle_name,birth_date,grade,school,city\n"
            "Alice,Smith,Marie,2008-05-14,10,School A,City A\n"
            ",,,,,,\n"
            "Bob,Jones,Robert,2007-09-22,11,School B,City B\n"
        )
        res = self._upload_csv(client, sample_challenge.id, tokens.admin, csv_data)
        assert res.status_code == 201
        assert len(res.get_json()["competitors"]) == 2

    def test_import_competitors_skips_duplicates(self, client, tokens, sample_challenge):
        csv_data1 = (
            "name,surname,middle_name,birth_date,grade,school,city\n"
            "Alice,Smith,Marie,2008-05-14,10,School A,City A\n"
        )
        res1 = self._upload_csv(client, sample_challenge.id, tokens.admin, csv_data1)
        assert res1.status_code == 201
        assert len(res1.get_json()["competitors"]) == 1

        csv_data2 = (
            "name,surname,middle_name,birth_date,grade,school,city\n"
            "Alice,Smith,Marie,2008-05-14,10,School A,City A\n"
            "Bob,Jones,Robert,2007-09-22,11,School B,City B\n"
        )
        res2 = self._upload_csv(client, sample_challenge.id, tokens.admin, csv_data2)
        assert res2.status_code == 201
        assert len(res2.get_json()["competitors"]) == 1
        assert res2.get_json()["competitors"][0]["name"] == "Bob"

    def test_import_competitors_with_anonymity_flag(
        self, client, tokens, sample_challenge, db_session
    ):
        csv_data = (
            "name,surname,middle_name,birth_date,grade,school,city,is_anonymous\n"
            "Alice,Smith,Marie,2008-05-14,10,School A,City A,1\n"
            "Bob,Jones,Robert,2007-09-22,11,School B,City B,0\n"
        )
        res = self._upload_csv(client, sample_challenge.id, tokens.admin, csv_data)
        assert res.status_code == 201
        data = res.get_json()
        assert len(data["competitors"]) == 2

        alice = User.query.filter_by(username=data["competitors"][0]["generated_username"]).first()
        assert alice is not None
        assert alice.is_anonymous is True

        bob = User.query.filter_by(username=data["competitors"][1]["generated_username"]).first()
        assert bob is not None
        assert bob.is_anonymous is False

    def test_import_competitors_anonymity_defaults(
        self, client, tokens, sample_challenge, db_session
    ):
        # 1. Test no column for anonymity (neither "anonymous" nor "is_anonymous")
        csv_data_no_col = (
            "name,surname,middle_name,birth_date,grade,school,city\n"
            "Charlie,Brown,C,2008-03-03,10,School A,City A\n"
        )
        res = self._upload_csv(client, sample_challenge.id, tokens.admin, csv_data_no_col)
        assert res.status_code == 201
        data = res.get_json()
        charlie = User.query.filter_by(
            username=data["competitors"][0]["generated_username"]
        ).first()
        assert charlie is not None
        assert charlie.is_anonymous is False

        # 2. Test columns exist but values are empty, spaces, or missing
        csv_data_empty_val = (
            "name,surname,middle_name,birth_date,grade,school,city,anonymous,is_anonymous\n"
            "Dave,Miller,D,2007-04-04,10,School A,City A,,\n"
            "Eve,Wilson,E,2008-05-05,11,School B,City B,  ,  \n"
        )
        res = self._upload_csv(client, sample_challenge.id, tokens.admin, csv_data_empty_val)
        assert res.status_code == 201
        data = res.get_json()
        assert len(data["competitors"]) == 2

        dave = User.query.filter_by(username=data["competitors"][0]["generated_username"]).first()
        assert dave is not None
        assert dave.is_anonymous is False

        eve = User.query.filter_by(username=data["competitors"][1]["generated_username"]).first()
        assert eve is not None
        assert eve.is_anonymous is False
