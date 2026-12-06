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
from utils.image_digest import pins_a_digest

logger = logging.getLogger(__name__)

ErrorResult = tuple[Response, int]

NONE = "NONE"
WAITING = "WAITING"
READY = "READY"
FAILED = "FAILED"
# nanoColab's states on the way to READY or FAILED
BUILDING_STATES = frozenset({"QUEUED", "BUILDING", "TESTING"})
ACTIVE_STATES = BUILDING_STATES | {WAITING}
# nanoColab no longer has the image: its GET answers IMAGE_NOT_FOUND, an event PUT IMAGE_UNKNOWN
IMAGE_LOST = frozenset({"IMAGE_NOT_FOUND", "IMAGE_UNKNOWN"})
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


def _required(base: dict[str, Any]) -> list[tuple[str, str]]:
    return [(p["name"], p["version"]) for p in base["required_packages"]]


def prepare(
    python_version: str, requirements: str, *, field: str, name: str, actor: str
) -> dict[str, Any] | ErrorResult:
    """Check the requirements and ask nanoColab to build them; nothing is stored here.

    The lock is resolved here, then checked by nanoColab's own parser when it accepts the
    build, so a saved environment always passed both. The sync follows the build, which has
    the same image id for the same lock. Returns ``python_version``, ``requirements`` and
    ``lock``.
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
    try:
        lock = resolve_lock(pins, _required(base), version)
    except RequirementsError as exc:
        return requirements_error(exc, field)
    try:
        client.request_image(base["image_id"], lock, name, actor)
    except NanoColabError as exc:
        if exc.status == 422 and (exc.code or "").startswith("LOCK_"):
            return _lock_refused(exc, field)
        if exc.code == "PYTHON_BASE_UNKNOWN":
            return python_version_error(bases, field)
        # The lock passed nanoColab's parser before its build limit was checked
        if exc.code != "IMAGE_BUILDS_BUSY":
            return nanocolab_error(exc)
    return {"python_version": version, "requirements": text, "lock": lock}


def row_for_update(env: Environment) -> Environment:
    """The environment read again with its row locked until the commit, so writers take turns."""
    locked: Environment = (
        Environment.query.filter_by(id=env.id).with_for_update().populate_existing().one()
    )
    return locked


def _build_error(state: str, image: dict[str, Any]) -> dict[str, Any] | None:
    """The build's error, or None while it is still on its way."""
    if state == FAILED:
        reported = image.get("error")
        return reported if isinstance(reported, dict) else {}
    if state == READY:
        # No worker runs an image that is not pinned by digest
        digest = str(image.get("digest") or "")[:200]
        return {"code": "INVALID_DIGEST", "message": f"nanoColab reported no digest: {digest!r}"}
    return None


def reset_build(env: Environment) -> None:
    """Forget the image, so the next sync asks nanoColab to build the stored lock."""
    env.image_id, env.image_digest, env.event_digest = "", None, None
    env.build_state = WAITING if env.lock else NONE
    env.build_error_code = env.build_error = None


def rebuild_lost_image(env: Environment, reason: str) -> None:
    """An unpublished environment whose image nanoColab no longer has, or runs under another
    digest, builds again; ``reason`` is the sync problem that records it."""
    logger.warning("Environment %s builds its image again: %s", env.id, reason)
    reset_build(env)
    env.sync_error = reason[:500]


def apply_image(env: Environment, image: dict[str, Any]) -> bool:
    """Take nanoColab's answer for the environment's build; True when it just became READY."""
    state = str(image.get("build_state") or "")
    env.image_id = str(image.get("image_id") or env.image_id)[:63]
    if state == READY and pins_a_digest(image.get("digest")):
        env.build_state = READY
        env.image_digest = str(image["digest"])
        env.build_error_code = env.build_error = None
        return True
    env.image_digest = None
    error = _build_error(state, image)
    if error is not None:
        env.build_state = FAILED
        env.build_error_code = str(error.get("code") or "BUILD_FAILED")[:64]
        env.build_error = str(error.get("message") or "")[:1000] or None
    else:
        env.build_state = state if state in BUILDING_STATES else WAITING
        env.build_error_code = env.build_error = None
    return False


def _apply_refusal(env: Environment, exc: NanoColabError) -> None:
    """A refused build request: ask again later, fail the build, or raise to the sync."""
    if exc.code == "IMAGE_BUILDS_BUSY":
        env.build_state = WAITING
        return
    if exc.code in IMAGE_LOST:
        rebuild_lost_image(env, exc.message or "nanoColab no longer has the image.")
        return
    if exc.status == 422 or exc.code == "PYTHON_BASE_UNKNOWN":
        env.build_state = FAILED
        env.build_error_code = (exc.code or "BUILD_FAILED")[:64]
        env.build_error = (exc.message or "")[:1000] or None
        return
    raise exc


def _relock_failed(env: Environment, exc: RequirementsError) -> None:
    if exc.unavailable:
        # The package index could not be asked: the next sync resolves again
        env.build_state = WAITING
        env.sync_error = f"The requirements could not be resolved again: {exc.detail}"[:500]
        return
    env.build_state = FAILED
    env.build_error_code = f"REQUIREMENTS_{exc.reason.upper()}"[:64]
    env.build_error = exc.detail[:1000] or None


def _ask_for_image(
    env: Environment, client: NanoColabClient, name: str, actor: str
) -> tuple[dict[str, Any], str]:
    """nanoColab's answer, and the lock it answered for."""
    lock = str(env.lock)
    if env.build_state in BUILDING_STATES and env.image_id:
        return client.get_image(env.image_id), lock
    bases = python_bases(client.catalog()["images"])
    base = next((b for b in bases if b["version"] == env.python_version), None)
    if base is None:
        message = f"nanoColab no longer offers Python {env.python_version}."
        failed = {
            "build_state": FAILED,
            "error": {"code": "PYTHON_BASE_UNKNOWN", "message": message},
        }
        return failed, lock
    try:
        return client.request_image(base["image_id"], lock, name, actor), lock
    except NanoColabError as exc:
        if exc.code != "LOCK_REQUIRED_PACKAGE":
            raise
    # nanoColab's required packages changed since the lock was resolved: resolve it once more
    pins = parse_requirements(env.requirements)
    lock = resolve_lock(pins, _required(base), env.python_version)
    return client.request_image(base["image_id"], lock, name, actor), lock


def ensure_image(env: Environment, client: NanoColabClient, name: str, actor: str) -> bool:
    """Request or follow the environment's build; True when it just became READY.

    A failed build stays failed until an admin asks again, since nanoColab rebuilds a
    failed environment on every request. A lock nanoColab refuses for its changed required
    packages is resolved again and kept. The answer is applied with the row locked, and
    dropped when an admin changed the requirements during the call; the caller commits.
    """
    if not env.lock or env.build_state in (NONE, FAILED):
        return False
    if env.build_state == READY and env.image_digest:
        return False
    lock = env.lock
    answer: dict[str, Any] | NanoColabError | RequirementsError
    try:
        answer, asked = _ask_for_image(env, client, name, actor)
    except (NanoColabError, RequirementsError) as exc:
        answer, asked = exc, lock
    if row_for_update(env).lock != lock:
        return False
    env.lock = asked
    if isinstance(answer, RequirementsError):
        _relock_failed(env, answer)
        return False
    if isinstance(answer, NanoColabError):
        _apply_refusal(env, answer)
        return False
    return apply_image(env, answer)
