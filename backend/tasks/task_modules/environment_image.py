"""Pull the environment image nanoColab built, by digest, from the configured registry."""

from __future__ import annotations

import contextlib
import logging
import os
import re
import time
from typing import Any

from config import Config

logger = logging.getLogger(__name__)

# Last use of each image by this worker, so the weekly prune keeps the images in use
USE_MARKERS = "environment_images"
# <registry>/<repository>@sha256:<64 hex>: a digest names one image, so no tag can move it
_DIGEST_REFERENCE = re.compile(r"^[a-z0-9][a-z0-9._:/-]*@sha256:[0-9a-f]{64}$")


class EnvironmentImageError(Exception):
    """The image could not be used; always the platform's problem, never the student's."""


def checked_reference(reference: Any) -> str:
    """The reference when it pins a digest under ``ENVIRONMENT_REGISTRY``."""
    registry = Config.ENVIRONMENT_REGISTRY
    if not registry:
        raise EnvironmentImageError("ENVIRONMENT_REGISTRY is not set on this worker.")
    if not isinstance(reference, str) or not _DIGEST_REFERENCE.fullmatch(reference):
        raise EnvironmentImageError("The run names no environment image pinned by digest.")
    if not reference.startswith(f"{registry}/"):
        raise EnvironmentImageError(f"The environment image is not in {registry}.")
    return reference


def _auth_config() -> dict[str, str] | None:
    username = Config.ENVIRONMENT_REGISTRY_USERNAME
    path = Config.ENVIRONMENT_REGISTRY_PASSWORD_FILE
    if not username or not path:
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            password = handle.read().strip()
    except OSError as exc:
        raise EnvironmentImageError(f"The registry password file cannot be read: {exc}") from None
    return {"username": username, "password": password}


def ensure_environment_image(docker_client: Any, reference: Any) -> str:
    """Return the checked reference once the image is on this worker, pulling it if needed."""
    import docker  # type: ignore[import-untyped]

    image = checked_reference(reference)
    try:
        docker_client.images.get(image)
        return image
    except docker.errors.ImageNotFound:
        pass
    except docker.errors.APIError as exc:
        raise EnvironmentImageError(f"Docker could not look up the image: {exc}") from None
    repository, digest = image.split("@", 1)
    try:
        docker_client.images.pull(repository, tag=digest, auth_config=_auth_config())
    except docker.errors.APIError as exc:
        logger.warning("Pulling %s failed: %s", image, exc)
        raise EnvironmentImageError(f"The environment image could not be pulled: {exc}") from None
    return image


def _marker(image: str) -> str:
    return os.path.join(Config.TASK_CACHE_DIR, USE_MARKERS, image.rsplit(":", 1)[-1])


def note_use(image: str) -> None:
    path = _marker(image)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8"):
            pass
        os.utime(path)
    except OSError as exc:
        logger.warning("Could not note the use of %s: %s", image, exc)


def prune_environment_images(docker_client: Any) -> int:
    """Remove environment images this worker has not used for ENVIRONMENT_IMAGE_KEEP_DAYS."""
    import docker

    registry = Config.ENVIRONMENT_REGISTRY
    if not registry:
        return 0
    cutoff = time.time() - Config.ENVIRONMENT_IMAGE_KEEP_DAYS * 86400
    removed = 0
    for image in docker_client.images.list():
        references = [
            ref for ref in image.attrs.get("RepoDigests") or [] if ref.startswith(f"{registry}/")
        ]
        if not references:
            continue
        try:
            last_used = max(os.path.getmtime(_marker(ref)) for ref in references)
        except OSError:
            last_used = 0.0
        if last_used >= cutoff:
            continue
        try:
            # Without force, an image a container still uses stays
            docker_client.images.remove(image.id)
        except docker.errors.APIError as exc:
            logger.info("Kept environment image %s: %s", image.id, exc)
            continue
        removed += 1
        for ref in references:
            with contextlib.suppress(OSError):
                os.remove(_marker(ref))
    return removed
