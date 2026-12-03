"""Custom environments built by nanoColab: a catalog base plus libraries, per competition or stage.

A READY build replaces the workspace setting's image in the environments it covers: the
competition's build covers every stage without its own, and a stage's build covers that stage.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any

import requests
from flask import Response
from packaging.version import InvalidVersion, Version

from models import Challenge, EnvironmentBuild, Stage, Task, db
from models.environment_build import COMPETITION_SCOPE
from services import environment_service as envs
from services.audit_service import log_action
from services.nanocolab_client import NanoColabClient, NanoColabError
from utils.error_utils import err

logger = logging.getLogger(__name__)

ErrorResult = tuple[Response, int]
ACTIVE_STATES = frozenset({"QUEUED", "RESOLVING", "BUILDING", "TESTING"})
REQUIREMENT = re.compile(
    r"^([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*(?:\[[^\]]*\])?\s*"
    r"(?:==\s*([0-9][0-9A-Za-z.]*))?\s*(?:[;<>=!~].*)?$"
)
PYPI_URL = "https://pypi.org/pypi/{name}/json"
PYPI_TIMEOUT = 5.0
PYPI_CACHE_SECONDS = 3600
PYPI_VERSIONS = 15
_pypi_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}


class PackageLookupError(Exception):
    """PyPI could not be asked."""


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def scope_for(stage: Stage | None) -> str:
    return COMPETITION_SCOPE if stage is None else str(stage.id)


def find(challenge_id: Any, stage: Stage | None) -> EnvironmentBuild | None:
    build: EnvironmentBuild | None = EnvironmentBuild.query.filter_by(
        challenge_id=challenge_id, scope=scope_for(stage)
    ).first()
    return build


def effective(owner: envs.Owner) -> EnvironmentBuild | None:
    """The build an environment runs: its stage's own, else the competition's."""
    if owner.stage is not None:
        own = find(owner.challenge.id, owner.stage)
        if own is not None:
            return own
    return find(owner.challenge.id, None)


def ready_image(owner: envs.Owner) -> str | None:
    """The nanoColab image of the owner's READY build, or None to use the setting's image."""
    build = effective(owner)
    return build.image_id if build is not None and build.ready else None


def owners_using(challenge: Challenge, stage: Stage | None) -> list[envs.Owner]:
    """The environments a build at this level covers."""
    if stage is not None:
        return [envs.Owner(challenge=challenge, stage=stage)]
    return [
        owner
        for owner in envs.workspace_owners(challenge)
        if owner.stage is None or find(challenge.id, owner.stage) is None
    ]


def is_locked(challenge: Challenge, stage: Stage | None) -> bool:
    """A published environment uses this level's build, so nanoColab no longer takes a change."""
    for owner in owners_using(challenge, stage):
        env = owner.environment()
        if env is not None and env.is_published:
            return True
    return False


def base_images() -> list[dict[str, Any]] | ErrorResult:
    catalog = envs.workspace_catalog()
    if isinstance(catalog, tuple):
        return catalog
    images: list[dict[str, Any]] = catalog["images"]
    return images


def suggestions(challenge: Challenge) -> list[dict[str, Any]]:
    """Libraries the competition's tasks already list in their grading requirements."""
    found: dict[str, dict[str, Any]] = {}
    for task in Task.query.filter_by(challenge_id=challenge.id).all():
        for raw in (task.pip_requirements or "").splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line or line.startswith("-") or "://" in line or " @ " in line:
                continue
            match = REQUIREMENT.match(line)
            if not match:
                continue
            name = normalize(match.group(1))
            entry = found.setdefault(name, {"name": name, "version": match.group(2), "tasks": []})
            if task.title not in entry["tasks"]:
                entry["tasks"].append(task.title)
    return sorted(found.values(), key=lambda item: item["name"])


def _apply_image(build: EnvironmentBuild, image: dict[str, Any]) -> None:
    build.image_id = image["image_id"]
    build.build_state = image.get("build_state") or "READY"
    build.accelerator = image.get("accelerator") or "cpu"
    build.digest = image.get("digest")
    build.resolved_packages = image.get("packages") or []
    error = image.get("error") or {}
    build.error_code = error.get("code")
    message = error.get("message")
    build.error_message = str(message)[:1000] if message else None


def _request_error(exc: NanoColabError) -> ErrorResult:
    detail = exc.detail if isinstance(exc.detail, dict) else {}
    if exc.status == 422 and detail.get("code") == "PACKAGE_ALIAS":
        return err(
            "ERR_PACKAGE_ALIAS",
            422,
            package=str(detail.get("package") or ""),
            suggestion=str(detail.get("suggestion") or ""),
        )
    if exc.status == 422:
        return err("ERR_INVALID_PACKAGES", 422)
    if exc.status == 404:
        return err("ERR_INVALID_WORKSPACE_IMAGE", 422)
    if exc.status == 429:
        return err("ERR_ENVIRONMENT_BUSY", 429)
    return err("ERR_NANOCOLAB_UNAVAILABLE", 503)


def _audit(actor_id: Any, action: str, challenge_id: Any, details: dict[str, Any]) -> None:
    log_action(
        admin_id=actor_id,
        action_type=action,
        target_type="environment_build",
        target_id=challenge_id,
        details=details,
    )


def save(
    challenge: Challenge,
    stage: Stage | None,
    base_image_id: str,
    packages: list[dict[str, Any]],
    apt_packages: list[str],
    actor_id: Any,
) -> EnvironmentBuild | ErrorResult:
    """Ask nanoColab to build the base plus libraries; a bare base is READY at once."""
    client = NanoColabClient.from_config()
    if client is None:
        return err("ERR_NANOCOLAB_UNAVAILABLE", 503)
    if is_locked(challenge, stage):
        return err("ERR_ENVIRONMENT_LOCKED", 409)
    bases = base_images()
    if isinstance(bases, tuple):
        return bases
    base = next((image for image in bases if image.get("image_id") == base_image_id), None)
    if base is None:
        return err("ERR_INVALID_WORKSPACE_IMAGE", 422)
    if packages or apt_packages:
        try:
            image = client.request_image(
                {
                    "base_image_id": base_image_id,
                    "name": f"{challenge.title}"[:100] or "Environment",
                    "packages": packages,
                    "apt_packages": apt_packages,
                    "actor": f"user-{actor_id}",
                }
            )
        except NanoColabError as exc:
            return _request_error(exc)
    else:
        image = {**base, "build_state": "READY", "error": None}
    build = find(challenge.id, stage)
    if build is None:
        build = EnvironmentBuild(
            challenge_id=challenge.id,
            stage_id=stage.id if stage else None,
            scope=scope_for(stage),
        )
        db.session.add(build)
    build.base_image_id = base_image_id
    build.packages = packages
    build.apt_packages = apt_packages
    build.updated_by = actor_id
    _apply_image(build, image)
    _audit(
        actor_id,
        "update",
        challenge.id,
        {
            "scope": build.scope,
            "base_image_id": base_image_id,
            "packages": len(packages),
            "apt_packages": len(apt_packages),
            "image_id": build.image_id,
        },
    )
    db.session.commit()
    if build.ready:
        envs.apply_workspace_setting(challenge)
    return build


def refresh(build: EnvironmentBuild) -> bool:
    """Ask nanoColab about a build still in progress; True when its state changed."""
    if build.build_state not in ACTIVE_STATES:
        return False
    client = NanoColabClient.from_config()
    if client is None:
        return False
    try:
        image = client.get_image(build.image_id)
    except NanoColabError as exc:
        logger.warning("Environment build %s refresh failed: %s", build.id, exc.status)
        return False
    before = build.build_state
    _apply_image(build, image)
    db.session.commit()
    if build.ready and before != "READY":
        envs.apply_workspace_setting(db.get_or_404(Challenge, build.challenge_id))
    return bool(build.build_state != before)


def refresh_active() -> int:
    """Refresh every build nanoColab is still working on, for the sync beat."""
    active = EnvironmentBuild.query.filter(EnvironmentBuild.build_state.in_(ACTIVE_STATES)).all()
    return sum(1 for build in active if refresh(build))


def remove_override(challenge: Challenge, stage: Stage, actor_id: Any) -> ErrorResult | None:
    """Make the stage use the competition's build again."""
    build = find(challenge.id, stage)
    if build is None:
        return None
    if is_locked(challenge, stage):
        return err("ERR_ENVIRONMENT_LOCKED", 409)
    db.session.delete(build)
    _audit(actor_id, "delete", challenge.id, {"scope": str(stage.id)})
    db.session.commit()
    envs.apply_workspace_setting(challenge)
    return None


# ── Hugging Face models and datasets ──


def _hf_error(exc: NanoColabError) -> ErrorResult:
    if exc.status == 404:
        return err("ERR_HF_NOT_FOUND", 404)
    if exc.status == 422:
        return err("ERR_HF_GATED", 422)
    return err("ERR_NANOCOLAB_UNAVAILABLE", 503)


def resolve_hf(kind: str, repo_id: str) -> dict[str, Any] | ErrorResult:
    """Pin a public model or dataset to its current commit; nothing is downloaded."""
    client = NanoColabClient.from_config()
    if client is None:
        return err("ERR_NANOCOLAB_UNAVAILABLE", 503)
    try:
        return client.resolve_hf_asset(kind, repo_id)
    except NanoColabError as exc:
        return _hf_error(exc)


def save_hf_assets(
    challenge: Challenge, stage: Stage | None, assets: list[dict[str, Any]], actor_id: Any
) -> EnvironmentBuild | ErrorResult:
    """Register the pinned assets as one mirror set, start downloading it, and resync."""
    build = find(challenge.id, stage)
    if build is None:
        return err("ERR_ENVIRONMENT_BUILD_REQUIRED", 409)
    if is_locked(challenge, stage):
        return err("ERR_ENVIRONMENT_LOCKED", 409)
    client = NanoColabClient.from_config()
    if client is None:
        return err("ERR_NANOCOLAB_UNAVAILABLE", 503)
    set_id = endpoint = None
    if assets:
        pinned = [
            {"kind": item["kind"], "repo_id": item["repo_id"], "revision": item["revision"]}
            for item in assets
        ]
        try:
            created = client.create_hf_set(pinned, f"user-{actor_id}")
            client.prefetch_hf_set(created["set_id"])
        except NanoColabError as exc:
            return _hf_error(exc)
        set_id, endpoint = created["set_id"], created["endpoint"]
    build.hf_assets = assets
    build.hf_set_id = set_id
    build.hf_endpoint = endpoint
    build.updated_by = actor_id
    _audit(
        actor_id,
        "update",
        challenge.id,
        {"scope": build.scope, "hf_assets": len(assets), "hf_set_id": set_id},
    )
    db.session.commit()
    envs.apply_workspace_setting(challenge)
    return build


def hf_status(build: EnvironmentBuild) -> list[dict[str, Any]] | None:
    """Each asset's download state in the mirror, or None when nanoColab cannot be asked."""
    if not build.hf_set_id:
        return None
    client = NanoColabClient.from_config()
    if client is None:
        return None
    try:
        assets: list[dict[str, Any]] = client.get_hf_set(build.hf_set_id).get("assets", [])
    except NanoColabError:
        return None
    return assets


def download_hf(build: EnvironmentBuild) -> list[dict[str, Any]] | ErrorResult:
    """Download every asset that is not stored yet, so the first notebook does not wait."""
    if not build.hf_set_id:
        return err("ERR_HF_NOT_FOUND", 404)
    client = NanoColabClient.from_config()
    if client is None:
        return err("ERR_NANOCOLAB_UNAVAILABLE", 503)
    try:
        assets: list[dict[str, Any]] = client.prefetch_hf_set(build.hf_set_id).get("assets", [])
    except NanoColabError as exc:
        return _hf_error(exc)
    return assets


def hf_set_id(owner: envs.Owner) -> str | None:
    """The mirror set an environment's workspaces get as HF_ENDPOINT."""
    build = effective(owner)
    return build.hf_set_id if build is not None else None


def grading_hf(owner: envs.Owner) -> dict[str, Any] | None:
    """What a worker needs to fetch the owner's pinned models and datasets for grading."""
    build = effective(owner)
    if build is None or not build.hf_set_id or not build.hf_endpoint or not build.hf_assets:
        return None
    return {
        "endpoint": build.hf_endpoint,
        "assets": [
            {"kind": item["kind"], "repo_id": item["repo_id"], "revision": item["revision"]}
            for item in build.hf_assets
        ],
        "bytes": sum(int(item.get("size_bytes") or 0) for item in build.hf_assets),
    }


def lookup_package(name: str) -> dict[str, Any] | None:
    """A library's summary and recent versions from PyPI, cached for an hour."""
    key = normalize(name)
    cached = _pypi_cache.get(key)
    if cached and cached[0] > time.monotonic():
        return cached[1]
    try:
        response = requests.get(
            PYPI_URL.format(name=key), timeout=PYPI_TIMEOUT, allow_redirects=True
        )
    except requests.RequestException as exc:
        logger.warning("PyPI lookup failed: %s", type(exc).__name__)
        raise PackageLookupError from None
    result: dict[str, Any] | None
    if response.status_code == 404:
        result = None
    elif response.status_code != 200:
        raise PackageLookupError
    else:
        document = response.json()
        info = document.get("info") or {}
        releases = document.get("releases") or {}
        versions = [
            version
            for version, files in releases.items()
            if files and not all(item.get("yanked") for item in files)
        ]
        result = {
            "name": normalize(str(info.get("name") or key)),
            "summary": str(info.get("summary") or "")[:300],
            "latest": str(info.get("version") or ""),
            "versions": _sorted_versions(versions)[-PYPI_VERSIONS:],
            "requires_python": info.get("requires_python"),
        }
    _pypi_cache[key] = (time.monotonic() + PYPI_CACHE_SECONDS, result)
    return result


def _sorted_versions(versions: list[str]) -> list[str]:
    parsed: list[tuple[Version, str]] = []
    for version in versions:
        try:
            value = Version(version)
        except InvalidVersion:
            continue
        if not value.is_prerelease and not value.is_devrelease:
            parsed.append((value, version))
    return [text for _, text in sorted(parsed)]
