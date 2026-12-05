"""Tests for pulling environment images by digest and pruning the ones no longer used."""

import os
import time
from unittest.mock import MagicMock

import pytest
from docker.errors import APIError, ImageNotFound

from config import Config
from tasks.task_modules import environment_image as images

REGISTRY = "registry.test/nanocolab"
IMAGE = f"{REGISTRY}/environments@sha256:" + "a" * 64


@pytest.fixture(autouse=True)
def _registry(monkeypatch, tmp_path):
    monkeypatch.setattr(Config, "ENVIRONMENT_REGISTRY", REGISTRY)
    monkeypatch.setattr(Config, "ENVIRONMENT_REGISTRY_USERNAME", "")
    monkeypatch.setattr(Config, "ENVIRONMENT_REGISTRY_PASSWORD_FILE", "")
    monkeypatch.setattr(Config, "TASK_CACHE_DIR", str(tmp_path))


@pytest.mark.parametrize(
    "reference",
    [
        None,
        "python:3.12-slim",
        f"{REGISTRY}/environments:latest",
        f"{REGISTRY}/environments@sha256:" + "a" * 63,
        "other.registry/nanocolab/environments@sha256:" + "a" * 64,
        f"{REGISTRY}evil/environments@sha256:" + "a" * 64,
    ],
)
def test_only_a_digest_under_the_configured_registry_is_run(reference):
    with pytest.raises(images.EnvironmentImageError):
        images.checked_reference(reference)


def test_a_worker_without_a_registry_runs_no_notebook(monkeypatch):
    monkeypatch.setattr(Config, "ENVIRONMENT_REGISTRY", "")
    with pytest.raises(images.EnvironmentImageError, match="ENVIRONMENT_REGISTRY"):
        images.checked_reference(IMAGE)


def test_an_image_already_on_the_worker_is_not_pulled():
    client = MagicMock()
    assert images.ensure_environment_image(client, IMAGE) == IMAGE
    client.images.pull.assert_not_called()


def test_a_missing_image_is_pulled_by_its_digest(monkeypatch, tmp_path):
    secret = tmp_path / "registry-password"
    secret.write_text("s3cret\n")
    monkeypatch.setattr(Config, "ENVIRONMENT_REGISTRY_USERNAME", "puller")
    monkeypatch.setattr(Config, "ENVIRONMENT_REGISTRY_PASSWORD_FILE", str(secret))
    client = MagicMock()
    client.images.get.side_effect = ImageNotFound("missing")
    assert images.ensure_environment_image(client, IMAGE) == IMAGE
    client.images.pull.assert_called_once_with(
        f"{REGISTRY}/environments",
        tag="sha256:" + "a" * 64,
        auth_config={"username": "puller", "password": "s3cret"},
    )


def test_a_failed_pull_is_the_platforms_problem():
    client = MagicMock()
    client.images.get.side_effect = ImageNotFound("missing")
    client.images.pull.side_effect = APIError("unauthorized")
    with pytest.raises(images.EnvironmentImageError, match="could not be pulled"):
        images.ensure_environment_image(client, IMAGE)


def _image(image_id, *references):
    image = MagicMock(id=image_id)
    image.attrs = {"RepoDigests": list(references)}
    return image


def test_prune_removes_only_environment_images_unused_for_the_keep_days(monkeypatch):
    monkeypatch.setattr(Config, "ENVIRONMENT_IMAGE_KEEP_DAYS", 14)
    recent = f"{REGISTRY}/environments@sha256:" + "b" * 64
    old = f"{REGISTRY}/environments@sha256:" + "c" * 64
    images.note_use(recent)
    images.note_use(old)
    month_ago = time.time() - 30 * 86400
    os.utime(images._marker(old), (month_ago, month_ago))
    client = MagicMock()
    client.images.list.return_value = [
        _image("recent", recent),
        _image("old", old),
        _image("never-used", f"{REGISTRY}/environments@sha256:" + "d" * 64),
        _image("other", "python@sha256:" + "e" * 64),
    ]
    assert images.prune_environment_images(client) == 2
    removed = [call.args[0] for call in client.images.remove.call_args_list]
    assert removed == ["old", "never-used"]
    assert not os.path.exists(images._marker(old))
    assert os.path.exists(images._marker(recent))


def test_prune_keeps_an_image_a_container_still_uses():
    client = MagicMock()
    client.images.list.return_value = [_image("busy", IMAGE)]
    client.images.remove.side_effect = APIError("conflict: image is in use")
    assert images.prune_environment_images(client) == 0
