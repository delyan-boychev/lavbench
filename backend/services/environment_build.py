"""The environment nanoColab builds: Python bases, the checked lock, and the build's state."""

from __future__ import annotations

import logging
from typing import Any

from flask import Response

from models import Environment
from services.environment_resolver import (
    RequirementsError,
    normalized_requirements,
    parse_requirements,
    resolve_lock,
)
from services.nanocolab_client import NanoColabClient, NanoColabError
from services.nanocolab_problems import nanocolab_error
from utils.error_utils import err, with_retry_after

logger = logging.getLogger(__name__)

ErrorResult = tuple[Response, int]

NONE = "NONE"
WAITING = "WAITING"
READY = "READY"
FAILED = "FAILED"
# nanoColab's states on the way to READY or FAILED
BUILDING_STATES = frozenset({"QUEUED", "BUILDING", "TESTING"})
ACTIVE_STATES = BUILDING_STATES | {WAITING}
# nanoColab's lock refusals with their own reason; the rest share lock_refused
LOCK_REASONS = {"LOCK_TOO_LARGE": "lock_too_large", "LOCK_TORCH_INDEX": "torch_index"}
RESOLVE_RETRY_SECONDS = 30


def minor_version(python: str) -> str:
    """``3.12.16`` -> ``3.12``."""
    return ".".join(python.split(".")[:2])


def python_bases(images: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """nanoColab's Python bases, the default (its first) first, one per minor version."""
    bases: list[dict[str, Any]] = []
    seen: set[str] = set()
    for image in images:
        python = str(image.get("python") or "")
        if image.get("kind") != "python" or not python or not image.get("image_id"):
            continue
        version = minor_version(python)
        if version in seen:
            continue
        seen.add(version)
        bases.append(
            {
                "version": version,
                "python": python,
                "image_id": str(image["image_id"]),
                "name": str(image.get("name") or f"Python {version}"),
                "default": not bases,
                "required_packages": [
                    {"name": str(p["name"]), "version": str(p["version"])}
                    for p in image.get("required_packages") or []
                    if isinstance(p, dict) and p.get("name") and p.get("version")
                ],
            }
        )
    return bases


def requirements_error(exc: RequirementsError, field: str) -> ErrorResult:
    if exc.unavailable:
        result = err(
            "ERR_ENVIRONMENT_RESOLVE_UNAVAILABLE", 503, reason=exc.reason, detail=exc.detail
        )
        return with_retry_after(result, RESOLVE_RETRY_SECONDS)
    return err(
        "ERR_ENVIRONMENT_REQUIREMENTS_INVALID", 422, field=f"{field}requirements", **exc.fields()
    )


def _lock_refused(exc: NanoColabError, field: str) -> ErrorResult:
    problem = exc.problem
    package = problem.get("package")
    line = problem.get("line")
    fields: dict[str, Any] = {
        "reason": LOCK_REASONS.get(exc.code or "", "lock_refused"),
        "detail": (exc.message or "")[:500],
    }
    if isinstance(package, str) and package:
        fields["package"] = package
    if type(line) is int:
        fields["line"] = line
    return err("ERR_ENVIRONMENT_REQUIREMENTS_INVALID", 422, field=f"{field}requirements", **fields)


def python_version_error(bases: list[dict[str, Any]], field: str) -> ErrorResult:
    allowed = ", ".join(base["version"] for base in bases)
    return err(
        "ERR_INVALID_PYTHON_VERSION",
        422,
        message=f"Choose one of the offered Python versions: {allowed}.",
        field=f"{field}python_version",
        allowed=allowed,
    )


def prepare(
    python_version: str, requirements: str, *, field: str, name: str, actor: str
) -> dict[str, Any] | ErrorResult:
    """Check the requirements and ask nanoColab to build them; nothing is stored here.

    The lock is resolved here, then checked by nanoColab's own parser when it accepts the
    build, so a saved environment always passed both. Returns ``python_version``,
    ``requirements``, ``lock`` and nanoColab's ``image``, which is None while its builds are
    busy (the sync requests it later).
    """
    text = normalized_requirements(requirements)
    try:
        pins = parse_requirements(text)
    except RequirementsError as exc:
        return requirements_error(exc, field)
    client = NanoColabClient.from_config()
    if client is None:
        return err("ERR_NANOCOLAB_UNAVAILABLE", 503)
    try:
        bases = python_bases(client.catalog()["images"])
    except NanoColabError as exc:
        return nanocolab_error(exc)
    version = python_version or (bases[0]["version"] if bases else "")
    base = next((b for b in bases if b["version"] == version), None)
    if base is None:
        return python_version_error(bases, field)
    required = [(p["name"], p["version"]) for p in base["required_packages"]]
    try:
        lock = resolve_lock(pins, required, version)
    except RequirementsError as exc:
        return requirements_error(exc, field)
    image: dict[str, Any] | None = None
    try:
        image = client.request_image(base["image_id"], lock, name, actor)
    except NanoColabError as exc:
        if exc.code == "IMAGE_BUILDS_BUSY":
            # The lock passed nanoColab's parser before its build limit was checked
            image = None
        elif exc.status == 422 and (exc.code or "").startswith("LOCK_"):
            return _lock_refused(exc, field)
        elif exc.code == "PYTHON_BASE_UNKNOWN":
            return python_version_error(bases, field)
        else:
            return nanocolab_error(exc)
    return {"python_version": version, "requirements": text, "lock": lock, "image": image}


def apply_image(env: Environment, image: dict[str, Any] | None) -> bool:
    """Take nanoColab's answer for the environment's build; True when it just became READY."""
    if image is None:
        env.build_state = WAITING
        return False
    was_ready = env.build_state == READY and bool(env.image_digest)
    state = str(image.get("build_state") or "")
    env.image_id = str(image.get("image_id") or env.image_id)[:63]
    if state == READY and image.get("digest"):
        env.build_state = READY
        env.image_digest = str(image["digest"])[:500]
        env.build_error_code = env.build_error = None
        return not was_ready
    env.image_digest = None
    if state == FAILED:
        reported = image.get("error")
        error: dict[str, Any] = reported if isinstance(reported, dict) else {}
        env.build_state = FAILED
        env.build_error_code = str(error.get("code") or "BUILD_FAILED")[:64]
        env.build_error = str(error.get("message") or "")[:1000] or None
    else:
        env.build_state = state if state in BUILDING_STATES else WAITING
        env.build_error_code = env.build_error = None
    return False


def ensure_image(env: Environment, client: NanoColabClient, name: str, actor: str) -> bool:
    """Request or follow the environment's build; True when it just became READY.

    A failed build stays failed until an admin asks again, since nanoColab rebuilds a
    failed environment on every request.
    """
    if not env.lock or env.build_state in (NONE, FAILED):
        return False
    if env.build_state == READY and env.image_digest:
        return False
    try:
        if env.build_state in BUILDING_STATES and env.image_id:
            return apply_image(env, client.get_image(env.image_id))
        bases = python_bases(client.catalog()["images"])
        base = next((b for b in bases if b["version"] == env.python_version), None)
        if base is None:
            env.build_state = FAILED
            env.build_error_code = "PYTHON_BASE_UNKNOWN"
            env.build_error = f"nanoColab no longer offers Python {env.python_version}."
            return False
        return apply_image(env, client.request_image(base["image_id"], env.lock, name, actor))
    except NanoColabError as exc:
        if exc.code == "IMAGE_BUILDS_BUSY":
            env.build_state = WAITING
            return False
        if exc.code == "IMAGE_NOT_FOUND":
            # nanoColab no longer knows it; the next sync asks again
            env.build_state = WAITING
            return False
        if exc.status == 422 or exc.code == "PYTHON_BASE_UNKNOWN":
            env.build_state = FAILED
            env.build_error_code = (exc.code or "BUILD_FAILED")[:64]
            env.build_error = (exc.message or "")[:1000] or None
            return False
        raise
