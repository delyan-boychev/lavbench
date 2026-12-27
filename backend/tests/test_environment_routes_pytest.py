"""Tests for nanoColab environments: settings, sync, publish, locks, extension and launch."""

import io
import json
import logging
import os
import threading
import uuid
import zipfile
from datetime import UTC, datetime, timedelta

import pytest

from config import Config
from models import (
    AuditLog,
    Challenge,
    Environment,
    Stage,
    Submission,
    Task,
    User,
    Workspace,
    db,
)
from routes import environment as environment_routes
from services import (
    environment_package,
    environment_service,
    nanocolab_client,
    nanocolab_limits,
    workspace_service,
)
from tests.helpers.nanocolab_fake import IMAGES, install
from utils.auth_utils import generate_token
from utils.cache_utils import delete_cached, get_cached, set_cached
from utils.dates import utcnow
from utils.sse import close_pubsub, subscribe_channel
from utils.sse_utils import environment_channel

NOTEBOOK = json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": []}).encode()


@pytest.fixture
def fake(monkeypatch, tmp_path):
    return install(monkeypatch, tmp_path)


@pytest.fixture
def queued(monkeypatch):
    calls = []
    monkeypatch.setattr(environment_service, "enqueue_sync", calls.append)
    return calls


@pytest.fixture
def gpu_workers(monkeypatch):
    """The GPU types live workers report; none until a test names them."""
    live: set[str] = set()
    monkeypatch.setattr(environment_service, "live_gpu_types", lambda: live)
    return live


@pytest.fixture
def stage(db_session, sample_challenge):
    stage = Stage(
        title="Round 1",
        challenge_id=sample_challenge.id,
        stage_number=1,
        start_time=utcnow() - timedelta(minutes=30),
        end_time=utcnow() + timedelta(minutes=60),
    )
    db_session.add(stage)
    db_session.commit()
    return stage


def _task(db_session, challenge, stage, title="Image Classification"):
    task = Task(challenge_id=challenge.id, stage_id=stage.id if stage else None, title=title)
    db_session.add(task)
    db_session.flush()
    folder = f"{Config.UPLOAD_FOLDER}/task_{task.id}"
    os.makedirs(folder, exist_ok=True)
    with open(f"{folder}/0_train.csv", "wb") as handle:
        handle.write(b"id,x\n1,2\n")
    with open(f"{folder}/1_labels.parquet", "wb") as handle:
        handle.write(b"PAR1secret")
    with open(f"{folder}/baseline_starter.ipynb", "wb") as handle:
        handle.write(NOTEBOOK)
    task.files = json.dumps(
        [
            {"filename": "train.csv", "saved_name": "0_train.csv", "size_bytes": 9},
            {"filename": "labels.parquet", "saved_name": "1_labels.parquet", "size_bytes": 10},
        ]
    )
    task.baseline_notebook_path = f"{folder}/baseline_starter.ipynb"
    db_session.commit()
    return task


@pytest.fixture
def task(db_session, sample_challenge, stage, fake):
    return _task(db_session, sample_challenge, stage)


@pytest.fixture
def jury_token(create_user, db_session, sample_challenge):
    jury = create_user(username="jury_env", role="jury", jury_challenges=[sample_challenge])
    db_session.commit()
    return generate_token(jury.id, "jury")


WORKSPACE = {
    "enabled": True,
    "python_version": "3.12",
    "requirements": "pandas==2.3.3\npyarrow==22.0.0",
    "profile_id": "cpu-compact",
    "workspace_gib": 10,
}


class _Found:
    """One environment from the list, shaped like a response."""

    status_code = 200

    def __init__(self, body):
        self._body = body

    def get_json(self):
        return self._body


def _not_started(db_session, stage):
    """Move the stage ahead, inside the competition, since its environment freezes at its start."""
    stage.start_time = utcnow() + timedelta(minutes=30)
    stage.end_time = utcnow() + timedelta(minutes=60)
    db_session.commit()


def _environments(client, headers, challenge):
    return client.get(f"/api/challenges/{challenge.id}/environments", headers=headers)


def _get(client, headers, challenge, stage):
    rows = _environments(client, headers, challenge).get_json()["environments"]
    stage_id = str(stage.id) if stage else None
    return _Found(next(row for row in rows if row["stage_id"] == stage_id))


def _set_workspace(client, headers, challenge, **changes):
    body = {"workspace": {**WORKSPACE, **changes}}
    return client.put(f"/api/challenges/{challenge.id}", json=body, headers=headers)


def _save(client, headers, challenge, stage, **changes):
    response = _set_workspace(client, headers, challenge, **changes)
    if response.status_code != 200:
        return response
    return _get(client, headers, challenge, stage)


def _ready_environment(client, admin, challenge, stage):
    response = _save(client, admin, challenge, stage)
    assert response.status_code == 200, response.get_json()
    env_id = response.get_json()["id"]
    assert environment_service.sync_environment(env_id) == "ok"
    return env_id


def _publish(client, admin, challenge, env_id):
    return client.post(
        f"/api/challenges/{challenge.id}/environments/{env_id}/publish", headers=admin
    )


# ── Disabled integration ──


def test_routes_answer_disabled_without_url(client, sample_challenge, tokens, auth_headers):
    response = _environments(client, auth_headers(tokens.admin), sample_challenge)
    assert response.status_code == 404
    assert response.get_json()["code"] == "ERR_NANOCOLAB_DISABLED"


def test_image_list_answers_unavailable_without_url(client, tokens, auth_headers):
    response = client.get("/api/environment/images", headers=auth_headers(tokens.admin))
    assert response.status_code == 200
    body = response.get_json()
    assert body["available"] is False
    assert (body["python_versions"], body["profiles"], body["gpu_types"]) == ([], [], [])


def test_enabling_workspaces_without_nanocolab_is_a_field_error(
    client, sample_challenge, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    response = _set_workspace(client, admin, sample_challenge)
    assert response.status_code == 422
    assert response.get_json()["field"] == "workspace.enabled"
    assert _set_workspace(client, admin, sample_challenge, enabled=False).status_code == 200


# ── Competition setting ──


def test_list_shows_an_unchecked_machine_as_unknown_and_never_calls_nanocolab(
    client, fake, sample_challenge, stage, tokens, auth_headers
):
    body = _get(client, auth_headers(tokens.admin), sample_challenge, stage).get_json()
    assert body["id"] is None
    assert body["stage_title"] == "Round 1"
    machine = (body["profile_id"], body["cpu_cores"], body["memory_gib"], body["workspace_gib"])
    assert machine == (None, None, None, 10)
    assert body["status"]["state"] == "off"
    assert fake.calls == []


def test_setting_derives_each_stage_environment_and_queues_a_sync(
    client, fake, queued, db_session, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    response = _set_workspace(client, admin, sample_challenge, profile_id="cpu-standard")
    assert response.status_code == 200, response.get_json()
    workspace = response.get_json()["workspace"]
    assert (workspace["profile_id"], workspace["python_version"]) == ("cpu-standard", "3.12")
    env = Environment.query.filter_by(stage_id=stage.id).one()
    assert (env.enabled, env.cpu_cores, env.memory_gib) == (True, 2, 12)
    assert (env.python_version, env.build_state, env.image_digest) == ("3.12", "WAITING", None)
    assert "pandas==2.3.3" in env.lock
    assert env.follows_default is True
    assert queued == [env.id]
    body = _get(client, admin, sample_challenge, stage).get_json()
    assert body["folders"] == ["image-classification"]
    assert (body["python_version"], body["build"]["state"]) == ("3.12", "WAITING")
    entry = AuditLog.query.filter_by(target_type="challenge", action_type="update").one()
    assert entry.details["workspace"]["profile_id"] == "cpu-standard"


def test_new_stages_inherit_the_setting_and_follow_its_edits(
    client, fake, queued, db_session, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    assert _set_workspace(client, admin, sample_challenge).status_code == 200
    created = client.post(
        f"/api/challenges/{sample_challenge.id}/stages",
        json={
            "title": "Round 2",
            "start_time": (stage.end_time + timedelta(minutes=10)).isoformat(),
            "end_time": (stage.end_time + timedelta(minutes=50)).isoformat(),
        },
        headers=admin,
    )
    assert created.status_code == 201, created.get_json()
    second = db_session.get(Stage, created.get_json()["id"])
    assert second.environment.enabled and second.environment.python_version == "3.12"
    assert second.environment.lock == Environment.query.filter_by(stage_id=stage.id).one().lock
    edited = _set_workspace(client, admin, sample_challenge, workspace_gib=20, auto_publish=True)
    assert edited.status_code == 200
    for env in Environment.query.all():
        assert (env.workspace_gib, env.auto_publish) == (20, True)
    assert _set_workspace(client, admin, sample_challenge, enabled=False).status_code == 200
    assert not any(env.enabled for env in Environment.query.all())


def test_turning_workspaces_off_clears_every_emergency_switch(
    client,
    fake,
    queued,
    db_session,
    sample_challenge,
    stage,
    task,
    tokens,
    auth_headers,
    sample_admin,
):
    admin = auth_headers(tokens.admin)
    assert _set_workspace(client, admin, sample_challenge).status_code == 200
    switch = f"/api/tasks/{task.id}/emergency-upload"
    on = client.put(switch, json={"enabled": True, "reason": "Outage"}, headers=admin)
    assert on.status_code == 200, on.get_json()
    assert _set_workspace(client, admin, sample_challenge, enabled=False).status_code == 200
    db_session.expire_all()
    # Otherwise the next workspace round would take uploads with no fresh reason
    assert db_session.get(Task, task.id).emergency_upload_enabled is False
    cleared = AuditLog.query.filter_by(action_type="emergency_upload", target_id=task.id)
    assert [(entry.reason, entry.admin_id) for entry in cleared.order_by(AuditLog.id)] == [
        ("Outage", sample_admin.id),
        ("Workspaces turned off", sample_admin.id),
    ]
    assert _set_workspace(client, admin, sample_challenge).status_code == 200
    db_session.expire_all()
    assert db_session.get(Task, task.id).emergency_upload_enabled is False


def test_a_stage_change_that_clears_a_switch_names_its_admin_and_cause(
    client,
    fake,
    queued,
    db_session,
    sample_challenge,
    stage,
    task,
    tokens,
    auth_headers,
    sample_admin,
):
    admin = auth_headers(tokens.admin)
    assert _set_workspace(client, admin, sample_challenge, enabled=False).status_code == 200
    # A switch left on in a stage without workspaces, cleared by the next derivation
    later = Stage(
        title="Round 2",
        challenge_id=sample_challenge.id,
        stage_number=2,
        start_time=utcnow() + timedelta(days=1),
        end_time=utcnow() + timedelta(days=2),
    )
    db_session.add(later)
    db_session.commit()
    db_session.get(Task, task.id).emergency_upload_enabled = True
    db_session.commit()
    deleted = client.delete(
        f"/api/challenges/{sample_challenge.id}/stages/{later.id}", headers=admin
    )
    assert deleted.status_code == 200, deleted.get_json()
    db_session.expire_all()
    assert db_session.get(Task, task.id).emergency_upload_enabled is False
    entry = AuditLog.query.filter_by(action_type="emergency_upload", target_id=task.id).one()
    assert (entry.admin_id, entry.reason) == (sample_admin.id, "Stage Round 2 deleted")


def test_moving_a_task_to_a_stage_without_workspaces_clears_its_switch(
    client,
    fake,
    queued,
    db_session,
    sample_challenge,
    stage,
    task,
    tokens,
    auth_headers,
    sample_admin,
):
    admin = auth_headers(tokens.admin)
    assert _set_workspace(client, admin, sample_challenge).status_code == 200
    switch = f"/api/tasks/{task.id}/emergency-upload"
    on = client.put(switch, json={"enabled": True, "reason": "Outage"}, headers=admin)
    assert on.status_code == 200, on.get_json()
    # A stage with no environment row has no workspaces
    second = Stage(
        title="Round 2",
        challenge_id=sample_challenge.id,
        stage_number=2,
        start_time=stage.end_time,
        end_time=stage.end_time + timedelta(minutes=30),
    )
    db_session.add(second)
    db_session.commit()
    moved = _edit_task(client, admin, task, stage_id=str(second.id))
    assert moved.status_code == 200, moved.get_json()
    assert moved.get_json()["emergency_upload_enabled"] is False
    entry = (
        AuditLog.query.filter_by(action_type="emergency_upload", target_id=task.id)
        .order_by(AuditLog.id.desc())
        .first()
    )
    assert (entry.admin_id, entry.reason) == (
        sample_admin.id,
        "Task moved to a stage without workspaces",
    )


def test_published_stages_keep_their_settings_while_others_follow(
    client, fake, queued, db_session, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    later = Stage(
        title="Round 2",
        challenge_id=sample_challenge.id,
        stage_number=2,
        start_time=stage.end_time + timedelta(minutes=10),
        end_time=stage.end_time + timedelta(minutes=50),
    )
    db_session.add(later)
    db_session.commit()
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    assert _publish(client, admin, sample_challenge, env_id).status_code == 200
    edited = _set_workspace(client, admin, sample_challenge, workspace_gib=40)
    assert edited.status_code == 200, edited.get_json()
    published = db_session.get(Environment, env_id)
    assert published.workspace_gib == 10
    assert Environment.query.filter_by(stage_id=later.id).one().workspace_gib == 40


def test_nanocolab_is_asked_only_when_the_environment_or_compute_changes(
    client, db_session, fake, queued, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    _not_started(db_session, stage)
    assert _set_workspace(client, admin, sample_challenge).status_code == 200
    fake.calls.clear()
    fake.fail("GET", "/v1/images", status=503)
    resized = _set_workspace(client, admin, sample_challenge, workspace_gib=30)
    assert resized.status_code == 200
    # Trailing spaces and blank lines do not change the requirements
    spaced = "pandas==2.3.3  \npyarrow==22.0.0\n\n"
    same = _set_workspace(client, admin, sample_challenge, workspace_gib=30, requirements=spaced)
    assert same.status_code == 200
    assert fake.calls == []
    moved = _set_workspace(client, admin, sample_challenge, profile_id="cpu-standard")
    assert moved.status_code == 200
    assert ("GET", "/v1/images") not in fake.calls
    changed = _set_workspace(client, admin, sample_challenge, python_version="3.13")
    assert changed.status_code == 503
    assert changed.get_json()["code"] == "ERR_NANOCOLAB_UNAVAILABLE"


def test_field_errors_name_the_field_and_the_allowed_values(
    client, fake, queued, sample_challenge, stage, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    requirements_error = ("ERR_ENVIRONMENT_REQUIREMENTS_INVALID", "workspace.requirements")
    cases = [
        ({"python_version": "3.9"}, "ERR_INVALID_PYTHON_VERSION", "workspace.python_version"),
        ({"python_version": "three"}, "ERR_INVALID_PYTHON_VERSION", "workspace.python_version"),
        ({"requirements": "pandas>=2"}, *requirements_error),
        ({"requirements": "-r other.txt"}, *requirements_error),
        ({"requirements": "pandas==2.3.3\npandas==2.3.3"}, *requirements_error),
        ({"profile_id": "gpu-huge"}, "ERR_INVALID_WORKSPACE_PROFILE", "workspace.profile_id"),
        ({"gpu_type": "nvidia-h100"}, "ERR_INVALID_GPU_TYPE", "workspace.gpu_type"),
        ({"workspace_gib": 5}, "ERR_INVALID_WORKSPACE_SIZE", "workspace.workspace_gib"),
        ({"workspace_gib": 500}, "ERR_INVALID_WORKSPACE_SIZE", "workspace.workspace_gib"),
        (
            {"archive_until": "2000-01-01T00:00"},
            "ERR_INVALID_ARCHIVE_DATE",
            "workspace.archive_until",
        ),
        ({"archive_until": "soon"}, "ERR_INVALID_DATE_FORMAT", "workspace.archive_until"),
    ]
    for changes, code, field in cases:
        body = _set_workspace(client, admin, sample_challenge, **changes).get_json()
        assert (body["code"], body["field"]) == (code, field), changes
    # The range comes from nanoColab with the save; a number of another type is malformed
    malformed = _set_workspace(client, admin, sample_challenge, workspace_gib="10").get_json()
    assert malformed["code"] == "ERR_VALIDATION"
    profile = _set_workspace(client, admin, sample_challenge, profile_id="gpu-huge").get_json()
    assert profile["allowed"] == "CPU Compact, CPU Standard"
    assert profile["error"] == "Machine must be one of: CPU Compact, CPU Standard."
    version = _set_workspace(client, admin, sample_challenge, python_version="3.9").get_json()
    assert version["allowed"] == "3.12, 3.13"
    unpinned = _set_workspace(
        client, admin, sample_challenge, requirements="numpy==2.3.4\npandas>=2"
    ).get_json()
    assert (unpinned["reason"], unpinned["line"], unpinned["package"]) == (
        "not_pinned",
        2,
        "pandas",
    )
    size = _set_workspace(client, admin, sample_challenge, workspace_gib=5).get_json()
    assert (size["min"], size["max"]) == (10, 100)
    assert "between 10 and 100 GiB" in size["error"]
    assert Environment.query.count() == 0


def test_each_task_reports_whether_its_stage_has_workspaces(
    client, fake, queued, sample_challenge, stage, task, tokens, auth_headers
):
    student = auth_headers(tokens.competitor)
    url = f"/api/challenges/{sample_challenge.id}"
    assert client.get(url, headers=student).get_json()["tasks"][0]["submit_paths"] == ["upload"]
    assert _set_workspace(client, auth_headers(tokens.admin), sample_challenge).status_code == 200
    body = client.get(url, headers=student).get_json()
    assert "workspaces_enabled" not in body
    assert body["tasks"][0]["submit_paths"] == ["workspace"]


def test_profiles_come_from_nanocolab_and_its_first_is_the_default(
    client, fake, queued, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    listing = client.get("/api/environment/images", headers=admin).get_json()
    assert listing["available"] is True
    assert [(p["id"], p["default"]) for p in listing["profiles"]] == [
        ("cpu-compact", True),
        ("cpu-standard", False),
    ]
    assert listing["workspace_gib"] == {"min": 10, "max": 100, "default": 10}
    assert "limits" not in listing
    fake.profiles = [
        {"id": "broken", "name": "", "cpu_cores": 2, "memory_gib": 8, "per_node": 3},
        {"id": "cpu-large", "name": "CPU Large", "cpu_cores": 2, "memory_gib": 12, "per_node": 2},
    ]
    # Five minutes later the cached limits are refreshed
    delete_cached(nanocolab_limits.LIMITS_KEY)
    listing = client.get("/api/environment/images", headers=admin).get_json()
    assert [(p["id"], p["default"]) for p in listing["profiles"]] == [("cpu-large", True)]
    refused = _set_workspace(client, admin, sample_challenge).get_json()
    assert refused["code"] == "ERR_INVALID_WORKSPACE_PROFILE"
    assert refused["allowed"] == "CPU Large"
    saved = _set_workspace(client, admin, sample_challenge, profile_id="")
    assert saved.status_code == 200, saved.get_json()
    assert Environment.query.filter_by(stage_id=stage.id).one().profile_id == "cpu-large"


def test_the_storage_default_is_clamped_into_nanocolabs_range(
    client, fake, queued, db_session, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    without_storage = {key: value for key, value in WORKSPACE.items() if key != "workspace_gib"}
    for low, high, default in ((20, 100, 20), (1, 8, 8)):
        fake.limits["disk"].update(work_gib_min=low, work_gib_max=high)
        delete_cached(nanocolab_limits.LIMITS_KEY)
        listing = client.get("/api/environment/images", headers=admin).get_json()
        assert listing["workspace_gib"] == {"min": low, "max": high, "default": default}
        saved = client.put(
            f"/api/challenges/{sample_challenge.id}",
            json={"workspace": without_storage},
            headers=admin,
        )
        assert saved.status_code == 200, saved.get_json()
        db_session.refresh(sample_challenge.workspace_setting)
        assert sample_challenge.workspace_setting.workspace_gib == default


def test_without_nanocolab_limits_the_catalog_is_unavailable(
    client, fake, queued, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    fake.fail("GET", "/v1/limits", status=503)
    listing = client.get("/api/environment/images", headers=admin)
    assert listing.status_code == 503
    assert listing.get_json()["code"] == "ERR_NANOCOLAB_UNAVAILABLE"
    refused = _set_workspace(client, admin, sample_challenge)
    assert refused.status_code == 503
    assert refused.get_json()["code"] == "ERR_NANOCOLAB_UNAVAILABLE"
    # An answer without a profile LavBench can show counts as no answer
    fake.failures.clear()
    fake.profiles = []
    assert client.get("/api/environment/images", headers=admin).status_code == 503
    assert get_cached(nanocolab_limits.LIMITS_KEY) is None


def test_image_list_offers_one_python_version_per_minor_and_the_gpus(
    client, fake, gpu_workers, sample_challenge, tokens, auth_headers
):
    gpu_workers.add("nvidia-l4")
    fake.images += [
        {**IMAGES[0], "image_id": "python-3.12-old", "python": "3.12.3"},
    ]
    fake.limits["compute"]["gpu_types"] = ["nvidia-l4"]
    listing = client.get("/api/environment/images", headers=auth_headers(tokens.admin))
    assert listing.status_code == 200, listing.get_json()
    body = listing.get_json()
    assert [(v["version"], v["python"], v["default"]) for v in body["python_versions"]] == [
        ("3.12", "3.12.16", True),
        ("3.13", "3.13.18", False),
    ]
    assert body["gpu_types"] == ["nvidia-l4"]
    assert [p["id"] for p in body["profiles"]] == ["cpu-compact", "cpu-standard"]


def test_a_gpu_stage_keeps_its_cpu_profile_and_names_the_gpu(
    client, fake, queued, gpu_workers, sample_challenge, stage, task, tokens, auth_headers
):
    gpu_workers.add("nvidia-l4")
    admin = auth_headers(tokens.admin)
    fake.limits["compute"]["gpu_types"] = ["nvidia-l4"]
    saved = _set_workspace(client, admin, sample_challenge, gpu_type="nvidia-l4")
    assert saved.status_code == 200, saved.get_json()
    env = Environment.query.filter_by(stage_id=stage.id).one()
    assert (env.profile_id, env.gpu_type, env.compute_kind) == ("cpu-compact", "nvidia-l4", "GPU")
    body = _get(client, admin, sample_challenge, stage).get_json()
    assert (body["gpu_type"], body["compute_kind"]) == ("nvidia-l4", "GPU")


def test_only_gpus_a_live_worker_has_are_offered(
    client, fake, queued, gpu_workers, sample_challenge, stage, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    fake.limits["compute"]["gpu_types"] = ["nvidia-l4", "nvidia-h100"]
    gpu_workers.update({"nvidia-l4", "nvidia-t4"})
    listing = client.get("/api/environment/images", headers=admin).get_json()
    assert listing["gpu_types"] == ["nvidia-l4"]
    refused = _set_workspace(client, admin, sample_challenge, gpu_type="nvidia-h100")
    assert refused.status_code == 422
    body = refused.get_json()
    assert (body["code"], body["field"]) == ("ERR_GPU_TYPE_NO_WORKER", "workspace.gpu_type")
    assert Environment.query.filter_by(stage_id=stage.id).one_or_none() is None


def test_without_notebook_workers_every_offered_gpu_serves_the_workspaces(
    client, fake, monkeypatch, gpu_workers, tokens, auth_headers
):
    monkeypatch.setattr(environment_service, "notebook_runs_available", lambda: False)
    fake.limits["compute"]["gpu_types"] = ["nvidia-l4"]
    listing = client.get("/api/environment/images", headers=auth_headers(tokens.admin))
    assert listing.get_json()["gpu_types"] == ["nvidia-l4"]


def test_created_competition_takes_the_setting(client, fake, queued, tokens, auth_headers):
    response = client.post(
        "/api/challenges",
        json={
            "title": "With workspaces",
            "start_time": (utcnow() + timedelta(days=1)).isoformat(),
            "end_time": (utcnow() + timedelta(days=2)).isoformat(),
            "workspace": {**WORKSPACE, "workspace_gib": 15},
        },
        headers=auth_headers(tokens.admin),
    )
    assert response.status_code == 201, response.get_json()
    assert response.get_json()["workspace"]["workspace_gib"] == 15
    env = Environment.query.one()
    assert str(env.challenge_id) == response.get_json()["id"]
    assert env.workspace_gib == 15
    invalid = client.post(
        "/api/challenges",
        json={
            "title": "Refused",
            "start_time": (utcnow() + timedelta(days=1)).isoformat(),
            "end_time": (utcnow() + timedelta(days=2)).isoformat(),
            "workspace": {**WORKSPACE, "python_version": "3.9"},
        },
        headers=auth_headers(tokens.admin),
    )
    assert invalid.get_json()["code"] == "ERR_INVALID_PYTHON_VERSION"
    assert Challenge.query.filter_by(title="Refused").count() == 0


def test_disk_is_the_work_space_plus_the_task_data(
    client,
    fake,
    queued,
    monkeypatch,
    db_session,
    sample_challenge,
    stage,
    task,
    tokens,
    auth_headers,
):
    admin = auth_headers(tokens.admin)
    monkeypatch.setattr(environment_package, "GIB", 4)
    assert _set_workspace(client, admin, sample_challenge, workspace_gib=12).status_code == 200
    env = Environment.query.filter_by(stage_id=stage.id).one()
    data = environment_package.data_gib(environment_package.package_plan([task]))
    assert data > 1
    body = _get(client, admin, sample_challenge, stage).get_json()
    assert (body["workspace_gib"], body["data_gib"], body["disk_gib"]) == (12, data, 12 + data)
    with open(f"{Config.UPLOAD_FOLDER}/task_{task.id}/2_extra.csv", "wb") as handle:
        handle.write(b"x" * 64)
    files = json.loads(task.files)
    files.append({"filename": "extra.csv", "saved_name": "2_extra.csv", "size_bytes": 64})
    task.files = json.dumps(files)
    db_session.commit()
    body = _get(client, admin, sample_challenge, stage).get_json()
    assert body["data_gib"] == data + 16
    assert body["disk_gib"] == 12 + data + 16
    assert environment_service.sync_environment(env.id) == "ok"
    # nanoColab adds the package to the work space itself
    assert fake.events[f"stage-{stage.id}"]["profile"]["disk_gib"] == 12


def test_phase_follows_publish_and_the_stage_window(
    client, fake, queued, db_session, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    assert _get(client, admin, sample_challenge, stage).get_json()["phase"] == "off"
    stage.start_time = utcnow() + timedelta(minutes=10)
    db_session.commit()
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    body = _get(client, admin, sample_challenge, stage).get_json()
    assert (body["phase"], body["auto_publish_at"]) == ("unpublished", None)
    # An unpublished stage whose start has passed is overdue, not "opens" at a past time
    stage.start_time = utcnow() - timedelta(minutes=10)
    db_session.commit()
    assert _get(client, admin, sample_challenge, stage).get_json()["phase"] == "overdue"
    assert _publish(client, admin, sample_challenge, env_id).status_code == 200
    assert _get(client, admin, sample_challenge, stage).get_json()["phase"] == "open"
    stage.start_time = utcnow() + timedelta(minutes=10)
    db_session.commit()
    assert _get(client, admin, sample_challenge, stage).get_json()["phase"] == "published"
    # A published event keeps the close it was sent
    db_session.get(Environment, env_id).closes_at = utcnow() - timedelta(hours=2)
    db_session.commit()
    assert _get(client, admin, sample_challenge, stage).get_json()["phase"] == "ended"


def test_auto_publish_time_and_lead_come_from_the_config(
    client,
    fake,
    queued,
    monkeypatch,
    db_session,
    sample_challenge,
    stage,
    task,
    tokens,
    auth_headers,
):
    admin = auth_headers(tokens.admin)
    monkeypatch.setattr(Config, "NANOCOLAB_AUTO_PUBLISH_LEAD_HOURS", 6)
    stage.start_time = utcnow() + timedelta(hours=8)
    stage.end_time = utcnow() + timedelta(hours=10)
    db_session.commit()
    listing = client.get("/api/environment/images", headers=admin).get_json()
    assert listing["auto_publish_lead_hours"] == 6
    body = _save(client, admin, sample_challenge, stage, auto_publish=True).get_json()
    assert body["phase"] == "unpublished"
    assert _naive_utc(body["auto_publish_at"]) == stage.start_time - timedelta(hours=6)


def test_auto_publish_time_is_gone_once_due_and_after_publish(
    client,
    fake,
    queued,
    monkeypatch,
    db_session,
    sample_challenge,
    stage,
    task,
    tokens,
    auth_headers,
):
    admin = auth_headers(tokens.admin)
    monkeypatch.setattr(Config, "NANOCOLAB_AUTO_PUBLISH_LEAD_HOURS", 1)
    stage.start_time = utcnow() + timedelta(minutes=30)
    db_session.commit()
    body = _save(client, admin, sample_challenge, stage, auto_publish=True).get_json()
    # Due but not yet done: no past time, still unpublished
    assert (body["phase"], body["auto_publish"], body["auto_publish_at"]) == (
        "unpublished",
        True,
        None,
    )
    env = Environment.query.filter_by(stage_id=stage.id).one()
    assert environment_service.auto_publish_due(env, environment_service.owner_of(env), utcnow())
    environment_service.sync_environment(body["id"])
    body = _get(client, admin, sample_challenge, stage).get_json()
    assert (body["phase"], body["auto_publish_at"]) == ("published", None)
    assert body["published_at"] is not None


def test_phase_and_auto_publish_for_a_competition_without_stages(
    client, fake, queued, monkeypatch, db_session, sample_challenge, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    monkeypatch.setattr(Config, "NANOCOLAB_AUTO_PUBLISH_LEAD_HOURS", 2)
    _task(db_session, sample_challenge, None)
    sample_challenge.start_time = utcnow() + timedelta(hours=5)
    sample_challenge.end_time = utcnow() + timedelta(hours=9)
    db_session.commit()
    body = _save(client, admin, sample_challenge, None, auto_publish=True).get_json()
    assert (body["stage_id"], body["phase"]) == (None, "unpublished")
    assert _naive_utc(body["auto_publish_at"]) == sample_challenge.start_time - timedelta(hours=2)
    sample_challenge.start_time = utcnow() - timedelta(minutes=5)
    db_session.commit()
    body = _get(client, admin, sample_challenge, None).get_json()
    assert (body["phase"], body["auto_publish_at"]) == ("overdue", None)


def test_student_sees_an_overdue_workspace_without_a_time(
    client, fake, queued, db_session, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    student = auth_headers(tokens.competitor)
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    body = client.get(f"/api/tasks/{task.id}/environment", headers=student).get_json()
    assert (body["status"], body["overdue"]) == ("not_open", True)
    _publish(client, admin, sample_challenge, env_id)
    body = client.get(f"/api/tasks/{task.id}/environment", headers=student).get_json()
    assert body["overdue"] is False


def test_setting_locked_is_sent_once_every_stage_is_published(
    client, fake, queued, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    assert _environments(client, admin, sample_challenge).get_json()["setting_locked"] is False
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    assert _environments(client, admin, sample_challenge).get_json()["setting_locked"] is False
    _publish(client, admin, sample_challenge, env_id)
    assert _environments(client, admin, sample_challenge).get_json()["setting_locked"] is True
    refused = _set_workspace(client, admin, sample_challenge, workspace_gib=20)
    assert refused.get_json()["code"] == "ERR_ENVIRONMENT_LOCKED"


def test_jury_reads_but_cannot_write(
    client, fake, queued, sample_challenge, stage, task, tokens, auth_headers, jury_token
):
    jury = auth_headers(jury_token)
    assert _environments(client, jury, sample_challenge).status_code == 200
    assert _set_workspace(client, jury, sample_challenge).status_code == 403
    assert client.get("/api/environment/images", headers=jury).status_code == 403
    env_id = _ready_environment(client, auth_headers(tokens.admin), sample_challenge, stage)
    assert _publish(client, jury, sample_challenge, env_id).status_code == 403
    extension = client.post(
        f"/api/challenges/{sample_challenge.id}/extension",
        json={"end_time": "2099-01-01T00:00:00", "reason": "network outage at venue"},
        headers=jury,
    )
    assert extension.status_code == 403
    listing = client.get(
        f"/api/challenges/{sample_challenge.id}/environments/{env_id}/workspaces", headers=jury
    )
    assert listing.status_code == 200


def test_a_competition_with_stages_has_no_environment_of_its_own(
    client, fake, queued, sample_challenge, stage, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    assert _set_workspace(client, admin, sample_challenge).status_code == 200
    rows = _environments(client, admin, sample_challenge).get_json()["environments"]
    assert [row["stage_id"] for row in rows] == [str(stage.id)]
    assert Environment.query.filter_by(challenge_id=sample_challenge.id).count() == 0


def test_overlapping_stages_are_refused_while_workspaces_are_on(
    client, fake, queued, db_session, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    assert _set_workspace(client, admin, sample_challenge).status_code == 200
    created = client.post(
        f"/api/challenges/{sample_challenge.id}/stages",
        json={
            "title": "Round 2",
            "start_time": stage.end_time.isoformat(),
            "end_time": (stage.end_time + timedelta(minutes=50)).isoformat(),
        },
        headers=admin,
    )
    assert created.status_code == 409
    assert created.get_json()["code"] == "ERR_ENVIRONMENT_OVERLAP"
    assert created.get_json()["stages"] == "Round 2, Round 1"
    assert _set_workspace(client, admin, sample_challenge, enabled=False).status_code == 200
    second = Stage(
        title="Round 2",
        challenge_id=sample_challenge.id,
        stage_number=2,
        start_time=stage.end_time,
        end_time=stage.end_time + timedelta(minutes=50),
    )
    db_session.add(second)
    db_session.commit()
    response = _set_workspace(client, admin, sample_challenge)
    assert response.status_code == 409
    assert response.get_json()["code"] == "ERR_ENVIRONMENT_OVERLAP"


# ── Sync and status ──


def test_sync_uploads_the_package_and_puts_the_event_with_grace(
    client,
    fake,
    queued,
    db_session,
    sample_challenge,
    stage,
    task,
    sample_competitor,
    tokens,
    auth_headers,
):
    env_id = _ready_environment(client, auth_headers(tokens.admin), sample_challenge, stage)
    env = db_session.get(Environment, env_id)
    assert env.package_state == "READY"
    payload = fake.events[f"stage-{stage.id}"]
    ends_at = datetime.fromisoformat(payload["ends_at"]).replace(tzinfo=None)
    assert ends_at == stage.end_time + timedelta(seconds=Config.DEADLINE_GRACE_PERIOD_SECONDS)
    assert payload["published"] is False
    assert payload["max_attendance"] == 2 + 2
    assert payload["export_paths"] == ["image-classification/.submission/solution.ipynb"]
    assert (payload["actor"], payload["actor_role"]) == ("lavbench:job:sync", "SYSTEM")
    names = sorted(_zip_names(fake.uploads[env.asset_version]))
    assert names == ["image-classification/solution.ipynb", "image-classification/train.csv"]
    status = _get(client, auth_headers(tokens.admin), sample_challenge, stage)
    assert status.get_json()["status"]["state"] == "ready"
    assert environment_service.sync_environment(env_id) == "ok"
    assert len(fake.uploads) == 1


def test_upload_progress_signals_each_ten_percent_step(
    monkeypatch, db_session, sample_challenge, stage
):
    env = Environment(stage_id=stage.id, enabled=True)
    db_session.add(env)
    db_session.commit()
    signals = []
    monkeypatch.setattr(environment_service, "publish_environment_update", signals.append)
    report = environment_service._upload_progress(env, 1000, sample_challenge.id)
    for sent in (50, 100, 150, 250, 300, 1000):
        report(sent)
    assert signals == [sample_challenge.id] * 3
    assert db_session.get(Environment, env.id).package_progress == 99


def test_package_problem_is_shown_with_its_code(
    client, fake, queued, db_session, sample_challenge, stage, tokens, auth_headers
):
    empty = Task(challenge_id=sample_challenge.id, stage_id=stage.id, title="Empty", files="[]")
    db_session.add(empty)
    db_session.commit()
    response = _save(client, auth_headers(tokens.admin), sample_challenge, stage)
    env_id = response.get_json()["id"]
    assert environment_service.sync_environment(env_id) == "problem"
    status = _get(client, auth_headers(tokens.admin), sample_challenge, stage)
    assert status.get_json()["status"]["code"] == "ERR_ENVIRONMENT_PACKAGE_EMPTY"
    published = _publish(client, auth_headers(tokens.admin), sample_challenge, env_id)
    assert published.status_code == 422
    assert published.get_json()["code"] == "ERR_ENVIRONMENT_PACKAGE_EMPTY"
    sync_audit = AuditLog.query.filter_by(action_type="sync").one()
    assert sync_audit.details["code"] == "ERR_ENVIRONMENT_PACKAGE_EMPTY"


def test_rejected_package_shows_nanocolab_message(
    client, fake, queued, sample_challenge, stage, task, tokens, auth_headers
):
    fake.complete_state = "FAILED"
    fake.complete_error = "ZIP contains hidden, reserved or unsafe paths."
    response = _save(client, auth_headers(tokens.admin), sample_challenge, stage)
    environment_service.sync_environment(response.get_json()["id"])
    status = _get(client, auth_headers(tokens.admin), sample_challenge, stage)
    body = status.get_json()["status"]
    assert body["code"] == "ERR_ENVIRONMENT_PACKAGE_FAILED"
    assert body["message"] == "ZIP contains hidden, reserved or unsafe paths."


def test_preparing_alerts_after_the_threshold(
    client, fake, queued, monkeypatch, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    fake.readiness = {"status": "PREPARING", "message": "Pulling", "retry_after_seconds": 10}
    assert _publish(client, admin, sample_challenge, env_id).status_code == 200
    environment_service.sync_environment(env_id)
    status = _get(client, admin, sample_challenge, stage).get_json()["status"]
    assert status["state"] == "preparing"
    assert status["alert"] is False
    monkeypatch.setattr(Config, "NANOCOLAB_PREPARING_ALERT_MINUTES", -1)
    status = _get(client, admin, sample_challenge, stage).get_json()["status"]
    assert status["alert"] is True
    monkeypatch.setattr(Config, "NANOCOLAB_STATUS_STALE_SECONDS", -1)
    status = _get(client, admin, sample_challenge, stage).get_json()["status"]
    assert status["state"] == "unknown"


def test_sync_failure_carries_nanocolab_message(
    client, fake, queued, sample_challenge, stage, task, tokens, auth_headers, jury_token
):
    fake.fail(
        "PUT",
        "/v1/events/{external_id}",
        "ASSET_OWNED_BY_OTHER_CLIENT",
        detail="This task package belongs to another owner",
    )
    response = _save(client, auth_headers(tokens.admin), sample_challenge, stage)
    assert environment_service.sync_environment(response.get_json()["id"]) == "problem"
    status = _get(client, auth_headers(tokens.admin), sample_challenge, stage)
    body = status.get_json()["status"]
    assert body["code"] == "ERR_ENVIRONMENT_SYNC_FAILED"
    assert body["message"] == "This task package belongs to another owner"
    jury = _get(client, auth_headers(jury_token), sample_challenge, stage)
    assert jury.get_json()["status"]["code"] == "ERR_ENVIRONMENT_SYNC_FAILED"
    assert jury.get_json()["status"]["message"] is None


def test_sync_records_the_last_nanocolab_contact(
    client, fake, queued, sample_challenge, stage, task, tokens, auth_headers, redis_flush
):
    from utils.cache_utils import get_coordination_client

    r = get_coordination_client()
    if r is None:
        pytest.skip("Redis unavailable")
    r.delete(environment_service.NANOCOLAB_CONTACT_KEY)
    env_id = _ready_environment(client, auth_headers(tokens.admin), sample_challenge, stage)
    contact = r.hgetall(environment_service.NANOCOLAB_CONTACT_KEY)
    assert set(contact) == {b"ok_at"}
    assert 0 < r.ttl(environment_service.NANOCOLAB_CONTACT_KEY) <= 86400

    fake.fail("PUT", "/v1/events/{external_id}", status=503)
    environment_service.sync_environment(env_id)
    contact = r.hgetall(environment_service.NANOCOLAB_CONTACT_KEY)
    assert {b"ok_at", b"unavailable_at", b"unavailable_error"} <= set(contact)


def test_sync_task_has_room_for_a_large_upload():
    from tasks import sync_environment

    assert sync_environment.soft_time_limit > Config.CELERY_TASK_SOFT_TIME_LIMIT
    assert sync_environment.time_limit < environment_service.SYNC_LOCK_TTL


def test_beat_skips_environments_past_their_end_and_grace(
    db_session, sample_challenge, stage, sample_future_challenge, archived_challenge
):
    grace = timedelta(seconds=Config.DEADLINE_GRACE_PERIOD_SECONDS)
    in_grace, ended = (
        Stage(
            title=title,
            challenge_id=sample_challenge.id,
            stage_number=number,
            start_time=utcnow() - timedelta(hours=1),
            end_time=utcnow() - age,
        )
        for title, number, age in (("In grace", 2, grace / 2), ("Ended", 3, grace * 2))
    )
    building = Stage(
        title="Ended, still building",
        challenge_id=sample_challenge.id,
        stage_number=4,
        start_time=utcnow() - timedelta(hours=1),
        end_time=utcnow() - grace * 2,
    )
    db_session.add_all([in_grace, ended, building])
    db_session.flush()
    envs = {
        "current": Environment(stage_id=stage.id, enabled=True),
        "in_grace": Environment(stage_id=in_grace.id, enabled=True),
        "ended": Environment(stage_id=ended.id, enabled=True),
        "ended_building": Environment(stage_id=building.id, enabled=True, build_state="WAITING"),
        "future_competition": Environment(challenge_id=sample_future_challenge.id, enabled=True),
        "ended_competition": Environment(challenge_id=archived_challenge.id, enabled=True),
    }
    db_session.add_all(envs.values())
    db_session.commit()
    expected = {
        str(envs[key].id) for key in ("current", "in_grace", "future_competition", "ended_building")
    }
    assert set(environment_service.enabled_environment_ids()) == expected


def test_an_ended_stage_still_builds_its_image_but_sends_no_event(
    client,
    fake,
    queued,
    monkeypatch,
    db_session,
    sample_challenge,
    stage,
    task,
    tokens,
    auth_headers,
):
    monkeypatch.setattr("services.baseline_service.schedule_baseline", lambda *a: None)
    admin = auth_headers(tokens.admin)
    fake.build_state = "BUILDING"
    env_id = _save(client, admin, sample_challenge, stage).get_json()["id"]
    grace = timedelta(seconds=Config.DEADLINE_GRACE_PERIOD_SECONDS)
    stage.start_time = utcnow() - timedelta(hours=2)
    stage.end_time = utcnow() - grace * 2
    db_session.commit()
    assert environment_service.sync_environment(env_id) == "ok"
    env = db.session.get(Environment, env_id)
    fake.set_build(env.image_id, "READY")
    assert environment_service.sync_environment(env_id) == "ok"
    assert db.session.get(Environment, env_id).build_state == "READY"
    assert f"stage-{stage.id}" not in fake.events
    # Once built, there is nothing left to do for an ended stage
    assert environment_service.sync_environment(env_id) == "ended"


# ── Image drift ──

OTHER_DIGEST = "registry.test/nanocolab/environments@sha256:" + "f" * 64


@pytest.mark.parametrize("lost", ["image", "digest"])
def test_a_draft_whose_image_nanocolab_lost_or_changed_builds_again(
    lost, client, fake, queued, monkeypatch, sample_challenge, stage, task, tokens, auth_headers
):
    monkeypatch.setattr("services.baseline_service.schedule_baseline", lambda *a: None)
    env_id = _ready_environment(client, auth_headers(tokens.admin), sample_challenge, stage)
    image_id = db.session.get(Environment, env_id).image_id
    if lost == "image":
        fake.images.remove(fake.image(image_id))
    else:
        fake.image(image_id)["digest"] = OTHER_DIGEST
    assert environment_service.sync_environment(env_id) == "problem"
    env = db.session.get(Environment, env_id)
    assert (env.build_state, env.image_id, env.image_digest) == ("WAITING", "", None)
    assert env.sync_error
    assert AuditLog.query.filter_by(action_type="sync").one().details["message"] == env.sync_error
    assert environment_service.sync_environment(env_id) == "ok"
    env = db.session.get(Environment, env_id)
    assert (env.build_state, env.image_id) == ("READY", image_id)
    assert env.event_digest == env.image_digest == fake.image(image_id)["digest"]


def test_publishing_a_draft_whose_image_nanocolab_lost_builds_it_again(
    client, fake, queued, monkeypatch, sample_challenge, stage, task, tokens, auth_headers
):
    monkeypatch.setattr("services.baseline_service.schedule_baseline", lambda *a: None)
    admin = auth_headers(tokens.admin)
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    fake.images.remove(fake.image(db.session.get(Environment, env_id).image_id))
    response = _publish(client, admin, sample_challenge, env_id)
    assert (response.status_code, response.get_json()["code"]) == (
        409,
        "ERR_ENVIRONMENT_NOT_READY",
    )
    env = db.session.get(Environment, env_id)
    assert (env.published_at, env.build_state, env.image_id) == (None, "WAITING", "")
    assert queued[-1] == env.id


@pytest.mark.real_execution_environment
def test_a_published_digest_mismatch_is_a_problem_that_stops_runs_until_it_matches(
    client, fake, queued, monkeypatch, sample_challenge, stage, task, tokens, auth_headers
):
    from services.notebook_mode import execution_environment
    from services.task_data import readiness_problems

    monkeypatch.setattr("services.notebook_mode.notebook_runs_available", lambda: True)
    admin = auth_headers(tokens.admin)
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    assert _publish(client, admin, sample_challenge, env_id).status_code == 200
    image = fake.image(db.session.get(Environment, env_id).image_id)
    built = image["digest"]
    image["digest"] = OTHER_DIGEST
    assert environment_service.sync_environment(env_id) == "problem"
    env = db.session.get(Environment, env_id)
    # A published environment keeps its image; nothing builds behind the workspaces
    assert (env.build_state, env.image_digest, env.event_digest) == ("READY", built, OTHER_DIGEST)
    status = _get(client, admin, sample_challenge, stage).get_json()["status"]
    assert (status["state"], status["code"]) == ("problem", "ERR_ENVIRONMENT_DIGEST_MISMATCH")
    assert readiness_problems(task) == ["ERR_ENVIRONMENT_NOT_READY"]
    refused = execution_environment(task)
    assert refused[0].get_json()["code"] == "ERR_ENVIRONMENT_NOT_READY"
    audit = AuditLog.query.filter_by(action_type="sync").one()
    assert audit.details["code"] == "ERR_ENVIRONMENT_DIGEST_MISMATCH"
    image["digest"] = built
    assert environment_service.sync_environment(env_id) == "ok"
    assert readiness_problems(task) == []
    status = _get(client, admin, sample_challenge, stage).get_json()["status"]
    assert status["state"] == "ready"


def test_a_published_environment_whose_image_nanocolab_lost_is_not_rebuilt(
    client, fake, queued, monkeypatch, sample_challenge, stage, task, tokens, auth_headers
):
    monkeypatch.setattr("services.baseline_service.schedule_baseline", lambda *a: None)
    admin = auth_headers(tokens.admin)
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    assert _publish(client, admin, sample_challenge, env_id).status_code == 200
    built = db.session.get(Environment, env_id).image_digest
    fake.images.remove(fake.image(db.session.get(Environment, env_id).image_id))
    assert environment_service.sync_environment(env_id) == "problem"
    env = db.session.get(Environment, env_id)
    assert (env.build_state, env.image_digest) == ("READY", built)
    assert env.sync_error == "Unknown workspace image"
    status = _get(client, admin, sample_challenge, stage).get_json()["status"]
    assert status["code"] == "ERR_ENVIRONMENT_SYNC_FAILED"


# ── Publish ──


def test_publish_sends_published_and_freezes_attendance(
    client,
    fake,
    queued,
    db_session,
    create_user,
    sample_challenge,
    stage,
    task,
    sample_competitor,
    tokens,
    auth_headers,
):
    admin = auth_headers(tokens.admin)
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    response = _publish(client, admin, sample_challenge, env_id)
    assert response.status_code == 200
    assert response.get_json()["published_at"]
    assert fake.events[f"stage-{stage.id}"]["published"] is True
    assert AuditLog.query.filter_by(action_type="publish").count() == 1
    create_user(username="late_comer", challenge_id=sample_challenge.id)
    db_session.commit()
    assert environment_service.sync_environment(env_id) == "ok"
    # Attendance grows with registrations after publish, and each raise is audited
    assert fake.events[f"stage-{stage.id}"]["max_attendance"] == 3 + 2
    raised = AuditLog.query.filter_by(action_type="attendance_raised").one()
    assert (raised.admin_id, raised.details) == (None, {"old": 4, "new": 5})
    User.query.filter_by(username="late_comer").delete()
    db_session.commit()
    assert environment_service.sync_environment(env_id) == "ok"
    assert fake.events[f"stage-{stage.id}"]["max_attendance"] == 3 + 2


def _roster_calls(fake):
    return [r for r in fake.requests if r[:2] == ("POST", "/v1/events/{external_id}/workspaces")]


def test_roster_creates_contest_workspaces_within_the_lead_time(
    client,
    fake,
    queued,
    db_session,
    create_user,
    sample_challenge,
    stage,
    task,
    sample_competitor,
    tokens,
    auth_headers,
):
    admin = auth_headers(tokens.admin)
    stage.start_time = utcnow() + timedelta(hours=2)
    stage.end_time = utcnow() + timedelta(hours=4)
    db_session.commit()
    fake.limits["roster"]["users_per_request_max"] = 1
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    assert _roster_calls(fake) == []
    assert _publish(client, admin, sample_challenge, env_id).status_code == 200
    delete_cached(nanocolab_limits.LIMITS_KEY)
    nanocolab_limits.refresh_limits()
    assert environment_service.sync_environment(env_id) == "ok"
    students = User.query.filter_by(role="competitor", challenge_id=sample_challenge.id).count()
    calls = _roster_calls(fake)
    assert len(calls) == students == len(fake.workspaces)
    assert {(body["actor"], body["actor_role"]) for *_, body in calls} == {
        ("lavbench:job:sync_roster", "SYSTEM")
    }
    synced = AuditLog.query.filter_by(action_type="roster_sync").one()
    assert synced.details == {
        "users": students,
        "used": students,
        "max": fake.events[f"stage-{stage.id}"]["max_attendance"],
        "disks": {"PENDING": students},
    }
    # Unchanged, it waits ten minutes; a new student goes out at the next sync
    fake.requests.clear()
    assert environment_service.sync_environment(env_id) == "ok"
    assert _roster_calls(fake) == []
    create_user(username="late_comer", challenge_id=sample_challenge.id)
    db_session.commit()
    assert environment_service.sync_environment(env_id) == "ok"
    assert len(_roster_calls(fake)) == students + 1
    assert len(fake.workspaces) == students + 1
    assert AuditLog.query.filter_by(action_type="roster_sync").count() == 2
    key = f"nanocolab:roster:{env_id}"
    set_cached(key, {**get_cached(key), "sent_at": 0})
    fake.requests.clear()
    assert environment_service.sync_environment(env_id) == "ok"
    assert len(_roster_calls(fake)) == students + 1
    assert AuditLog.query.filter_by(action_type="roster_sync").count() == 2


@pytest.mark.parametrize("case", ["started", "turned_off", "unpublished"])
def test_roster_is_only_for_published_contests_before_the_start(
    client,
    fake,
    queued,
    db_session,
    monkeypatch,
    sample_challenge,
    stage,
    task,
    sample_competitor,
    tokens,
    auth_headers,
    case,
):
    admin = auth_headers(tokens.admin)
    if case != "started":
        stage.start_time = utcnow() + timedelta(hours=2)
        stage.end_time = utcnow() + timedelta(hours=4)
    db_session.commit()
    if case == "turned_off":
        monkeypatch.setattr(Config, "NANOCOLAB_ROSTER_LEAD_HOURS", 0)
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    if case != "unpublished":
        assert _publish(client, admin, sample_challenge, env_id).status_code == 200
    assert environment_service.sync_environment(env_id) == "ok"
    assert _roster_calls(fake) == []
    assert fake.workspaces == {}


def test_events_never_stop_idle_servers_and_list_without_limits(
    client, fake, queued, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    assert env_id
    assert fake.events[f"stage-{stage.id}"]["idle_shutdown_seconds"] is None
    # Without nanoColab's limits the attendance is unknown, and the list still shows
    delete_cached(nanocolab_limits.LIMITS_KEY)
    fake.fail("GET", "/v1/limits", status=503)
    shown = client.get(f"/api/challenges/{sample_challenge.id}/environments", headers=admin)
    assert shown.status_code == 200
    assert [row["max_attendance"] for row in shown.get_json()["environments"]] == [None]


def test_publish_waits_for_the_package(
    client, fake, queued, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    env_id = _save(client, admin, sample_challenge, stage).get_json()["id"]
    response = _publish(client, admin, sample_challenge, env_id)
    assert response.status_code == 503
    assert response.get_json()["code"] == "ERR_ENVIRONMENT_PREPARING"
    assert response.headers["Retry-After"]


def test_publish_waits_when_a_public_file_changed_since_the_sync(
    client, fake, queued, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    old_asset = Environment.query.filter_by(stage_id=stage.id).one().asset_version
    with open(f"{Config.UPLOAD_FOLDER}/task_{task.id}/0_train.csv", "wb") as handle:
        handle.write(b"id,x\n1,2\n3,4\n")
    event_puts = fake.calls.count(("PUT", "/v1/events/{external_id}"))
    queued.clear()
    response = _publish(client, admin, sample_challenge, env_id)
    assert response.status_code == 503
    assert response.get_json()["code"] == "ERR_ENVIRONMENT_PREPARING"
    assert queued == [env_id]
    assert fake.calls.count(("PUT", "/v1/events/{external_id}")) == event_puts
    assert fake.events[f"stage-{stage.id}"]["published"] is False
    assert environment_service.sync_environment(env_id) == "ok"
    assert _publish(client, admin, sample_challenge, env_id).status_code == 200
    event = fake.events[f"stage-{stage.id}"]
    assert event["published"] is True
    assert event["asset_version"] not in (None, old_asset)


def test_more_than_sixteen_tasks_cannot_be_published(
    client, fake, queued, db_session, sample_challenge, stage, task, tokens, auth_headers
):
    for index in range(16):
        _task(db_session, sample_challenge, stage, title=f"Extra {index}")
    admin = auth_headers(tokens.admin)
    env_id = _save(client, admin, sample_challenge, stage).get_json()["id"]
    assert environment_service.sync_environment(env_id) == "problem"
    response = _publish(client, admin, sample_challenge, env_id)
    body = response.get_json()
    assert response.status_code == 409
    assert body["code"] == "ERR_ENVIRONMENT_TOO_MANY_TASKS"
    assert body["limit"] == "16"
    assert "16" in body["error"]
    status = _get(client, admin, sample_challenge, stage).get_json()["status"]
    assert status["code"] == "ERR_ENVIRONMENT_TOO_MANY_TASKS"
    assert status["limit"] == "16"


def test_publish_reports_an_unbuildable_package_at_once(
    client, fake, queued, db_session, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    for index in range(16):
        _task(db_session, sample_challenge, stage, title=f"Extra {index}")
    response = _publish(client, admin, sample_challenge, env_id)
    assert response.status_code == 409
    assert response.get_json()["code"] == "ERR_ENVIRONMENT_TOO_MANY_TASKS"
    assert fake.events[f"stage-{stage.id}"]["published"] is False


def test_auto_publish_inside_the_lead_time(
    client, fake, queued, sample_challenge, stage, task, tokens, auth_headers
):
    response = _save(client, auth_headers(tokens.admin), sample_challenge, stage, auto_publish=True)
    environment_service.sync_environment(response.get_json()["id"])
    env = Environment.query.filter_by(stage_id=stage.id).one()
    assert env.published_at is not None
    assert fake.events[f"stage-{stage.id}"]["published"] is True
    entry = AuditLog.query.filter_by(action_type="publish").one()
    assert entry.admin_id is None


def test_published_environment_locks_settings_stage_times_and_files(
    client, db_session, fake, queued, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    _not_started(db_session, stage)
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    _publish(client, admin, sample_challenge, env_id)

    assert _get(client, admin, sample_challenge, stage).get_json()["locked"] is True
    changed = _set_workspace(client, admin, sample_challenge, profile_id="cpu-standard")
    assert changed.status_code == 409
    assert (changed.get_json()["code"], changed.get_json()["field"]) == (
        "ERR_ENVIRONMENT_FROZEN",
        "workspace.profile_id",
    )
    resized = _set_workspace(client, admin, sample_challenge, workspace_gib=30)
    assert resized.get_json()["code"] == "ERR_ENVIRONMENT_LOCKED"
    assert _set_workspace(client, admin, sample_challenge).status_code == 200
    moved = client.put(
        f"/api/challenges/{sample_challenge.id}/stages/{stage.id}",
        json={"end_time": (stage.end_time + timedelta(minutes=5)).isoformat()},
        headers=admin,
    )
    assert moved.status_code == 409
    assert moved.get_json()["code"] == "ERR_TIMES_LOCKED"
    # A form that rounds the stored times to minutes would move the window
    rounded = client.put(
        f"/api/challenges/{sample_challenge.id}/stages/{stage.id}",
        json={"title": "Round 1", "end_time": stage.end_time.strftime("%Y-%m-%dT%H:%M")},
        headers=admin,
    )
    assert stage.end_time.second or stage.end_time.microsecond
    assert rounded.get_json()["code"] == "ERR_TIMES_LOCKED"
    retitled = client.put(
        f"/api/challenges/{sample_challenge.id}/stages/{stage.id}",
        json={"title": "Round 1 (final)"},
        headers=admin,
    )
    assert retitled.status_code == 200
    raw = {**admin, "Content-Type": "application/octet-stream"}
    labels = client.put(
        f"/api/tasks/{task.id}/files/labels.parquet",
        query_string={"visibility": "hidden", "reason": "Fix"},
        data=b"PAR1",
        headers=raw,
    )
    assert labels.get_json().get("code") != "ERR_TASK_FILES_LOCKED"
    deleted = client.delete(
        f"/api/challenges/{sample_challenge.id}/stages/{stage.id}", headers=admin
    )
    assert deleted.get_json()["code"] == "ERR_STAGE_LOCKED"
    upload = client.put(f"/api/tasks/{task.id}/files/extra.csv", data=b"x", headers=raw)
    assert upload.status_code == 409
    assert upload.get_json()["code"] == "ERR_TASK_FILES_LOCKED"
    rename = client.put(
        f"/api/tasks/{task.id}",
        data={"folder_name": "other-name"},
        headers=admin,
        content_type="multipart/form-data",
    )
    assert rename.get_json()["code"] == "ERR_ENVIRONMENT_LOCKED"
    assert client.delete(f"/api/tasks/{task.id}", headers=admin).status_code == 409
    created = client.post(
        f"/api/challenges/{sample_challenge.id}/tasks",
        data={
            "title": "New",
            "stage_id": str(stage.id),
            "baseline_notebook": (io.BytesIO(NOTEBOOK), "b.ipynb"),
        },
        headers=admin,
        content_type="multipart/form-data",
    )
    assert created.get_json()["code"] == "ERR_TASK_FILES_LOCKED"
    deleted_challenge = client.delete(f"/api/challenges/{sample_challenge.id}", headers=admin)
    assert deleted_challenge.status_code == 409


# ── Extension ──


def test_extension_needs_a_reason_and_sends_it(
    client, fake, queued, db_session, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    _publish(client, admin, sample_challenge, env_id)
    url = f"/api/challenges/{sample_challenge.id}/stages/{stage.id}/extension"
    new_end = (stage.end_time + timedelta(minutes=15)).isoformat()
    short = client.post(url, json={"end_time": new_end, "reason": "x"}, headers=admin)
    assert short.status_code == 422
    assert short.get_json()["code"] == "ERR_REASON_REQUIRED"
    earlier = (stage.end_time - timedelta(minutes=5)).isoformat()
    refused = client.post(url, json={"end_time": earlier, "reason": "power cut"}, headers=admin)
    assert refused.get_json()["code"] == "ERR_INVALID_DATE_RANGE"
    response = client.post(
        url, json={"end_time": new_end, "reason": "power cut in room 2"}, headers=admin
    )
    assert response.status_code == 200, response.get_json()
    event = fake.events[f"stage-{stage.id}"]
    assert event["extension_reason"] == "power cut in room 2"
    assert db_session.get(Stage, stage.id).end_time == datetime.fromisoformat(new_end)
    entry = AuditLog.query.filter_by(action_type="extend").one()
    assert entry.reason == "power cut in room 2"


def test_extension_after_the_end_is_too_late(
    client, fake, queued, db_session, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    _ready_environment(client, admin, sample_challenge, stage)
    stage.end_time = utcnow() - timedelta(hours=1)
    db_session.commit()
    response = client.post(
        f"/api/challenges/{sample_challenge.id}/stages/{stage.id}/extension",
        json={"end_time": utcnow().isoformat(), "reason": "too late anyway"},
        headers=admin,
    )
    assert response.get_json()["code"] == "ERR_EXTENSION_TOO_LATE"


def _naive_utc(value):
    return datetime.fromisoformat(value).astimezone(UTC).replace(tzinfo=None)


def test_a_published_event_keeps_its_close_when_the_grace_setting_changes(
    client, fake, queued, monkeypatch, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    assert _publish(client, admin, sample_challenge, env_id).status_code == 200
    sent = fake.events[f"stage-{stage.id}"]["ends_at"]
    monkeypatch.setattr(Config, "DEADLINE_GRACE_PERIOD_SECONDS", 0)
    assert environment_service.sync_environment(env_id) == "ok"
    assert fake.events[f"stage-{stage.id}"]["ends_at"] == sent
    extended = client.post(
        f"/api/challenges/{sample_challenge.id}/stages/{stage.id}/extension",
        json={
            "end_time": (stage.end_time + timedelta(minutes=30)).isoformat(),
            "reason": "power cut",
        },
        headers=admin,
    )
    assert extended.status_code == 200, extended.get_json()
    moved = _naive_utc(fake.events[f"stage-{stage.id}"]["ends_at"])
    assert moved == _naive_utc(sent) + timedelta(minutes=30)
    assert db.session.get(Environment, env_id).closes_at == moved


def test_archive_date_defaults_per_stage_until_chosen(
    client, fake, queued, db_session, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    shown = _save(client, admin, sample_challenge, stage).get_json()["archive_until"]
    assert Environment.query.filter_by(stage_id=stage.id).one().archive_until is None
    default = stage.end_time + timedelta(days=30, seconds=Config.DEADLINE_GRACE_PERIOD_SECONDS)
    assert _naive_utc(shown) == default
    chosen = sample_challenge.end_time + timedelta(days=5)
    response = _save(client, admin, sample_challenge, stage, archive_until=chosen.isoformat())
    assert response.status_code == 200
    assert Environment.query.filter_by(stage_id=stage.id).one().archive_until == chosen
    assert _set_workspace(client, admin, sample_challenge).status_code == 200
    assert Environment.query.filter_by(stage_id=stage.id).one().archive_until is None


@pytest.mark.parametrize("chosen_minutes", [None, 10])
def test_extension_moves_the_archive_date_and_saving_still_works(
    chosen_minutes, client, fake, queued, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    ends_at = sample_challenge.end_time + timedelta(seconds=Config.DEADLINE_GRACE_PERIOD_SECONDS)
    chosen = ends_at + timedelta(minutes=chosen_minutes) if chosen_minutes else None
    extra = {"archive_until": chosen.isoformat()} if chosen else {}
    env_id = _save(client, admin, sample_challenge, stage, **extra).get_json()["id"]
    assert environment_service.sync_environment(env_id) == "ok"
    assert _publish(client, admin, sample_challenge, env_id).status_code == 200
    extended = client.post(
        f"/api/challenges/{sample_challenge.id}/stages/{stage.id}/extension",
        json={
            "end_time": (stage.end_time + timedelta(minutes=30)).isoformat(),
            "reason": "power cut in room 2",
        },
        headers=admin,
    )
    assert extended.status_code == 200, extended.get_json()
    stored = Environment.query.filter_by(stage_id=stage.id).one().archive_until
    assert stored == (chosen + timedelta(minutes=30) if chosen else None)
    resaved = _set_workspace(client, admin, sample_challenge, **extra)
    assert resaved.status_code == 200, resaved.get_json()
    assert Environment.query.filter_by(stage_id=stage.id).one().archive_until == stored


# ── Students ──


def test_student_launch_creates_the_workspace_once(
    client, fake, queued, sample_challenge, stage, task, sample_competitor, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    student = auth_headers(tokens.competitor)
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    status = client.get(f"/api/tasks/{task.id}/environment", headers=student)
    assert status.get_json()["status"] == "not_open"
    _publish(client, admin, sample_challenge, env_id)
    environment_service.sync_environment(env_id)
    status = client.get(f"/api/tasks/{task.id}/environment", headers=student).get_json()
    assert status["status"] == "ready"
    assert status["open_path"] == "image-classification/solution.ipynb"

    first = client.post(f"/api/tasks/{task.id}/environment/launch", headers=student)
    assert first.status_code == 200, first.get_json()
    assert first.headers["Cache-Control"] == "no-store"
    assert first.get_json()["launch_token"]
    second = client.post(f"/api/tasks/{task.id}/environment/launch", headers=student)
    assert second.status_code == 200
    assert Workspace.query.count() == 1
    assert len(fake.workspaces) == 1
    assert AuditLog.query.filter_by(action_type="launch").count() == 2

    rows = client.get(
        f"/api/challenges/{sample_challenge.id}/environments/{env_id}/workspaces", headers=admin
    ).get_json()["workspaces"]
    opened = [row for row in rows if row["opened"]]
    assert [row["username"] for row in opened] == [sample_competitor.username]


def test_a_freeze_keeps_the_workspace_open_and_final_scores_close_it(
    client, fake, queued, db_session, sample_challenge, stage, task, tokens, auth_headers
):
    _open_environment(client, auth_headers(tokens.admin), sample_challenge, stage)
    student = auth_headers(tokens.competitor)
    url = f"/api/tasks/{task.id}/environment"
    sample_challenge.is_frozen = True
    db_session.commit()
    card = client.get(url, headers=student).get_json()
    assert card["status"] == "ready"
    closes = stage.end_time + timedelta(seconds=Config.DEADLINE_GRACE_PERIOD_SECONDS)
    assert (_naive_utc(card["closes_at"]), "ends_at" in card) == (closes, False)
    assert client.post(f"{url}/launch", headers=student).status_code == 200
    sample_challenge.is_frozen = False
    stage.is_finalized = True
    db_session.commit()
    assert client.get(url, headers=student).get_json()["status"] == "closed"
    refused = client.post(f"{url}/launch", headers=student)
    assert (refused.status_code, refused.get_json()["code"]) == (409, "ERR_ENVIRONMENT_NOT_OPEN")


def test_student_cannot_reach_the_environment_of_a_stage_not_started(
    client,
    fake,
    queued,
    db_session,
    sample_challenge,
    stage,
    sample_competitor,
    tokens,
    auth_headers,
):
    later = Stage(
        title="Round 2",
        challenge_id=sample_challenge.id,
        stage_number=2,
        start_time=utcnow() + timedelta(minutes=70),
        end_time=utcnow() + timedelta(minutes=110),
    )
    db_session.add(later)
    db_session.commit()
    task = _task(db_session, sample_challenge, later)
    student = auth_headers(tokens.competitor)
    responses = [
        client.get(f"/api/tasks/{task.id}", headers=student),
        client.get(f"/api/tasks/{task.id}/environment", headers=student),
        client.post(f"/api/tasks/{task.id}/environment/launch", headers=student),
    ]
    for response in responses:
        assert response.status_code == 403
        assert response.get_json()["code"] == "ERR_NOT_AVAILABLE"


def _open_environment(client, admin, challenge, stage):
    env_id = _ready_environment(client, admin, challenge, stage)
    assert _publish(client, admin, challenge, env_id).status_code == 200
    environment_service.sync_environment(env_id)
    return env_id


def test_launch_follows_the_workspace_id_nanocolab_returns(
    client,
    fake,
    queued,
    db_session,
    sample_challenge,
    stage,
    task,
    sample_competitor,
    tokens,
    auth_headers,
):
    env_id = _open_environment(client, auth_headers(tokens.admin), sample_challenge, stage)
    db_session.add(
        Workspace(environment_id=env_id, user_id=sample_competitor.id, workspace_id="stale")
    )
    db_session.commit()
    response = client.post(
        f"/api/tasks/{task.id}/environment/launch", headers=auth_headers(tokens.competitor)
    )
    assert response.status_code == 200, response.get_json()
    workspace_id = Workspace.query.one().workspace_id
    assert workspace_id != "stale"
    assert workspace_id in fake.workspaces


def _watch_transactions(fake, monkeypatch):
    """Whether a database transaction was open at each nanoColab call from now on."""
    open_during = []
    send = fake.send

    def watching(request, **kwargs):
        open_during.append(db.session().in_transaction())
        return send(request, **kwargs)

    monkeypatch.setattr(fake, "send", watching)
    return open_during


def test_admin_calls_hold_no_transaction_while_nanocolab_answers(
    client,
    db_session,
    fake,
    queued,
    monkeypatch,
    sample_challenge,
    stage,
    task,
    tokens,
    auth_headers,
):
    admin = auth_headers(tokens.admin)
    _not_started(db_session, stage)
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    open_during = _watch_transactions(fake, monkeypatch)
    assert client.get("/api/environment/images", headers=admin).status_code == 200
    changed = _set_workspace(
        client, admin, sample_challenge, profile_id="cpu-standard", python_version="3.13"
    )
    assert changed.status_code == 200, changed.get_json()
    # The image list, then the Python bases and the build request of the new environment
    assert open_during == [False] * 3
    assert environment_service.sync_environment(env_id) == "ok"
    open_during.clear()
    published = _publish(client, admin, sample_challenge, env_id)
    assert published.status_code == 200, published.get_json()
    assert published.get_json()["status"]["state"] != "off"
    assert open_during == [False]
    env = db.session.get(Environment, env_id)
    assert env.published_at is not None
    assert (env.memory_gib, env.event_id) == (
        12,
        fake._event_response(f"stage-{stage.id}")["event_id"],
    )
    assert AuditLog.query.filter_by(action_type="publish").count() == 1


def test_launch_holds_no_transaction_while_nanocolab_answers(
    client,
    fake,
    queued,
    monkeypatch,
    sample_challenge,
    stage,
    task,
    sample_competitor,
    tokens,
    auth_headers,
):
    _open_environment(client, auth_headers(tokens.admin), sample_challenge, stage)
    open_during = _watch_transactions(fake, monkeypatch)
    url = f"/api/tasks/{task.id}/environment/launch"
    for _ in range(2):
        launched = client.post(url, headers=auth_headers(tokens.competitor))
        assert launched.status_code == 200, launched.get_json()
    assert open_during == [False] * 4
    row = Workspace.query.one()
    assert row.workspace_id in fake.workspaces
    assert row.last_launched_at is not None
    assert AuditLog.query.filter_by(action_type="launch").count() == 2


def test_launch_is_refused_at_once_when_nanocolab_calls_are_held_back(
    client,
    fake,
    queued,
    monkeypatch,
    sample_challenge,
    stage,
    task,
    sample_competitor,
    tokens,
    auth_headers,
):
    _open_environment(client, auth_headers(tokens.admin), sample_challenge, stage)
    full = threading.BoundedSemaphore(1)
    assert full.acquire(blocking=False)
    monkeypatch.setattr(nanocolab_client, "_slots", full)
    monkeypatch.setattr(Config, "NANOCOLAB_BUSY_RETRY_SECONDS", 4)
    fake.calls.clear()
    refused = client.post(
        f"/api/tasks/{task.id}/environment/launch", headers=auth_headers(tokens.competitor)
    )
    assert refused.status_code == 503
    assert refused.get_json()["code"] == "ERR_NANOCOLAB_UNAVAILABLE"
    assert refused.headers["Retry-After"] == "4"
    assert fake.calls == []
    assert Workspace.query.count() == 0


def test_launch_audit_names_the_student_as_target(
    client, fake, queued, sample_challenge, stage, task, sample_competitor, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    _open_environment(client, admin, sample_challenge, stage)
    launched = client.post(
        f"/api/tasks/{task.id}/environment/launch", headers=auth_headers(tokens.competitor)
    )
    assert launched.status_code == 200
    entry = AuditLog.query.filter_by(action_type="launch").one()
    assert entry.admin_id is None
    assert str(entry.target_user_id) == str(sample_competitor.id)
    logs = client.get(f"/api/admin/audit-logs?challenge_id={sample_challenge.id}", headers=admin)
    assert logs.status_code == 200
    row = next(log for log in logs.get_json()["logs"] if log["action_type"] == "launch")
    assert row["admin_id"] is None
    assert row["target_user_username"] == sample_competitor.username


def test_workspace_list_shows_each_students_latest_submission(
    client,
    fake,
    queued,
    db_session,
    sample_challenge,
    stage,
    task,
    sample_competitor,
    tokens,
    auth_headers,
):
    admin = auth_headers(tokens.admin)
    env_id = _save(client, admin, sample_challenge, stage).get_json()["id"]
    elsewhere = Task(challenge_id=sample_challenge.id, title="Outside the stage")
    db_session.add(elsewhere)
    db_session.flush()
    now = utcnow()
    for task_id, status, minutes in (
        (task.id, "completed", 30),
        (task.id, "failed", 10),
        (elsewhere.id, "running", 1),
    ):
        db_session.add(
            Submission(
                user_id=sample_competitor.id,
                challenge_id=sample_challenge.id,
                task_id=task_id,
                status=status,
                created_at=now - timedelta(minutes=minutes),
            )
        )
    db_session.commit()
    rows = client.get(
        f"/api/challenges/{sample_challenge.id}/environments/{env_id}/workspaces", headers=admin
    ).get_json()["workspaces"]
    by_user = {row["user_id"]: row for row in rows}
    row = by_user[str(sample_competitor.id)]
    assert row["last_submission_status"] == "failed"
    assert _naive_utc(row["last_submission_at"]) == now - timedelta(minutes=10)
    assert all(
        other["last_submission_at"] is None
        for user_id, other in by_user.items()
        if user_id != str(sample_competitor.id)
    )


def test_jury_sees_aliases_while_double_blind(
    client,
    fake,
    queued,
    sample_challenge,
    stage,
    task,
    sample_competitor,
    tokens,
    auth_headers,
    jury_token,
):
    env_id = _ready_environment(client, auth_headers(tokens.admin), sample_challenge, stage)
    rows = client.get(
        f"/api/challenges/{sample_challenge.id}/environments/{env_id}/workspaces",
        headers=auth_headers(jury_token),
    ).get_json()["workspaces"]
    assert rows and all(row["username"] is None for row in rows)
    # An id would link the alias the jury judges to the student's account
    assert all(row["user_id"] is None for row in rows)
    assert sample_competitor.alias_id in {row["alias"] for row in rows}


def test_the_workspace_list_is_ordered_by_what_each_viewer_is_shown(
    client,
    fake,
    queued,
    db_session,
    sample_challenge,
    stage,
    task,
    tokens,
    auth_headers,
    jury_token,
):
    # Usernames and aliases sort the opposite way, so one order cannot serve both views
    for username, alias in (("comp_aaa", "zz-last"), ("comp_zzz", "aa-first")):
        db_session.add(
            User(
                username=username,
                password_hash="x",
                role="competitor",
                alias_id=alias,
                challenge_id=sample_challenge.id,
            )
        )
    db_session.commit()
    env_id = _ready_environment(client, auth_headers(tokens.admin), sample_challenge, stage)
    url = f"/api/challenges/{sample_challenge.id}/environments/{env_id}/workspaces"
    admin_rows = client.get(url, headers=auth_headers(tokens.admin)).get_json()["workspaces"]
    usernames = [row["username"] for row in admin_rows]
    assert usernames == sorted(usernames)
    jury_rows = client.get(url, headers=auth_headers(jury_token)).get_json()["workspaces"]
    aliases = [row["alias"] for row in jury_rows]
    assert aliases == sorted(aliases)


def test_launch_errors(
    client,
    fake,
    queued,
    db_session,
    sample_challenge,
    stage,
    task,
    sample_competitor,
    tokens,
    auth_headers,
):
    admin = auth_headers(tokens.admin)
    student = auth_headers(tokens.competitor)
    url = f"/api/tasks/{task.id}/environment/launch"
    assert client.post(url, headers=student).get_json()["code"] == "ERR_ENVIRONMENT_NOT_ENABLED"
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    assert client.post(url, headers=student).get_json()["code"] == "ERR_ENVIRONMENT_NOT_OPEN"
    _publish(client, admin, sample_challenge, env_id)
    fake.readiness = {"status": "PREPARING", "message": "Pulling", "retry_after_seconds": 15}
    environment_service.sync_environment(env_id)
    preparing = client.post(url, headers=student)
    assert preparing.status_code == 503
    assert preparing.headers["Retry-After"] == "15"
    fake.readiness = {"status": "READY", "message": "ok", "retry_after_seconds": 10}
    environment_service.sync_environment(env_id)
    ensure = "/v1/events/{external_id}/workspaces/{external_user_id}"
    fake.fail("PUT", ensure, "ATTENDANCE_LIMIT_REACHED", max_attendance=4, used=4, requested_new=1)
    assert client.post(url, headers=student).get_json()["code"] == "ERR_ENVIRONMENT_FULL"
    fake.fail("PUT", ensure, "INSUFFICIENT_SCOPE", detail="Missing scope workspaces:launch")
    hidden = client.post(url, headers=student).get_json()
    assert hidden["code"] == "ERR_NANOCOLAB_UNAVAILABLE"
    assert "scope" not in hidden["error"]


def test_unregistered_student_cannot_launch(
    client, fake, queued, db_session, sample_future_challenge, stage, task, tokens, auth_headers
):
    other = User(username="elsewhere", password_hash="x", role="competitor", alias_id="E-1")
    other.challenge_id = sample_future_challenge.id
    db_session.add(other)
    db_session.commit()
    headers = auth_headers(generate_token(other.id, "competitor"))
    response = client.post(f"/api/tasks/{task.id}/environment/launch", headers=headers)
    assert response.status_code == 403


# ── Task folder names ──


def test_task_folder_names_are_generated_and_unique(
    client, fake, queued, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)

    def create(title, **extra):
        return client.post(
            f"/api/challenges/{sample_challenge.id}/tasks",
            data={
                "title": title,
                "stage_id": str(stage.id),
                "baseline_notebook": (io.BytesIO(NOTEBOOK), "b.ipynb"),
                **extra,
            },
            headers=admin,
            content_type="multipart/form-data",
        )

    numbered = create("Image classification!")
    assert numbered.status_code == 201
    assert numbered.get_json()["folder_name"] == "image-classification-2"
    clash = create("Other", folder_name="image-classification")
    assert clash.status_code == 409
    assert clash.get_json()["code"] == "ERR_TASK_FOLDER_TAKEN"
    created = create("Класификация")
    assert created.status_code == 201
    assert created.get_json()["folder_name"] == "klasifikatsiya"
    invalid = create("Other", folder_name="models")
    assert invalid.status_code == 422
    assert invalid.get_json()["code"] == "ERR_TASK_FOLDER_INVALID"
    renamed = client.put(
        f"/api/tasks/{task.id}",
        data={"folder_name": "klasifikatsiya"},
        headers=admin,
        content_type="multipart/form-data",
    )
    assert renamed.get_json()["code"] == "ERR_TASK_FOLDER_TAKEN"


def test_audit_filter_includes_environment_rows(
    client, fake, queued, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    assert _publish(client, admin, sample_challenge, env_id).status_code == 200
    logs = client.get(
        f"/api/admin/audit-logs?challenge_id={sample_challenge.id}", headers=admin
    ).get_json()["logs"]
    assert any(log["target_type"] == "environment" for log in logs)


def _zip_names(data):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return archive.namelist()


def test_competition_without_stages_owns_its_environment(
    client, fake, queued, db_session, sample_challenge, sample_competitor, tokens, auth_headers
):
    _task(db_session, sample_challenge, None, title="Spam Filter")
    admin = auth_headers(tokens.admin)
    body = _save(client, admin, sample_challenge, None).get_json()
    assert body["stage_id"] is None
    assert environment_service.sync_environment(body["id"]) == "ok"
    event = fake.events[f"challenge-{sample_challenge.id}"]
    assert event["export_paths"] == ["spam-filter/.submission/solution.ipynb"]
    assert _publish(client, admin, sample_challenge, body["id"]).status_code == 200
    stage = client.post(
        f"/api/challenges/{sample_challenge.id}/stages",
        json={
            "title": "Late stage",
            "start_time": sample_challenge.start_time.isoformat(),
            "end_time": sample_challenge.end_time.isoformat(),
        },
        headers=admin,
    )
    assert stage.status_code == 409
    assert stage.get_json()["code"] == "ERR_ENVIRONMENT_LOCKED"


def test_first_stage_takes_the_tasks_and_replaces_the_competition_environment(
    client, fake, queued, db_session, sample_challenge, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    # A first stage comes before the competition starts
    sample_challenge.start_time = utcnow() + timedelta(minutes=15)
    db_session.commit()
    task = _task(db_session, sample_challenge, None)
    own_id = _ready_environment(client, admin, sample_challenge, None)
    external_id = f"challenge-{sample_challenge.id}"
    assert not fake.events[external_id].get("cancelled_at")
    created = client.post(
        f"/api/challenges/{sample_challenge.id}/stages",
        json={
            "title": "Round 1",
            "start_time": (utcnow() + timedelta(minutes=30)).isoformat(),
            "end_time": sample_challenge.end_time.isoformat(),
        },
        headers=admin,
    )
    assert created.status_code == 201, created.get_json()
    stage_id = created.get_json()["id"]
    assert str(db_session.get(Task, task.id).stage_id) == stage_id
    entry = AuditLog.query.filter_by(target_type="stage", action_type="create").one()
    assert entry.details["moved_task_ids"] == [str(task.id)]
    # The competition's environment is off but keeps its draft event for a later return
    own = db_session.get(Environment, own_id)
    assert own.enabled is False and own.event_id
    assert not fake.events[external_id].get("cancelled_at")
    stage_env = Environment.query.filter_by(stage_id=stage_id).one()
    assert stage_env.enabled
    # Turned off, it never counts as a window that overlaps a stage
    start, end = sample_challenge.start_time, sample_challenge.end_time
    assert environment_service.find_overlap(sample_challenge.id, start, end, stage_env.id) is None
    paths = client.get(f"/api/tasks/{task.id}", headers=admin).get_json()["submit_paths"]
    assert paths == ["workspace", "upload"]
    # Without stages again, the same environment and event serve the competition
    assert client.delete(f"/api/tasks/{task.id}", headers=admin).status_code == 200
    deleted = client.delete(
        f"/api/challenges/{sample_challenge.id}/stages/{stage_id}", headers=admin
    )
    assert deleted.status_code == 200, deleted.get_json()
    assert db_session.get(Environment, own_id).enabled is True
    _task(db_session, sample_challenge, None, title="Second Task")
    fake.calls.clear()
    assert environment_service.sync_environment(own_id) == "ok"
    assert ("PUT", "/v1/events/{external_id}") in fake.calls
    assert not fake.events[external_id].get("cancelled_at")


def test_a_competition_that_gains_stages_keeps_one_way_to_submit_each_task(
    client, fake, queued, db_session, sample_challenge, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    task = _task(db_session, sample_challenge, None)
    assert _set_workspace(client, admin, sample_challenge).status_code == 200
    url = f"/api/challenges/{sample_challenge.id}"
    start = sample_challenge.start_time
    # A first stage comes before the competition starts; then both open at the original start
    sample_challenge.start_time = utcnow() + timedelta(hours=1)
    db_session.commit()
    created = client.post(
        f"{url}/stages",
        json={
            "title": "Round 1",
            "start_time": sample_challenge.start_time.isoformat(),
            "end_time": sample_challenge.end_time.isoformat(),
        },
        headers=admin,
    )
    assert created.status_code == 201, created.get_json()
    sample_challenge.start_time = start
    db_session.get(Stage, created.get_json()["id"]).start_time = start
    db_session.commit()
    task = db_session.get(Task, task.id)
    env = environment_service.environment_for_task(task)
    assert env.stage_id == task.stage_id and environment_service.workspaces_on(env)
    student = client.get(url, headers=auth_headers(tokens.competitor)).get_json()
    row = next(each for each in student["tasks"] if each["id"] == str(task.id))
    assert row["submit_paths"] == ["workspace"]


def _edit_task(client, admin, task, **fields):
    return client.put(
        f"/api/tasks/{task.id}", data=fields, headers=admin, content_type="multipart/form-data"
    )


def test_folder_follows_the_title_until_set_by_hand(
    client, fake, queued, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    assert _edit_task(client, admin, task, title="Spam Filter").get_json()["folder_name"] == (
        "spam-filter"
    )
    assert _edit_task(client, admin, task, folder_name="my-folder").status_code == 200
    renamed = _edit_task(client, admin, task, title="Other Title").get_json()
    assert renamed["folder_name"] == "my-folder"
    reset = _edit_task(client, admin, task, folder_name="").get_json()
    assert reset["folder_name"] == "other-title"
    assert _edit_task(client, admin, task, title="Third").get_json()["folder_name"] == "third"


def _create_task(client, admin, challenge, title, stage=None, **extra):
    data = {"title": title, "baseline_notebook": (io.BytesIO(NOTEBOOK), "b.ipynb"), **extra}
    if stage is not None:
        data["stage_id"] = str(stage.id)
    return client.post(
        f"/api/challenges/{challenge.id}/tasks",
        data=data,
        headers=admin,
        content_type="multipart/form-data",
    )


def test_duplicate_titles_get_numbered_folders_without_nanocolab(
    client, sample_challenge, tokens, auth_headers
):
    assert not environment_service.nanocolab_enabled()
    admin = auth_headers(tokens.admin)
    first = _create_task(client, admin, sample_challenge, "Spam Filter")
    second = _create_task(client, admin, sample_challenge, "Spam filter!")
    assert (first.status_code, second.status_code) == (201, 201)
    assert first.get_json()["folder_name"] == "spam-filter"
    assert second.get_json()["folder_name"] == "spam-filter-2"
    long_names = [
        _create_task(client, admin, sample_challenge, "a" * 50).get_json()["folder_name"]
        for _ in range(2)
    ]
    assert long_names == ["a" * 40, "a" * 38 + "-2"]
    clash = _create_task(client, admin, sample_challenge, "Other", folder_name="spam-filter-2")
    assert clash.status_code == 409
    assert clash.get_json()["code"] == "ERR_TASK_FOLDER_TAKEN"


def test_title_edits_and_stage_moves_number_generated_folders(
    client, fake, queued, db_session, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    _create_task(client, admin, sample_challenge, "Spam Filter", stage=stage)
    renamed = _edit_task(client, admin, task, title="Spam filter")
    assert renamed.get_json()["folder_name"] == "spam-filter-2"
    second = Stage(
        title="Round 2",
        challenge_id=sample_challenge.id,
        stage_number=2,
        start_time=stage.end_time,
        end_time=stage.end_time + timedelta(minutes=30),
    )
    db_session.add(second)
    db_session.commit()
    _task(db_session, sample_challenge, second, title="Spam Filter")
    moved = _edit_task(client, admin, task, stage_id=str(second.id))
    assert moved.status_code == 200, moved.get_json()
    assert moved.get_json()["folder_name"] == "spam-filter-2"
    _create_task(client, admin, sample_challenge, "Kept", stage=second, folder_name="my-folder")
    by_hand = _create_task(
        client, admin, sample_challenge, "By hand", stage=stage, folder_name="my-folder"
    ).get_json()
    refused = client.put(
        f"/api/tasks/{by_hand['id']}",
        data={"stage_id": str(second.id)},
        headers=admin,
        content_type="multipart/form-data",
    )
    assert refused.status_code == 409
    assert refused.get_json()["code"] == "ERR_TASK_FOLDER_TAKEN"


def test_folder_is_frozen_after_publish(
    client, fake, queued, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    _publish(client, admin, sample_challenge, env_id)
    edited = _edit_task(client, admin, task, title="Renamed After Publish")
    assert edited.status_code == 200
    assert edited.get_json()["folder_name"] == "image-classification"


def test_student_sees_unknown_when_the_status_is_stale(
    client, fake, queued, monkeypatch, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    _publish(client, admin, sample_challenge, env_id)
    environment_service.sync_environment(env_id)
    monkeypatch.setattr(Config, "NANOCOLAB_STATUS_STALE_SECONDS", -1)
    status = client.get(
        f"/api/tasks/{task.id}/environment", headers=auth_headers(tokens.competitor)
    )
    assert status.get_json()["status"] == "unknown"


# ── Event cancel and orphan reconciliation ──


def _event(fake, external_id):
    fake.events[external_id] = {
        "name": "Round",
        "starts_at": "2026-11-16T08:00:00+00:00",
        "planned_ends_at": "2099-11-16T12:00:00+00:00",
        "ends_at": "2099-11-16T12:00:00+00:00",
        "max_attendance": 3,
        "image_id": "env-ready",
        "profile": {"compute_kind": "CPU", "cpu_cores": 2, "memory_gib": 8, "disk_gib": 10},
    }


def _known_event(db_session, stage):
    db_session.add(Environment(stage_id=stage.id, enabled=False, event_id="event-1"))
    db_session.commit()


def test_reconciliation_cancels_only_events_lavbench_no_longer_has(
    fake, db_session, sample_challenge, stage
):
    _known_event(db_session, stage)
    _event(fake, f"stage-{stage.id}")
    _event(fake, "stage-00000000-0000-0000-0000-000000000000")
    _event(fake, "challenge-gone")
    fake.events["challenge-gone"]["cancelled_at"] = "2026-11-17T08:00:00+00:00"
    result = environment_service.reconcile_events()
    assert result == {"cancelled": 1, "failed": 0}
    assert fake.events["stage-00000000-0000-0000-0000-000000000000"].get("cancelled_at")
    assert not fake.events[f"stage-{stage.id}"].get("cancelled_at")
    assert ("POST", "/v1/events/{external_id}/cancel") in fake.calls
    assert AuditLog.query.filter_by(action_type="cancel").count() == 1


def test_deleting_a_stage_cancels_its_event(
    client, fake, queued, db_session, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    _not_started(db_session, stage)
    _ready_environment(client, admin, sample_challenge, stage)
    external_id = f"stage-{stage.id}"
    url = f"/api/challenges/{sample_challenge.id}/stages/{stage.id}"
    # A stage keeps its tasks: deleting it would leave them without a stage
    refused = client.delete(url, headers=admin)
    assert refused.status_code == 409
    assert (refused.get_json()["code"], refused.get_json()["count"]) == ("ERR_STAGE_HAS_TASKS", 1)
    assert not fake.events[external_id].get("cancelled_at")
    assert client.delete(f"/api/tasks/{task.id}", headers=admin).status_code == 200
    response = client.delete(url, headers=admin)
    assert response.status_code == 200, response.get_json()
    assert fake.events[external_id]["cancelled_at"]


def test_deleting_a_competition_cancels_its_events(
    client, fake, queued, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    _ready_environment(client, admin, sample_challenge, stage)
    external_id = f"stage-{stage.id}"
    response = client.delete(f"/api/challenges/{sample_challenge.id}", headers=admin)
    assert response.status_code == 200, response.get_json()
    assert fake.events[external_id]["cancelled_at"]


def test_reconciliation_leaves_published_and_unproven_events_alone(
    fake, db_session, sample_challenge, stage, caplog
):
    _known_event(db_session, stage)
    published = "stage-00000000-0000-0000-0000-000000000001"
    _event(fake, published)
    fake.events[published]["published_at"] = "2026-11-16T07:00:00+00:00"
    unproven = "stage-00000000-0000-0000-0000-000000000002"
    _event(fake, unproven)
    listed = fake._event_response(unproven)
    del listed["published_at"]
    caplog.set_level(logging.WARNING, logger="services.environment_service")
    with pytest.MonkeyPatch.context() as patched:
        events = [fake._event_response(published), listed]
        patched.setattr(nanocolab_client.NanoColabClient, "list_events", lambda _self: events)
        assert environment_service.reconcile_events() == {"cancelled": 0, "failed": 0}
    assert not fake.events[published].get("cancelled_at")
    assert not fake.events[unproven].get("cancelled_at")
    assert ("POST", "/v1/events/{external_id}/cancel") not in fake.calls
    assert f"nanoColab event {published} is published" in caplog.text
    assert AuditLog.query.filter_by(action_type="cancel").count() == 0


def test_reconciliation_does_nothing_while_lavbench_knows_no_event(
    fake, db_session, sample_challenge, stage, caplog
):
    db_session.add(Environment(stage_id=stage.id, enabled=True))
    db_session.commit()
    _event(fake, "stage-00000000-0000-0000-0000-000000000001")
    caplog.set_level(logging.WARNING, logger="services.environment_service")
    assert environment_service.reconcile_events() == {"cancelled": 0, "failed": 0}
    assert fake.calls == []
    assert "knows no nanoColab event" in caplog.text


def test_reconciliation_is_capped_and_skips_foreign_ids(
    fake, db_session, sample_challenge, stage, monkeypatch
):
    _known_event(db_session, stage)
    monkeypatch.setattr(environment_service, "MAX_CANCELS_PER_RUN", 1)
    _event(fake, "stage-00000000-0000-0000-0000-000000000001")
    _event(fake, "stage-00000000-0000-0000-0000-000000000002")
    _event(fake, "stage-../../v1/assets")
    assert environment_service.reconcile_events() == {"cancelled": 1, "failed": 0}
    assert not fake.events["stage-../../v1/assets"].get("cancelled_at")
    assert environment_service.reconcile_events() == {"cancelled": 1, "failed": 0}
    assert environment_service.reconcile_events() == {"cancelled": 0, "failed": 0}


def test_turning_workspaces_off_keeps_the_draft_so_they_can_be_turned_on_again(
    client,
    fake,
    queued,
    monkeypatch,
    db_session,
    sample_challenge,
    stage,
    task,
    tokens,
    auth_headers,
):
    monkeypatch.setattr("services.baseline_service.schedule_baseline", lambda *a: None)
    admin = auth_headers(tokens.admin)
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    assert _set_workspace(client, admin, sample_challenge, enabled=False).status_code == 200
    environment_service.reconcile_events()
    # A cancel cannot be undone and nanoColab refuses every later write to the event
    assert not fake.events[f"stage-{stage.id}"].get("cancelled_at")
    assert _set_workspace(client, admin, sample_challenge).status_code == 200
    assert environment_service.sync_environment(env_id) == "ok"
    assert _publish(client, admin, sample_challenge, env_id).status_code == 200


@pytest.mark.parametrize("enabled", [True, False])
def test_reconciliation_cancels_the_draft_of_an_owner_that_ended_unpublished(
    enabled,
    client,
    fake,
    queued,
    monkeypatch,
    db_session,
    sample_challenge,
    stage,
    task,
    tokens,
    auth_headers,
):
    monkeypatch.setattr("services.baseline_service.schedule_baseline", lambda *a: None)
    admin = auth_headers(tokens.admin)
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    if not enabled:
        assert _set_workspace(client, admin, sample_challenge, enabled=False).status_code == 200
    external_id = f"stage-{stage.id}"
    stage.end_time = utcnow() - timedelta(seconds=Config.DEADLINE_GRACE_PERIOD_SECONDS + 60)
    db_session.commit()
    # nanoColab is down at first: the next run cancels it
    fake.fail("POST", "/v1/events/{external_id}/cancel", status=503)
    assert environment_service.reconcile_events() == {"cancelled": 0, "failed": 1}
    assert db.session.get(Environment, env_id).event_id
    fake.failures.clear()
    assert environment_service.reconcile_events() == {"cancelled": 1, "failed": 0}
    assert fake.events[external_id]["cancelled_at"]
    env = db.session.get(Environment, env_id)
    assert (env.event_id, env.event_digest) == (None, None)
    audit = AuditLog.query.filter_by(action_type="cancel").one()
    assert (audit.target_id, audit.details) == (str(env_id), {"external_id": external_id})
    assert environment_service.reconcile_events() == {"cancelled": 0, "failed": 0}


def test_a_retired_competition_draft_is_cancelled_only_once_the_competition_ends(
    fake, db_session, sample_challenge, stage
):
    # The first stage turned the competition's environment off and kept its draft event
    external_id = f"challenge-{sample_challenge.id}"
    db_session.add(Environment(challenge_id=sample_challenge.id, enabled=False, event_id="e-1"))
    db_session.commit()
    _event(fake, external_id)
    stage.end_time = utcnow() - timedelta(seconds=Config.DEADLINE_GRACE_PERIOD_SECONDS + 60)
    db_session.commit()
    assert environment_service.reconcile_events() == {"cancelled": 0, "failed": 0}
    assert not fake.events[external_id].get("cancelled_at")
    sample_challenge.end_time = stage.end_time
    db_session.commit()
    assert environment_service.reconcile_events() == {"cancelled": 1, "failed": 0}
    assert fake.events[external_id]["cancelled_at"]


def test_reconciliation_leaves_a_published_ended_event_alone(
    client,
    fake,
    queued,
    monkeypatch,
    db_session,
    sample_challenge,
    stage,
    task,
    tokens,
    auth_headers,
):
    monkeypatch.setattr("services.baseline_service.schedule_baseline", lambda *a: None)
    admin = auth_headers(tokens.admin)
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    assert _publish(client, admin, sample_challenge, env_id).status_code == 200
    stage.end_time = utcnow() - timedelta(seconds=Config.DEADLINE_GRACE_PERIOD_SECONDS + 60)
    db_session.commit()
    assert environment_service.reconcile_events() == {"cancelled": 0, "failed": 0}
    assert not fake.events[f"stage-{stage.id}"].get("cancelled_at")


def test_reconciliation_has_its_own_beat_entry():
    import tasks

    schedule = tasks.celery.conf.beat_schedule
    assert schedule["nanocolab-reconcile"]["task"] == "tasks.reconcile_nanocolab_events"
    assert schedule["nanocolab-reconcile"]["schedule"] > schedule["nanocolab-sync"]["schedule"]


def test_sync_beat_warms_the_limits(app, fake, db_session, redis_flush, monkeypatch):
    import tasks

    monkeypatch.setattr(tasks, "RUNS_INTERNAL", True)
    monkeypatch.setattr(tasks, "app", app)
    assert tasks.sync_environments() == {"queued": 0}
    fake.limits["roster"]["users_per_request_max"] = 7
    delete_cached(nanocolab_limits.LIMITS_KEY)
    assert tasks.sync_environments() == {"queued": 0}
    assert nanocolab_limits.current_limits()["roster"]["users_per_request_max"] == 7


# ── Live workspaces and staff actions ──


LIST_CALL = ("GET", "/v1/events/{external_id}/workspaces")


def _opened(client, admin, student, challenge, stage, task):
    """A published, open stage where the student has launched their workspace."""
    env_id = _ready_environment(client, admin, challenge, stage)
    assert _publish(client, admin, challenge, env_id).status_code == 200
    environment_service.sync_environment(env_id)
    launch = client.post(f"/api/tasks/{task.id}/environment/launch", headers=student)
    assert launch.status_code == 200, launch.get_json()
    return env_id


def _ws_url(challenge, env_id, user=None, action=""):
    base = f"/api/challenges/{challenge.id}/environments/{env_id}/workspaces"
    return f"{base}/{user.id}/{action}" if user else base


def _row_of(body, username):
    return next(row for row in body["workspaces"] if row["username"] == username)


def test_workspace_list_shows_live_state_and_actions_per_viewer(
    client,
    fake,
    queued,
    sample_challenge,
    stage,
    task,
    sample_competitor,
    sample_other_competitor,
    tokens,
    auth_headers,
    jury_token,
):
    admin = auth_headers(tokens.admin)
    env_id = _opened(client, admin, auth_headers(tokens.competitor), sample_challenge, stage, task)
    body = client.get(_ws_url(sample_challenge, env_id), headers=admin).get_json()
    assert (body["stale"], bool(body["updated_at"])) == (False, True)
    mine = _row_of(body, sample_competitor.username)
    assert (mine["state"], mine["actions"]) == ("running", ["open", "restart", "restore", "stop"])
    assert body["tasks"] == [{"id": str(task.id), "title": task.title}]
    assert mine["name"] == sample_competitor.username
    other = _row_of(body, sample_other_competitor.username)
    assert (other["state"], other["actions"]) == ("not_opened", [])
    jury = client.get(_ws_url(sample_challenge, env_id), headers=auth_headers(jury_token))
    assert all(
        row["actions"] == [] and row["name"] is None for row in jury.get_json()["workspaces"]
    )
    # Both views came from one nanoColab call
    assert fake.calls.count(LIST_CALL) == 1


def test_keep_closed_needs_a_reason_and_refuses_launches_until_released(
    client, fake, queued, sample_challenge, stage, task, sample_competitor, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    student = auth_headers(tokens.competitor)
    env_id = _opened(client, admin, student, sample_challenge, stage, task)
    url = _ws_url(sample_challenge, env_id, sample_competitor, "stop")
    refused = client.post(url, json={"keep_closed": True}, headers=admin)
    assert (refused.status_code, refused.get_json()["code"]) == (422, "ERR_REASON_REQUIRED")
    closed = client.post(url, json={"keep_closed": True, "reason": "Left the exam"}, headers=admin)
    assert closed.status_code == 200, closed.get_json()
    row = closed.get_json()
    assert (row["state"], row["actions"]) == ("kept_closed", ["release"])
    assert (row["kept_closed"]["by"], row["kept_closed"]["reason"]) == (
        "sample_admin",
        "Left the exam",
    )
    launch = client.post(f"/api/tasks/{task.id}/environment/launch", headers=student)
    assert (launch.status_code, launch.get_json()["code"]) == (409, "ERR_WORKSPACE_KEPT_CLOSED")
    audit = AuditLog.query.filter_by(action_type="workspace_keep_closed").one()
    assert (audit.reason, str(audit.target_user_id)) == ("Left the exam", str(sample_competitor.id))
    released = client.post(
        _ws_url(sample_challenge, env_id, sample_competitor, "release"), json={}, headers=admin
    )
    assert released.get_json()["state"] == "stopped"
    assert AuditLog.query.filter_by(action_type="workspace_release").count() == 1
    again = client.post(f"/api/tasks/{task.id}/environment/launch", headers=student)
    assert again.status_code == 200


def test_a_kept_closed_stop_the_hub_did_not_finish_says_so(
    client, fake, queued, sample_challenge, stage, task, sample_competitor, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    env_id = _opened(client, admin, auth_headers(tokens.competitor), sample_challenge, stage, task)
    fake.fail(
        "POST",
        "/v1/workspaces/{workspace_id}/stop",
        "NOTEBOOK_SERVICE_UNAVAILABLE",
        block_recorded=True,
    )
    url = _ws_url(sample_challenge, env_id, sample_competitor, "stop")
    response = client.post(
        url, json={"keep_closed": True, "reason": "Left the exam"}, headers=admin
    )
    assert (response.status_code, response.get_json()["code"]) == (
        503,
        "ERR_WORKSPACE_STOP_INCOMPLETE",
    )
    assert response.headers["Retry-After"]
    audit = AuditLog.query.filter_by(action_type="workspace_keep_closed").one()
    assert audit.details == {"server": "NOT_STOPPED"}
    row = _row_of(
        client.get(_ws_url(sample_challenge, env_id), headers=admin).get_json(), "sample_comp"
    )
    assert row["state"] == "kept_closed"


def test_restart_by_staff_repeats_one_key_and_the_student_waits_for_it(
    client, fake, queued, sample_challenge, stage, task, sample_competitor, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    student = auth_headers(tokens.competitor)
    env_id = _opened(client, admin, student, sample_challenge, stage, task)
    url = _ws_url(sample_challenge, env_id, sample_competitor, "restart")
    first = client.post(url, json={}, headers={**admin, "Idempotency-Key": "click-1"})
    assert (first.status_code, first.get_json()["state"]) == (202, "restarting")
    again = client.post(url, json={}, headers={**admin, "Idempotency-Key": "click-1"})
    assert again.status_code == 202
    keys = {
        headers["Idempotency-Key"]
        for _, template, headers, _ in fake.requests
        if template == "/v1/workspaces/{workspace_id}/restart"
    }
    assert len(keys) == 1
    restart = f"/api/tasks/{task.id}/environment/restart"
    busy = client.post(restart, headers=student)
    assert (busy.status_code, busy.get_json()["code"], busy.headers["Retry-After"]) == (
        409,
        "ERR_WORKSPACE_BUSY",
        "5",
    )
    workspace_id = Workspace.query.one().workspace_id
    fake.workspaces[workspace_id]["operation"]["state"] = "SUCCEEDED"
    mine = client.post(restart, headers=student)
    assert mine.status_code == 202, mine.get_json()
    assert mine.get_json() == {"state": "restarting", "actions": [], "staff_access": None}
    by_student = AuditLog.query.filter_by(action_type="workspace_restart", admin_id=None).one()
    assert str(by_student.target_user_id) == str(sample_competitor.id)


RESTORE_CALL = "/v1/workspaces/{workspace_id}/restore"


def _restores(fake):
    return [body for _, template, _, body in fake.requests if template == RESTORE_CALL]


def test_a_student_restores_their_tasks_files_once_per_click_and_it_is_audited(
    client, fake, queued, sample_challenge, stage, task, sample_competitor, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    student = auth_headers(tokens.competitor)
    _opened(client, admin, student, sample_challenge, stage, task)
    url = f"/api/tasks/{task.id}/environment/restore"
    card = client.get(f"/api/tasks/{task.id}/environment", headers=student).get_json()
    assert card["workspace"]["actions"] == ["restart", "restore"]
    first = client.post(url, headers={**student, "Idempotency-Key": "click-1"})
    assert first.status_code == 202, first.get_json()
    assert first.get_json() == {"state": "restoring", "actions": [], "staff_access": None}
    assert client.post(url, headers={**student, "Idempotency-Key": "click-1"}).status_code == 202
    [sent] = {json.dumps(body, sort_keys=True) for body in _restores(fake)}
    assert json.loads(sent) == {
        "external_user_id": str(sample_competitor.id).lower(),
        "actor": f"lavbench:user:{str(sample_competitor.id).lower()}",
        "actor_role": "STUDENT",
        "reason": None,
        "folder": task.folder_name,
    }
    # One operation per workspace: a restart, or another restore, waits for this one
    busy = client.post(url, headers={**student, "Idempotency-Key": "click-2"})
    assert (busy.status_code, busy.get_json()["code"]) == (409, "ERR_WORKSPACE_BUSY")
    restart = client.post(f"/api/tasks/{task.id}/environment/restart", headers=student)
    assert restart.get_json()["code"] == "ERR_WORKSPACE_BUSY"
    audit = AuditLog.query.filter_by(action_type="workspace_restore").first()
    assert (audit.admin_id, str(audit.target_user_id)) == (None, str(sample_competitor.id))
    assert (audit.details["task_id"], audit.details["folder"]) == (str(task.id), task.folder_name)


def test_a_student_restores_only_while_they_may_open_the_workspace(
    client, fake, queued, db_session, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    student = auth_headers(tokens.competitor)
    url = f"/api/tasks/{task.id}/environment/restore"
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    early = client.post(url, headers=student)
    assert (early.status_code, early.get_json()["code"]) == (409, "ERR_ENVIRONMENT_NOT_OPEN")
    _publish(client, admin, sample_challenge, env_id)
    environment_service.sync_environment(env_id)
    # A workspace never opened has no disk to restore into
    unopened = client.post(url, headers=student)
    assert (unopened.status_code, unopened.get_json()["code"]) == (409, "ERR_WORKSPACE_NOT_OPENED")
    stage.end_time = utcnow() - timedelta(days=1)
    db_session.commit()
    late = client.post(url, headers=student)
    assert (late.status_code, late.get_json()["code"]) == (409, "ERR_ENVIRONMENT_NOT_OPEN")
    assert _restores(fake) == []


def test_staff_restore_a_named_task_for_a_student(
    client,
    fake,
    queued,
    sample_challenge,
    stage,
    task,
    sample_competitor,
    tokens,
    auth_headers,
    jury_token,
):
    admin = auth_headers(tokens.admin)
    env_id = _opened(client, admin, auth_headers(tokens.competitor), sample_challenge, stage, task)
    url = _ws_url(sample_challenge, env_id, sample_competitor, "restore")
    unknown = client.post(url, json={"task_id": str(uuid.uuid4())}, headers=admin)
    assert (unknown.status_code, unknown.get_json()["code"]) == (404, "ERR_TASK_NOT_FOUND")
    jury = client.post(url, json={"task_id": str(task.id)}, headers=auth_headers(jury_token))
    assert jury.status_code == 403
    restored = client.post(
        url, json={"task_id": str(task.id), "reason": "Deleted the data"}, headers=admin
    )
    assert restored.status_code == 202, restored.get_json()
    assert (restored.get_json()["state"], restored.get_json()["actions"]) == ("restoring", ["stop"])
    [sent] = _restores(fake)
    assert (sent["actor_role"], sent["folder"], sent["reason"]) == (
        "STAFF",
        task.folder_name,
        "Deleted the data",
    )
    audit = AuditLog.query.filter_by(action_type="workspace_restore").one()
    assert (audit.reason, audit.details["task_id"]) == ("Deleted the data", str(task.id))
    assert str(audit.admin_id) == str(User.query.filter_by(role="admin").first().id)


def test_staff_access_names_the_alias_and_the_student_is_told(
    client,
    fake,
    queued,
    sample_challenge,
    stage,
    task,
    sample_competitor,
    sample_admin,
    tokens,
    auth_headers,
):
    admin = auth_headers(tokens.admin)
    student = auth_headers(tokens.competitor)
    env_id = _opened(client, admin, student, sample_challenge, stage, task)
    url = _ws_url(sample_challenge, env_id, sample_competitor, "staff-access")
    short = client.post(url, json={"reason": "help"}, headers=admin)
    assert (short.status_code, short.get_json()["code"]) == (422, "ERR_REASON_REQUIRED")
    opened = client.post(url, json={"reason": "The student asked for help"}, headers=admin)
    assert opened.status_code == 200, opened.get_json()
    assert opened.headers["Cache-Control"] == "no-store"
    body = opened.get_json()
    assert (bool(body["launch_token"]), body["authorize_access"]) == (True, True)
    assert body["workspace"]["staff_access"][0]["by"] == "sample_admin"
    assert "end_access" in body["workspace"]["actions"]
    sent = next(b for _, t, _, b in fake.requests if t.endswith("/staff-sessions"))
    assert (sent["subject_label"], sent["staff_external_id"]) == (
        sample_competitor.alias_id,
        str(sample_admin.id).lower(),
    )
    card = client.get(f"/api/tasks/{task.id}/environment", headers=student).get_json()
    assert card["workspace"]["staff_access"]["until"] == body["until"]
    ended = client.post(
        f"{url}/end", json={"session_id": body["session_id"]}, headers=admin
    ).get_json()
    assert (ended["staff_access"], "end_access" in ended["actions"]) == ([], False)
    card = client.get(f"/api/tasks/{task.id}/environment", headers=student).get_json()
    assert card["workspace"]["staff_access"] is None
    assert {a.action_type for a in AuditLog.query.filter_by(target_type="environment")} >= {
        "staff_access_start",
        "staff_access_end",
    }


def test_bulk_needs_the_typed_count_and_answers_per_student(
    client,
    fake,
    queued,
    sample_challenge,
    stage,
    task,
    sample_competitor,
    sample_other_competitor,
    tokens,
    auth_headers,
):
    admin = auth_headers(tokens.admin)
    env_id = _opened(client, admin, auth_headers(tokens.competitor), sample_challenge, stage, task)
    ids = [str(sample_competitor.id), str(sample_other_competitor.id)]
    url = f"{_ws_url(sample_challenge, env_id)}/bulk"
    wrong = client.post(
        url, json={"action": "stop", "user_ids": ids, "confirm_count": 1}, headers=admin
    )
    assert (wrong.status_code, wrong.get_json()["code"], wrong.get_json()["count"]) == (
        422,
        "ERR_BULK_CONFIRM_MISMATCH",
        2,
    )
    done = client.post(
        url, json={"action": "stop", "user_ids": ids, "confirm_count": 2}, headers=admin
    )
    assert done.status_code == 200, done.get_json()
    results = {r["key"]: (r["ok"], r["code"]) for r in done.get_json()["results"]}
    assert results == {ids[0]: (True, None), ids[1]: (False, "ERR_WORKSPACE_NOT_OPENED")}
    assert AuditLog.query.filter_by(action_type="workspace_stop").one().details["bulk"] is True


def _heard(pubsub):
    """Every signal received until the broker is quiet, as (kind, channel)."""
    heard = []
    while message := pubsub.get_message(ignore_subscribe_messages=True, timeout=0.3):
        heard.append((message["type"], message["channel"].decode()))
    return sorted(heard)


def test_a_workspace_action_signals_only_its_student_and_the_staff(
    client,
    fake,
    queued,
    sample_challenge,
    stage,
    task,
    sample_competitor,
    sample_other_competitor,
    tokens,
    auth_headers,
):
    admin = auth_headers(tokens.admin)
    student = auth_headers(tokens.competitor)
    env_id = _opened(client, admin, student, sample_challenge, stage, task)
    everyone = environment_channel(sample_challenge.id)
    mine = environment_channel(sample_challenge.id, sample_competitor.id)
    other = environment_channel(sample_challenge.id, sample_other_competitor.id)
    staff = environment_channel(sample_challenge.id, "*")
    pubsub = subscribe_channel(everyone, mine, other, patterns=[staff])
    try:
        own = client.post(f"/api/tasks/{task.id}/environment/restart", headers=student)
        assert own.status_code == 202, own.get_json()
        by_student = _heard(pubsub)
        fake.workspaces[Workspace.query.one().workspace_id]["operation"]["state"] = "SUCCEEDED"
        url = _ws_url(sample_challenge, env_id, sample_competitor, "restart")
        assert client.post(url, json={}, headers=admin).status_code == 202
        by_staff = _heard(pubsub)
        bulk = client.post(
            f"{_ws_url(sample_challenge, env_id)}/bulk",
            json={"action": "stop", "user_ids": [str(sample_competitor.id)], "confirm_count": 1},
            headers=admin,
        )
        assert bulk.status_code == 200, bulk.get_json()
        by_bulk = _heard(pubsub)
    finally:
        close_pubsub(pubsub)
    # The student's own channel, heard by the staff's pattern too; a bulk tells everyone
    assert by_student == by_staff == [("message", mine), ("pmessage", mine)]
    assert by_bulk == [("message", everyone)]


def test_the_live_stream_adds_a_students_own_channel_and_the_staffs_pattern(
    client, fake, db_session, sample_challenge, sample_competitor, tokens, auth_headers, monkeypatch
):
    # The stream ends the session before streaming, so the users must be committed
    db_session.commit()
    streams = []

    def stream(channel, user_id, **extra):
        streams.append((channel, extra))
        return lambda: iter([": keep-alive\n\n"])

    monkeypatch.setattr(environment_routes, "signal_stream", stream)
    everyone = environment_channel(sample_challenge.id)
    mine = environment_channel(sample_challenge.id, sample_competitor.id)
    url = f"/api/challenges/{sample_challenge.id}/environment/live"
    for token in (tokens.competitor, tokens.admin):
        response = client.get(url, headers=auth_headers(token))
        assert response.status_code == 200
        response.close()
    assert streams == [
        (everyone, {"also": [mine]}),
        (everyone, {"patterns": [f"{everyone}_user_*"]}),
    ]


def test_bulk_restarts_two_thousand_students_from_one_list_read(
    client,
    fake,
    queued,
    db_session,
    sample_challenge,
    stage,
    task,
    tokens,
    auth_headers,
    monkeypatch,
):
    admin = auth_headers(tokens.admin)
    fake.limits["events"]["max_attendance"] = 2500
    delete_cached(nanocolab_limits.LIMITS_KEY)
    nanocolab_limits.refresh_limits()
    students = [
        User(
            username=f"bulk-{n:04d}",
            password_hash="unused",
            role="competitor",
            alias_id=f"alias-{n:04d}",
            challenge_id=sample_challenge.id,
        )
        for n in range(2000)
    ]
    db_session.add_all(students)
    db_session.commit()
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    assert _publish(client, admin, sample_challenge, env_id).status_code == 200
    [external_id] = fake.events
    # As the roster would have left them, then every server up
    fake._create(external_id, [workspace_service.subject(user.id) for user in students])
    for workspace_id in list(fake.workspaces):
        fake.set_server(workspace_id, "RUNNING")
    monkeypatch.setattr(workspace_service, "LIST_FRESH_SECONDS", 3600)
    ids = [str(user.id) for user in students]
    done = client.post(
        f"{_ws_url(sample_challenge, env_id)}/bulk",
        json={"action": "restart", "user_ids": ids, "confirm_count": 2000},
        headers=admin,
    )
    assert done.status_code == 200, done.get_json()
    assert all(result["ok"] for result in done.get_json()["results"])
    assert fake.calls.count(("POST", "/v1/workspaces/{workspace_id}/restart")) == 2000
    assert AuditLog.query.filter_by(action_type="workspace_restart").count() == 2000
    listed = client.get(_ws_url(sample_challenge, env_id), headers=admin).get_json()
    rows = [row for row in listed["workspaces"] if row["username"].startswith("bulk-")]
    assert (len(rows), {row["state"] for row in rows}) == (2000, {"restarting"})
    # Two pages of 1000 rows, read once for the whole bulk and the list after it
    assert fake.calls.count(LIST_CALL) == 2


def test_workspace_actions_need_a_published_stage_and_a_registered_student(
    client,
    fake,
    queued,
    create_user,
    db_session,
    sample_challenge,
    stage,
    task,
    sample_competitor,
    tokens,
    auth_headers,
    jury_token,
):
    admin = auth_headers(tokens.admin)
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    url = _ws_url(sample_challenge, env_id, sample_competitor, "restart")
    early = client.post(url, json={}, headers=admin)
    assert (early.status_code, early.get_json()["code"]) == (409, "ERR_ENVIRONMENT_NOT_OPEN")
    assert _publish(client, admin, sample_challenge, env_id).status_code == 200
    stranger = create_user(username="stranger")
    db_session.commit()
    missing = client.post(
        _ws_url(sample_challenge, env_id, stranger, "restart"), json={}, headers=admin
    )
    assert (missing.status_code, missing.get_json()["code"]) == (404, "ERR_USER_NOT_FOUND")
    jury = client.post(url, json={}, headers=auth_headers(jury_token))
    assert jury.status_code == 403


# ── Environment images and stage choices ──


def _stage_url(challenge, stage):
    return f"/api/challenges/{challenge.id}/stages/{stage.id}"


def _set_stage(client, headers, challenge, stage, **environment):
    return client.put(
        _stage_url(challenge, stage), json={"environment": environment}, headers=headers
    )


def test_sync_builds_the_image_then_reruns_the_notebook_baselines(
    client,
    fake,
    queued,
    monkeypatch,
    sample_admin,
    sample_challenge,
    stage,
    task,
    tokens,
    auth_headers,
):
    reruns = []
    monkeypatch.setattr(
        "services.baseline_service.schedule_baseline",
        lambda rerun, user_id: reruns.append((rerun.id, user_id)),
    )
    admin = auth_headers(tokens.admin)
    body = _save(client, admin, sample_challenge, stage).get_json()
    assert (body["build"]["state"], body["build"]["digest"]) == ("WAITING", None)
    assert environment_service.sync_environment(body["id"]) == "ok"
    env = db.session.get(Environment, body["id"])
    assert env.build_state == "READY"
    assert env.image_digest.startswith("registry.test/nanocolab/environments@sha256:")
    assert fake.events[f"stage-{stage.id}"]["image_id"] == env.image_id
    assert fake.build_requests[-1]["base_image_id"] == "python-3.12"
    assert reruns == [(task.id, sample_admin.id)]
    # A built image is neither requested again nor followed by more reruns
    requests = len(fake.build_requests)
    assert environment_service.sync_environment(body["id"]) == "ok"
    assert (len(fake.build_requests), len(reruns)) == (requests, 1)


@pytest.mark.real_execution_environment
@pytest.mark.parametrize("enabled", [False, True])
def test_one_environment_path_whether_workspaces_are_on_or_off(
    enabled,
    client,
    fake,
    queued,
    monkeypatch,
    sample_challenge,
    stage,
    task,
    tokens,
    auth_headers,
):
    """Workspaces only add the event: the choice, the build and the run digest never branch."""
    monkeypatch.setattr("services.baseline_service.schedule_baseline", lambda *a: None)
    runs = []
    monkeypatch.setattr("tasks.execute_submission.apply_async", lambda *a, **k: runs.append(k))
    admin = auth_headers(tokens.admin)
    response = _set_workspace(
        client,
        admin,
        sample_challenge,
        enabled=enabled,
        python_version="3.13",
        requirements="pandas==2.3.3",
    )
    assert response.status_code == 200, response.get_json()
    env = Environment.query.filter_by(stage_id=stage.id).one()
    assert env.enabled is enabled
    assert (env.python_version, env.build_state, env.follows_default) == ("3.13", "WAITING", True)
    assert "pandas==2.3.3" in env.lock
    assert env.id in queued
    assert environment_service.sync_environment(env.id) == "ok"
    env = db.session.get(Environment, env.id)
    assert fake.build_requests[-1]["base_image_id"] == "python-3.13"
    assert env.build_state == "READY"
    assert env.image_digest.startswith("registry.test/nanocolab/environments@sha256:")
    assert (f"stage-{stage.id}" in fake.events) is enabled
    submitted = client.post(
        f"/api/tasks/{task.id}/submit",
        json={"selected_cells": [{"source": "print(1)"}]},
        headers=admin,
    )
    assert submitted.status_code == 202, submitted.get_json()
    submission = db.session.get(Submission, submitted.get_json()["submission_id"])
    assert submission.environment_digest == env.image_digest
    assert runs[-1]["args"][1]["environment_image"] == env.image_digest


def test_a_failed_build_refuses_publish_until_an_admin_retries(
    client,
    fake,
    queued,
    monkeypatch,
    sample_challenge,
    stage,
    task,
    tokens,
    auth_headers,
    jury_token,
):
    monkeypatch.setattr("services.baseline_service.schedule_baseline", lambda *a: None)
    admin = auth_headers(tokens.admin)
    fake.build_state = "BUILDING"
    env_id = _save(client, admin, sample_challenge, stage).get_json()["id"]
    assert environment_service.sync_environment(env_id) == "ok"
    env = db.session.get(Environment, env_id)
    assert env.build_state == "BUILDING"
    assert fake.events.get(f"stage-{stage.id}") is None
    fake.set_build(env.image_id, "FAILED", {"code": "BUILD_FAILED", "message": "pip failed"})
    environment_service.sync_environment(env_id)
    body = _get(client, admin, sample_challenge, stage).get_json()
    assert body["build"] == {
        "state": "FAILED",
        "error_code": "BUILD_FAILED",
        "error": "pip failed",
        "digest": None,
    }
    assert body["status"]["code"] == "ERR_ENVIRONMENT_BUILD_FAILED"
    # The jury sees the code, not nanoColab's text
    seen = _get(client, auth_headers(jury_token), sample_challenge, stage).get_json()
    assert (seen["build"]["error_code"], seen["build"]["error"]) == ("BUILD_FAILED", None)
    assert seen["status"]["message"] is None
    refused = _publish(client, admin, sample_challenge, env_id)
    assert (refused.status_code, refused.get_json()["code"]) == (
        409,
        "ERR_ENVIRONMENT_BUILD_FAILED",
    )
    # A failed build is not requested again until an admin asks
    requests = len(fake.build_requests)
    environment_service.sync_environment(env_id)
    assert len(fake.build_requests) == requests
    queued.clear()
    fake.build_state = "READY"
    url = f"/api/challenges/{sample_challenge.id}/environments/{env_id}/build"
    assert client.post(url, headers=auth_headers(jury_token)).status_code == 403
    retried = client.post(url, headers=admin)
    assert retried.status_code == 200, retried.get_json()
    assert retried.get_json()["build"]["state"] == "WAITING"
    assert queued == [env_id]
    assert AuditLog.query.filter_by(action_type="retry_build").count() == 1
    assert environment_service.sync_environment(env_id) == "ok"
    assert _publish(client, admin, sample_challenge, env_id).status_code == 200


def _bump_required(fake):
    """A Hub upgrade: every Python base now requires a newer JupyterLab."""
    for image in fake.images:
        for package in image.get("required_packages") or []:
            if package["name"] == "jupyterlab":
                package["version"] = "4.5.0"


@pytest.mark.parametrize("path", ["waiting", "retry"])
def test_a_lock_refused_for_new_required_packages_is_resolved_again_by_the_sync(
    path,
    client,
    fake,
    queued,
    monkeypatch,
    db_session,
    sample_challenge,
    stage,
    task,
    tokens,
    auth_headers,
):
    monkeypatch.setattr("services.baseline_service.schedule_baseline", lambda *a: None)
    # Before the start, so a later save derives the environment again
    _not_started(db_session, stage)
    admin = auth_headers(tokens.admin)
    if path == "retry":
        fake.build_state = "FAILED"
    env_id = _save(client, admin, sample_challenge, stage).get_json()["id"]
    if path == "retry":
        environment_service.sync_environment(env_id)
        assert db.session.get(Environment, env_id).build_state == "FAILED"
        fake.build_state = "READY"
    _bump_required(fake)
    if path == "retry":
        url = f"/api/challenges/{sample_challenge.id}/environments/{env_id}/build"
        assert client.post(url, headers=admin).status_code == 200
    assert environment_service.sync_environment(env_id) == "ok"
    env = db.session.get(Environment, env_id)
    assert env.build_state == "READY"
    assert "jupyterlab==4.5.0" in env.lock and "pandas==2.3.3" in env.lock
    # The re-resolved lock is kept: saving the same requirements again does not rebuild
    builds = len(fake.build_requests)
    saved = _set_workspace(client, admin, sample_challenge, auto_publish=True)
    assert saved.status_code == 200, saved.get_json()
    env = db.session.get(Environment, env_id)
    assert (env.build_state, env.lock.count("jupyterlab==4.5.0")) == ("READY", 1)
    assert environment_service.sync_environment(env_id) == "ok"
    assert len(fake.build_requests) == builds


def test_requirements_nanocolab_refuses_are_a_field_error(
    client, fake, queued, sample_challenge, stage, task, tokens, auth_headers
):
    fake.fail("POST", "/v1/images", "LOCK_TOO_LARGE", detail="The lock is over 512 KiB.")
    body = _set_workspace(client, auth_headers(tokens.admin), sample_challenge).get_json()
    assert (body["code"], body["field"], body["reason"]) == (
        "ERR_ENVIRONMENT_REQUIREMENTS_INVALID",
        "workspace.requirements",
        "lock_too_large",
    )
    assert Environment.query.count() == 0


def test_busy_builds_still_save_and_the_sync_asks_again(
    client, fake, queued, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    fake.fail("POST", "/v1/images", "IMAGE_BUILDS_BUSY")
    env_id = _save(client, admin, sample_challenge, stage).get_json()["id"]
    assert db.session.get(Environment, env_id).build_state == "WAITING"
    environment_service.sync_environment(env_id)
    assert db.session.get(Environment, env_id).build_state == "WAITING"
    fake.failures.clear()
    environment_service.sync_environment(env_id)
    assert db.session.get(Environment, env_id).build_state == "READY"


def test_a_passing_contact_failure_clears_while_the_image_builds(
    client, fake, queued, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    fake.build_state = "BUILDING"
    env_id = _save(client, admin, sample_challenge, stage).get_json()["id"]
    assert environment_service.sync_environment(env_id) == "ok"
    fake.fail("GET", "/v1/images/{image_id}", status=503)
    assert environment_service.sync_environment(env_id) == "problem"
    assert _get(client, admin, sample_challenge, stage).get_json()["status"]["state"] == "problem"
    fake.failures.clear()
    assert environment_service.sync_environment(env_id) == "ok"
    body = _get(client, admin, sample_challenge, stage).get_json()
    assert (body["build"]["state"], body["status"]["state"]) == ("BUILDING", "preparing")


def test_a_draft_whose_image_is_rebuilding_is_not_ready(
    client,
    db_session,
    fake,
    queued,
    monkeypatch,
    sample_challenge,
    stage,
    task,
    tokens,
    auth_headers,
):
    monkeypatch.setattr("services.baseline_service.schedule_baseline", lambda *a: None)
    admin = auth_headers(tokens.admin)
    _not_started(db_session, stage)
    env_id = _ready_environment(client, admin, sample_challenge, stage)
    assert _get(client, admin, sample_challenge, stage).get_json()["status"]["state"] == "ready"
    fake.build_state = "BUILDING"
    changed = _set_workspace(client, admin, sample_challenge, requirements="pandas==2.3.3")
    assert changed.status_code == 200, changed.get_json()
    environment_service.sync_environment(env_id)
    body = _get(client, admin, sample_challenge, stage).get_json()
    assert (body["build"]["state"], body["status"]["state"]) == ("BUILDING", "preparing")
    refused = _publish(client, admin, sample_challenge, env_id)
    assert (refused.status_code, refused.get_json()["code"]) == (503, "ERR_ENVIRONMENT_PREPARING")


def test_a_stage_takes_its_own_environment_until_published(
    client,
    fake,
    queued,
    db_session,
    sample_challenge,
    stage,
    task,
    tokens,
    auth_headers,
    jury_token,
):
    admin = auth_headers(tokens.admin)
    _not_started(db_session, stage)
    assert _set_workspace(client, admin, sample_challenge).status_code == 200
    own = {
        "use_default": False,
        "python_version": "3.13",
        "requirements": "polars==1.35.2",
        "profile_id": "cpu-standard",
    }
    assert (
        _set_stage(client, auth_headers(jury_token), sample_challenge, stage, **own).status_code
        == 403
    )
    saved = _set_stage(client, admin, sample_challenge, stage, **own)
    assert saved.status_code == 200, saved.get_json()
    env = Environment.query.filter_by(stage_id=stage.id).one()
    assert (env.follows_default, env.python_version, env.memory_gib) == (False, "3.13", 12)
    assert "polars==1.35.2" in env.lock
    # The competition's edits no longer reach the stage
    assert (
        _set_workspace(client, admin, sample_challenge, profile_id="cpu-compact").status_code == 200
    )
    db_session.refresh(env)
    assert (env.python_version, env.profile_id) == ("3.13", "cpu-standard")
    body = _get(client, admin, sample_challenge, stage).get_json()
    assert (body["follows_default"], body["requirements"]) == (False, "polars==1.35.2")
    invalid = _set_stage(client, admin, sample_challenge, stage, **{**own, "requirements": "x"})
    assert (invalid.get_json()["code"], invalid.get_json()["field"]) == (
        "ERR_ENVIRONMENT_REQUIREMENTS_INVALID",
        "environment.requirements",
    )
    back = _set_stage(client, admin, sample_challenge, stage, use_default=True)
    assert back.status_code == 200, back.get_json()
    db_session.refresh(env)
    assert (env.follows_default, env.python_version, env.profile_id) == (
        True,
        "3.12",
        "cpu-compact",
    )
    assert environment_service.sync_environment(env.id) == "ok"
    assert _publish(client, admin, sample_challenge, env.id).status_code == 200
    locked = _set_stage(client, admin, sample_challenge, stage, **own)
    assert (locked.get_json()["code"], locked.get_json()["field"]) == (
        "ERR_ENVIRONMENT_FROZEN",
        "environment.use_default",
    )


def test_the_environment_freezes_when_the_stage_starts(
    client, fake, queued, db_session, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    _not_started(db_session, stage)
    assert _set_workspace(client, admin, sample_challenge).status_code == 200
    listed = _environments(client, admin, sample_challenge).get_json()
    assert (listed["environment_locked"], listed["environments"][0]["locked"]) == (False, False)
    own = {"use_default": False, "python_version": "3.13", "requirements": "polars==1.35.2"}
    assert _set_stage(client, admin, sample_challenge, stage, **own).status_code == 200
    stage.start_time = utcnow() - timedelta(minutes=1)
    db_session.commit()
    listed = _environments(client, admin, sample_challenge).get_json()
    assert (listed["environment_locked"], listed["setting_locked"]) == (True, False)
    assert listed["environments"][0]["locked"] is True
    refused = [
        (_set_stage(client, admin, sample_challenge, stage, **own, profile_id="cpu-standard")),
        (_set_stage(client, admin, sample_challenge, stage, use_default=True)),
        (_set_workspace(client, admin, sample_challenge, requirements="pandas==2.3.3")),
    ]
    assert [(r.status_code, r.get_json()["code"], r.get_json()["field"]) for r in refused] == [
        (409, "ERR_ENVIRONMENT_FROZEN", "environment.profile_id"),
        (409, "ERR_ENVIRONMENT_FROZEN", "environment.use_default"),
        (409, "ERR_ENVIRONMENT_FROZEN", "workspace.requirements"),
    ]
    # The workspaces themselves still change until they are published
    resized = _set_workspace(client, admin, sample_challenge, workspace_gib=30)
    assert resized.status_code == 200, resized.get_json()
    env = Environment.query.filter_by(stage_id=stage.id).one()
    assert (env.workspace_gib, env.python_version) == (30, "3.13")


def test_an_emergency_freeze_before_the_start_does_not_freeze_the_environment(
    client, fake, queued, db_session, sample_challenge, stage, task, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    _not_started(db_session, stage)
    assert _set_workspace(client, admin, sample_challenge).status_code == 200
    sample_challenge.is_frozen = True
    db_session.commit()
    listed = _environments(client, admin, sample_challenge).get_json()
    assert (listed["environment_locked"], listed["environments"][0]["locked"]) == (False, False)
    own = {"use_default": False, "python_version": "3.13", "requirements": "polars==1.35.2"}
    changed = _set_stage(client, admin, sample_challenge, stage, **own)
    assert changed.status_code == 200, changed.get_json()


def test_a_frozen_environment_takes_its_first_choice_and_builds_again(
    client, fake, queued, monkeypatch, sample_challenge, stage, task, tokens, auth_headers
):
    monkeypatch.setattr("services.baseline_service.schedule_baseline", lambda *a: None)
    admin = auth_headers(tokens.admin)
    fake.build_state = "BUILDING"
    # The stage has started, but nothing was chosen before
    env_id = _save(client, admin, sample_challenge, stage).get_json()["id"]
    environment_service.sync_environment(env_id)
    env = db.session.get(Environment, env_id)
    fake.set_build(env.image_id, "FAILED", {"code": "BUILD_FAILED", "message": "pip failed"})
    environment_service.sync_environment(env_id)
    body = _get(client, admin, sample_challenge, stage).get_json()
    assert (body["locked"], body["build"]["state"]) == (True, "FAILED")
    fake.build_state = "READY"
    url = f"/api/challenges/{sample_challenge.id}/environments/{env_id}/build"
    retried = client.post(url, headers=admin)
    assert retried.status_code == 200, retried.get_json()
    assert retried.get_json()["build"]["state"] == "WAITING"
    assert environment_service.sync_environment(env_id) == "ok"
    assert db.session.get(Environment, env_id).build_state == "READY"


# ── Every competition has its setting; readiness follows the environment ──

LABELLED_FILES = json.dumps(
    [{"filename": "labels.parquet", "saved_name": "labels.parquet", "size_bytes": 1}]
)


def _create(client, admin, **extra):
    return client.post(
        "/api/challenges",
        json={
            "title": "No workspace section",
            "start_time": (utcnow() + timedelta(days=1)).isoformat(),
            "end_time": (utcnow() + timedelta(days=2)).isoformat(),
            **extra,
        },
        headers=admin,
    )


def test_a_competition_created_without_the_section_gets_the_default_environment(
    client, fake, queued, tokens, auth_headers
):
    created = _create(client, auth_headers(tokens.admin))
    assert created.status_code == 201, created.get_json()
    challenge = db.session.get(Challenge, created.get_json()["id"])
    setting = challenge.workspace_setting
    assert (setting.enabled, setting.python_version, setting.requirements) == (False, "3.12", "")
    assert setting.profile_id == fake.profiles[0]["id"]
    assert "ipykernel" in setting.lock
    env = Environment.query.filter_by(challenge_id=challenge.id).one()
    assert (env.enabled, env.python_version, env.build_state) == (False, "3.12", "WAITING")
    assert env.id in queued


@pytest.mark.real_execution_environment
@pytest.mark.parametrize("nanocolab", ["unreachable", "no_limits", "absent"])
def test_a_competition_keeps_an_unchecked_environment_until_nanocolab_checks_it(
    nanocolab, client, fake, queued, monkeypatch, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    if nanocolab == "unreachable":
        fake.fail("GET", "/v1/images", status=503)
    elif nanocolab == "no_limits":
        fake.fail("GET", "/v1/limits", status=503)
    else:
        monkeypatch.setattr(Config, "NANOCOLAB_API_URL", "")
    created = _create(client, admin)
    assert created.status_code == 201, created.get_json()
    challenge = db.session.get(Challenge, created.get_json()["id"])
    assert challenge.workspace_setting.lock is None
    assert created.get_json()["workspace"]["python_version"] == ""
    env = Environment.query.filter_by(challenge_id=challenge.id).one()
    assert (env.lock, env.build_state) == (None, "NONE")
    task = Task(challenge_id=challenge.id, title="Notebook", files=LABELLED_FILES)
    db.session.add(task)
    db.session.commit()
    # Without nanoColab the platform's own problem is the one reported
    missing = (
        "ERR_NOTEBOOK_MODE_UNAVAILABLE" if nanocolab == "absent" else "ERR_ENVIRONMENT_NOT_READY"
    )
    assert task.to_dict("admin")["problem_codes"] == [missing]
    if nanocolab == "absent":
        return
    # Saving the same empty choice once nanoColab answers checks it
    fake.failures.clear()
    saved = client.put(
        f"/api/challenges/{challenge.id}",
        json={"workspace": {"enabled": False}},
        headers=admin,
    )
    assert saved.status_code == 200, saved.get_json()
    env = db.session.get(Environment, env.id)
    assert (env.python_version, env.build_state) == ("3.12", "WAITING")
    assert "ipykernel" in env.lock


@pytest.mark.real_execution_environment
@pytest.mark.parametrize(
    ("state", "event_digest", "ready"),
    [
        (None, None, False),
        ("NONE", None, False),
        ("WAITING", None, False),
        ("BUILDING", None, False),
        ("FAILED", None, False),
        ("READY", None, True),
        ("READY", "built", True),
        ("READY", "registry.test/nanocolab/environments@sha256:" + "f" * 64, False),
        ("READY", "unchecked machine", False),
    ],
)
def test_a_notebook_task_is_ready_only_with_a_built_environment(
    state,
    event_digest,
    ready,
    client,
    db_session,
    fake,
    monkeypatch,
    sample_challenge,
    stage,
    task,
    sample_competitor,
    tokens,
    auth_headers,
):
    from services.baseline_service import queue_baseline
    from services.task_data import readiness_problems

    monkeypatch.setattr("services.notebook_mode.notebook_runs_available", lambda: True)
    if state is not None:
        env = environment_service.new_environment(
            environment_service.Owner(challenge=sample_challenge, stage=stage)
        )
        env.build_state, env.image_id = state, "env-1"
        env.image_digest = "registry.test/nanocolab/environments@sha256:" + "e" * 64
        env.event_digest = env.image_digest if event_digest == "built" else event_digest
        # A run never gets a machine nanoColab has not confirmed
        if event_digest == "unchecked machine":
            env.event_digest = None
        else:
            env.cpu_cores, env.memory_gib = 2, 8
    db_session.commit()
    codes = [] if ready else ["ERR_ENVIRONMENT_NOT_READY"]
    assert readiness_problems(task) == codes
    assert task.to_dict("admin")["problem_codes"] == codes
    status = client.get(
        f"/api/challenges/{sample_challenge.id}/my-status",
        headers=auth_headers(tokens.competitor),
    ).get_json()
    assert status["tasks"][0]["ready"] is ready
    if not ready:
        # The baseline waits for the build, whose READY reruns it, instead of failing to queue
        assert queue_baseline(task, sample_challenge, None) is None
        assert Submission.query.count() == 0


@pytest.mark.real_execution_environment
def test_task_lists_read_the_environments_once_for_every_task(
    db_session, fake, sample_challenge, stage, count_queries
):
    other = Stage(
        title="Round 2",
        challenge_id=sample_challenge.id,
        stage_number=2,
        start_time=stage.start_time,
        end_time=stage.end_time,
    )
    db_session.add(other)
    db_session.flush()

    def environment_queries(count):
        for index in range(count):
            db_session.add(
                Task(
                    challenge_id=sample_challenge.id,
                    stage_id=(stage, other)[index % 2].id,
                    title="T",
                )
            )
        db_session.commit()
        db_session.expire_all()
        with count_queries() as statements:
            rows = db.session.get(Challenge, sample_challenge.id).task_dicts("admin")
        assert all("ERR_ENVIRONMENT_NOT_READY" in row["problem_codes"] for row in rows)
        return sum("FROM environments" in statement for statement in statements)

    assert environment_queries(2) == environment_queries(6)


def test_import_carries_the_environment_choice(
    client, db_session, fake, queued, sample_challenge, tokens, auth_headers
):
    admin = auth_headers(tokens.admin)
    saved = _set_workspace(client, admin, sample_challenge, enabled=False, python_version="3.13")
    assert saved.status_code == 200, saved.get_json()
    exported = client.get(f"/api/challenges/{sample_challenge.id}/export", headers=admin)
    with zipfile.ZipFile(io.BytesIO(exported.data)) as archive:
        data = json.loads(archive.read("challenge.json"))

    def imported(payload):
        archive_bytes = io.BytesIO()
        with zipfile.ZipFile(archive_bytes, "w") as archive:
            archive.writestr("challenge.json", json.dumps(payload))
        return client.post(
            "/api/challenges/import",
            data={"file": (io.BytesIO(archive_bytes.getvalue()), "challenge.zip")},
            headers=admin,
        )

    copy = imported(data)
    assert copy.status_code == 201, copy.get_json()
    setting = db.session.get(Challenge, copy.get_json()["id"]).workspace_setting
    assert (setting.enabled, setting.python_version, setting.profile_id) == (
        False,
        "3.13",
        "cpu-compact",
    )
    assert setting.requirements == WORKSPACE["requirements"]
    assert "pandas==2.3.3" in setting.lock
    # With nanoColab down the choice is kept as exported, unchecked until an admin saves it
    fake.fail("GET", "/v1/images", status=503)
    unchecked = imported(data)
    assert unchecked.status_code == 201, unchecked.get_json()
    setting = db.session.get(Challenge, unchecked.get_json()["id"]).workspace_setting
    assert (setting.python_version, setting.lock) == ("3.13", None)
    refused = imported({key: value for key, value in data.items() if key != "workspace"})
    assert (refused.status_code, refused.get_json()["code"]) == (400, "ERR_INVALID_IMPORT_DATA")
