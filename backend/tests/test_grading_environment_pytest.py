"""Grading in the image the task's workspaces run: metadata, the pull grant and the build."""

import base64
import json
from unittest.mock import MagicMock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from models import Environment, Submission
from tasks.task_modules import image_builder as ib
from tests.helpers.nanocolab_fake import IMAGES, install
from utils.metadata import build_submission_metadata
from utils.worker_auth import (
    build_submission_capabilities,
    issue_worker_capability,
    sign_worker_token,
)

DIGEST = IMAGES[0]["digest"]


@pytest.fixture
def fake(monkeypatch, tmp_path):
    return install(monkeypatch, tmp_path)


@pytest.fixture
def environment(db_session, sample_challenge, sample_task):
    env = Environment(
        challenge_id=sample_challenge.id,
        enabled=True,
        image_id="python-ml",
        image_digest=DIGEST,
    )
    db_session.add(env)
    db_session.commit()
    return env


@pytest.fixture
def submission(db_session, sample_challenge, sample_task, sample_competitor):
    row = Submission(
        challenge_id=sample_challenge.id,
        task_id=sample_task.id,
        user_id=sample_competitor.id,
        status="running",
        celery_task_id="attempt-grading-environment",
        code_cells="[]",
    )
    db_session.add(row)
    db_session.commit()
    return row


@pytest.fixture
def worker(monkeypatch):
    key = Ed25519PrivateKey.generate()
    private = base64.urlsafe_b64encode(key.private_bytes_raw()).decode()
    public = base64.urlsafe_b64encode(key.public_key().public_bytes_raw()).decode()
    monkeypatch.setenv("WORKER_ID", "grading-worker")
    monkeypatch.setenv("WORKER_PRIVATE_KEY", private)
    monkeypatch.setenv("WORKER_PUBLIC_KEYS_JSON", json.dumps({"grading-worker": public}))
    monkeypatch.setenv("WORKER_CAPABILITY_SECRET", "test-worker-capability-secret")
    return "grading-worker"


def _metadata(task, challenge, submission):
    return build_submission_metadata(task, challenge, submission, [], gpu_required=False)


def _grant_headers(worker, task, submission, operation="environment_pull_grant"):
    from utils.cache_utils import get_coordination_client

    get_coordination_client().set(f"worker:attempt:{submission.celery_task_id}", worker, ex=3600)
    capability = issue_worker_capability(
        worker_id=worker,
        method="GET",
        operation=operation,
        resource_type="task",
        resource_id=task.id,
        attempt_id=submission.celery_task_id,
    )
    return {"X-Worker-Token": sign_worker_token(), "X-Worker-Capability": capability}


# ── Metadata ──


def test_metadata_names_the_workspace_image(environment, sample_task, sample_challenge, submission):
    metadata = _metadata(sample_task, sample_challenge, submission)
    assert (metadata["environment_image_id"], metadata["environment_digest"]) == (
        "python-ml",
        DIGEST,
    )


def test_no_digest_without_a_synced_enabled_environment(
    db_session, environment, sample_task, sample_challenge, submission
):
    environment.image_digest = None
    db_session.commit()
    assert _metadata(sample_task, sample_challenge, submission)["environment_digest"] is None
    environment.image_digest, environment.enabled = DIGEST, False
    db_session.commit()
    assert _metadata(sample_task, sample_challenge, submission)["environment_digest"] is None


def test_the_grant_capability_is_issued_only_with_a_digest(
    environment, sample_task, sample_challenge, submission, worker
):
    metadata = _metadata(sample_task, sample_challenge, submission)
    assert "environment_pull_grant" in build_submission_capabilities(metadata, worker)
    metadata["environment_digest"] = None
    assert "environment_pull_grant" not in build_submission_capabilities(metadata, worker)


def test_a_claiming_worker_gets_the_grant_capability(
    client, db_session, redis_flush, environment, submission, worker
):
    def claim():
        response = client.post(
            f"/api/worker/capabilities/{submission.id}",
            json={"attempt_id": submission.celery_task_id},
            headers={"X-Worker-Token": sign_worker_token()},
        )
        assert response.status_code == 200, response.get_json()
        return response.get_json()["capabilities"]

    assert "environment_pull_grant" in claim()
    environment.enabled = False
    db_session.commit()
    assert "environment_pull_grant" not in claim()


# ── Pull grant route ──


def test_worker_gets_a_pull_grant(
    client, redis_flush, fake, environment, sample_task, submission, worker
):
    response = client.get(
        f"/api/worker/tasks/{sample_task.id}/environment-grant",
        headers=_grant_headers(worker, sample_task, submission),
    )
    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    assert (body["digest"], body["password"]) == (DIGEST, "short-lived-token")
    assert fake.pull_grants == ["python-ml"]


def test_the_grant_needs_its_own_capability(
    client, redis_flush, fake, environment, sample_task, submission, worker
):
    response = client.get(
        f"/api/worker/tasks/{sample_task.id}/environment-grant",
        headers=_grant_headers(worker, sample_task, submission, operation="task_file"),
    )
    assert response.status_code == 401
    assert fake.pull_grants == []


def test_no_grant_without_a_workspace_image(
    client, db_session, redis_flush, fake, environment, sample_task, submission, worker
):
    environment.enabled = False
    db_session.commit()
    response = client.get(
        f"/api/worker/tasks/{sample_task.id}/environment-grant",
        headers=_grant_headers(worker, sample_task, submission),
    )
    assert (response.status_code, response.get_json()["code"]) == (
        404,
        "ERR_ENVIRONMENT_NOT_ENABLED",
    )


# ── Image builder ──


def _build_metadata(**overrides):
    metadata = {
        "task_id": 42,
        "base_docker_image": "python:3.10-slim",
        "pip_requirements": "lightgbm==4.5.0",
        "apt_packages": "libgomp1",
        "task_files": [],
        "custom_eval_code": "",
        "_main_server_url": "https://bench.test",
        "_worker_metadata": {"main_server_url": "https://bench.test"},
    }
    metadata.update(overrides)
    return metadata


def test_a_digest_replaces_the_task_packages_in_the_tag():
    plain = ib.task_image_tag(_build_metadata())
    pinned = ib.task_image_tag(_build_metadata(environment_digest=DIGEST))
    assert plain != pinned
    # The task's own packages no longer matter once the workspace image is pinned
    assert pinned == ib.task_image_tag(
        _build_metadata(environment_digest=DIGEST, pip_requirements="", apt_packages="")
    )


@pytest.fixture
def docker(mocker, tmp_path):
    mocker.patch.object(ib, "TASK_IMAGES_DIR", str(tmp_path))
    mocker.patch.object(ib, "_check_build_disk_space", return_value=True)
    mocker.patch.object(ib, "_image_exists", return_value=False)
    mocker.patch.object(ib, "worker_request_headers", return_value={})
    reported = mocker.patch.object(ib, "_report_build_error")
    client = MagicMock()
    mocker.patch.object(ib, "_get_client", return_value=client)
    build = mocker.patch.object(ib, "_run_docker_build", return_value=(0, "", "", False))
    return {"client": client, "build": build, "reported": reported, "dir": tmp_path}


def _grant(mocker, digest=DIGEST, status=200):
    response = MagicMock(status_code=status)
    response.json.return_value = {
        "digest": digest,
        "registry": "registry.test",
        "username": "oauth2accesstoken",
        "password": "short-lived-token",
    }
    return mocker.patch.object(ib.requests, "get", return_value=response)


def test_the_build_starts_from_the_pulled_workspace_image(docker, mocker):
    get = _grant(mocker)
    assert ib._do_build(_build_metadata(environment_digest=DIGEST)) is True
    assert get.call_args.args[0] == "https://bench.test/api/worker/tasks/42/environment-grant"
    repository, sha = DIGEST.split("@")
    docker["client"].images.pull.assert_called_once_with(
        repository,
        tag=sha,
        auth_config={"username": "oauth2accesstoken", "password": "short-lived-token"},
    )
    dockerfile = (docker["dir"] / "task_42" / "Dockerfile").read_text()
    assert dockerfile.splitlines()[:2] == [f"FROM {DIGEST}", "USER root"]
    assert "pip install" not in dockerfile and "apt-get" not in dockerfile


def test_a_changed_workspace_image_fails_the_build(docker, mocker):
    _grant(mocker, digest=IMAGES[1]["digest"])
    assert ib._do_build(_build_metadata(environment_digest=DIGEST)) is False
    docker["client"].images.pull.assert_not_called()
    docker["build"].assert_not_called()
    assert "changed" in docker["reported"].call_args.args[1]


def test_registry_credentials_never_travel_over_plain_http(docker, mocker):
    get = _grant(mocker)
    metadata = _build_metadata(environment_digest=DIGEST, _main_server_url="http://bench.test")
    assert ib._do_build(metadata) is False
    get.assert_not_called()
    assert "plain HTTP" in docker["reported"].call_args.args[1]


def test_an_unpinned_digest_is_refused(docker, mocker):
    get = _grant(mocker)
    assert ib._do_build(_build_metadata(environment_digest="python:3.12")) is False
    get.assert_not_called()


def test_without_a_digest_the_task_packages_are_installed(docker):
    assert ib._do_build(_build_metadata()) is True
    dockerfile = (docker["dir"] / "task_42" / "Dockerfile").read_text()
    assert dockerfile.startswith("FROM python:3.10-slim\n")
    assert "USER root" not in dockerfile
    assert "pip install" in dockerfile and "libgomp1" in dockerfile
    docker["client"].images.pull.assert_not_called()
