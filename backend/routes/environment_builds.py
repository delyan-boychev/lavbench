"""Custom environments: the libraries a competition's or a stage's notebooks and grading use."""

from __future__ import annotations

from typing import Any

from flask import Blueprint, request
from flask import Response as FlaskResponse
from spectree import Response

from models import Challenge, EnvironmentBuild, Stage, db
from schemas.environment_build import (
    HF_REPO_ID,
    PACKAGE_NAME,
    EnvironmentBuildSchema,
    HfAssetsSchema,
)
from schemas.responses import ErrorResponse
from schemas.responses.environment_build import (
    EnvironmentBuildResponse,
    EnvironmentBuildsResponse,
    HfAssetResponse,
    HfStatusListResponse,
    PackageLookupResponse,
)
from services import environment_build_service as builds
from services import environment_service as envs
from utils.auth_utils import jury_access_required, rate_limit, role_required
from utils.cache import invalidate_entity_cache
from utils.error_utils import err
from utils.spec import api

environment_builds_bp = Blueprint("environment_builds", __name__)

ErrorResult = tuple[FlaskResponse, int]

SAVE_RESPONSES = Response(
    HTTP_200=EnvironmentBuildResponse,
    HTTP_404=ErrorResponse,
    HTTP_409=ErrorResponse,
    HTTP_422=ErrorResponse,
    HTTP_429=ErrorResponse,
    HTTP_503=ErrorResponse,
)


@environment_builds_bp.before_request
def _require_nanocolab() -> ErrorResult | None:
    if not envs.nanocolab_enabled():
        return err("ERR_NANOCOLAB_DISABLED", 404)
    return None


def _challenge(challenge_id: Any) -> Challenge:
    challenge: Challenge = db.get_or_404(Challenge, challenge_id)
    return challenge


def _stage(challenge_id: Any, stage_id: Any) -> Stage:
    stage: Stage = Stage.query.filter_by(id=stage_id, challenge_id=challenge_id).first_or_404()
    return stage


def _payload(challenge: Challenge, build: EnvironmentBuild, stage: Stage | None) -> dict[str, Any]:
    payload = build.to_dict(challenge.timezone or "UTC")
    payload["locked"] = builds.is_locked(challenge, stage)
    payload["hf_status"] = builds.hf_status(build)
    return payload


@environment_builds_bp.route("/challenges/<uuid:challenge_id>/environment-builds", methods=["GET"])
@role_required(["admin", "jury"])
@jury_access_required
@api.validate(
    resp=Response(
        HTTP_200=EnvironmentBuildsResponse, HTTP_404=ErrorResponse, HTTP_503=ErrorResponse
    ),
    tags=["Environment"],
    security=[{"cookieAuth": []}],
)
def get_environment_builds(challenge_id: Any) -> dict[str, Any] | ErrorResult:
    """The competition's build, each stage's own build, the bases and the libraries tasks list."""
    challenge = _challenge(challenge_id)
    bases = builds.base_images()
    if isinstance(bases, tuple):
        return bases
    competition = builds.find(challenge.id, None)
    if competition is not None:
        builds.refresh(competition)
    stages = []
    for stage in sorted(challenge.stages, key=lambda item: (item.stage_number or 0, str(item.id))):
        own = builds.find(challenge.id, stage)
        if own is not None:
            builds.refresh(own)
        stages.append(
            {
                "stage_id": stage.id,
                "title": stage.title,
                "build": _payload(challenge, own, stage) if own else None,
                "locked": builds.is_locked(challenge, stage),
            }
        )
    return {
        "bases": bases,
        "competition": _payload(challenge, competition, None) if competition else None,
        "competition_locked": builds.is_locked(challenge, None),
        "stages": stages,
        "suggestions": builds.suggestions(challenge),
    }


def _save(
    challenge: Challenge, stage: Stage | None, body: EnvironmentBuildSchema
) -> dict[str, Any] | ErrorResult:
    result = builds.save(
        challenge,
        stage,
        body.base_image_id,
        [item.model_dump() for item in body.packages],
        body.apt_packages,
        request.user["user_id"],
    )
    if isinstance(result, tuple):
        return result
    invalidate_entity_cache(challenge.id)
    return _payload(challenge, result, stage)


@environment_builds_bp.route(
    "/challenges/<uuid:challenge_id>/environment-builds/competition", methods=["PUT"]
)
@role_required(["admin", "jury"])
@jury_access_required
@api.validate(
    json=EnvironmentBuildSchema,
    resp=SAVE_RESPONSES,
    tags=["Environment"],
    security=[{"cookieAuth": []}],
)
def put_competition_build(
    challenge_id: Any, json: EnvironmentBuildSchema
) -> dict[str, Any] | ErrorResult:
    """Set the competition's environment and start building it."""
    return _save(_challenge(challenge_id), None, json)


@environment_builds_bp.route(
    "/challenges/<uuid:challenge_id>/stages/<uuid:stage_id>/environment-build", methods=["PUT"]
)
@role_required(["admin", "jury"])
@jury_access_required
@api.validate(
    json=EnvironmentBuildSchema,
    resp=SAVE_RESPONSES,
    tags=["Environment"],
    security=[{"cookieAuth": []}],
)
def put_stage_build(
    challenge_id: Any, stage_id: Any, json: EnvironmentBuildSchema
) -> dict[str, Any] | ErrorResult:
    """Give one stage its own environment instead of the competition's."""
    return _save(_challenge(challenge_id), _stage(challenge_id, stage_id), json)


@environment_builds_bp.route(
    "/challenges/<uuid:challenge_id>/stages/<uuid:stage_id>/environment-build",
    methods=["DELETE"],
)
@role_required(["admin", "jury"])
@jury_access_required
@api.validate(
    resp=Response(HTTP_204=None, HTTP_404=ErrorResponse, HTTP_409=ErrorResponse),
    tags=["Environment"],
    security=[{"cookieAuth": []}],
)
def delete_stage_build(challenge_id: Any, stage_id: Any) -> tuple[str, int] | ErrorResult:
    """Make the stage use the competition's environment again."""
    challenge = _challenge(challenge_id)
    blocked = builds.remove_override(
        challenge, _stage(challenge_id, stage_id), request.user["user_id"]
    )
    if blocked:
        return blocked
    invalidate_entity_cache(challenge.id)
    return "", 204


@environment_builds_bp.route("/environment-builds/packages/<string:name>", methods=["GET"])
@role_required(["admin", "jury"])
@rate_limit(max_requests=120, window_seconds=60)
@api.validate(
    resp=Response(HTTP_200=PackageLookupResponse, HTTP_404=ErrorResponse, HTTP_503=ErrorResponse),
    tags=["Environment"],
    security=[{"cookieAuth": []}],
)
def lookup_package(name: str) -> dict[str, Any] | ErrorResult:
    """Look a library up on PyPI by its exact name, for the library picker."""
    if not PACKAGE_NAME.fullmatch(name):
        return err("ERR_INVALID_PACKAGES", 422)
    try:
        found = builds.lookup_package(name)
    except builds.PackageLookupError:
        return err("ERR_PACKAGE_LOOKUP_UNAVAILABLE", 503)
    if found is None:
        return err("ERR_PACKAGE_NOT_FOUND", 404)
    return found


HF_SAVE_RESPONSES = Response(
    HTTP_200=EnvironmentBuildResponse,
    HTTP_404=ErrorResponse,
    HTTP_409=ErrorResponse,
    HTTP_422=ErrorResponse,
    HTTP_503=ErrorResponse,
)


HF_DOWNLOAD_RESPONSES = Response(
    HTTP_200=HfStatusListResponse, HTTP_404=ErrorResponse, HTTP_503=ErrorResponse
)


@environment_builds_bp.route("/environment-builds/hf/<string:kind>/<path:repo_id>", methods=["GET"])
@role_required(["admin", "jury"])
@rate_limit(max_requests=60, window_seconds=60)
@api.validate(
    resp=Response(
        HTTP_200=HfAssetResponse,
        HTTP_404=ErrorResponse,
        HTTP_422=ErrorResponse,
        HTTP_503=ErrorResponse,
    ),
    tags=["Environment"],
    security=[{"cookieAuth": []}],
)
def lookup_hf(kind: str, repo_id: str) -> dict[str, Any] | ErrorResult:
    """Pin a public Hugging Face model or dataset to its current commit."""
    if kind not in ("model", "dataset") or not HF_REPO_ID.fullmatch(repo_id):
        return err("ERR_HF_NOT_FOUND", 404)
    return builds.resolve_hf(kind, repo_id)


def _save_hf(
    challenge: Challenge, stage: Stage | None, body: HfAssetsSchema
) -> dict[str, Any] | ErrorResult:
    result = builds.save_hf_assets(
        challenge,
        stage,
        [item.model_dump() for item in body.assets],
        request.user["user_id"],
    )
    if isinstance(result, tuple):
        return result
    invalidate_entity_cache(challenge.id)
    return _payload(challenge, result, stage)


@environment_builds_bp.route(
    "/challenges/<uuid:challenge_id>/environment-builds/competition/hf-assets", methods=["PUT"]
)
@role_required(["admin", "jury"])
@jury_access_required
@api.validate(
    json=HfAssetsSchema,
    resp=HF_SAVE_RESPONSES,
    tags=["Environment"],
    security=[{"cookieAuth": []}],
)
def put_competition_hf_assets(
    challenge_id: Any, json: HfAssetsSchema
) -> dict[str, Any] | ErrorResult:
    """Set the models and datasets the competition's notebooks and grading can load."""
    return _save_hf(_challenge(challenge_id), None, json)


@environment_builds_bp.route(
    "/challenges/<uuid:challenge_id>/stages/<uuid:stage_id>/environment-build/hf-assets",
    methods=["PUT"],
)
@role_required(["admin", "jury"])
@jury_access_required
@api.validate(
    json=HfAssetsSchema,
    resp=HF_SAVE_RESPONSES,
    tags=["Environment"],
    security=[{"cookieAuth": []}],
)
def put_stage_hf_assets(
    challenge_id: Any, stage_id: Any, json: HfAssetsSchema
) -> dict[str, Any] | ErrorResult:
    """Set the models and datasets of a stage that has its own environment."""
    return _save_hf(_challenge(challenge_id), _stage(challenge_id, stage_id), json)


def _download(challenge: Challenge, stage: Stage | None) -> list[dict[str, Any]] | ErrorResult:
    build = builds.find(challenge.id, stage)
    if build is None:
        return err("ERR_ENVIRONMENT_BUILD_REQUIRED", 409)
    return builds.download_hf(build)


@environment_builds_bp.route(
    "/challenges/<uuid:challenge_id>/environment-builds/competition/hf-download", methods=["POST"]
)
@role_required(["admin", "jury"])
@jury_access_required
@api.validate(resp=HF_DOWNLOAD_RESPONSES, tags=["Environment"], security=[{"cookieAuth": []}])
def download_competition_hf(challenge_id: Any) -> list[dict[str, Any]] | ErrorResult:
    """Download the competition's models and datasets now instead of on first use."""
    return _download(_challenge(challenge_id), None)


@environment_builds_bp.route(
    "/challenges/<uuid:challenge_id>/stages/<uuid:stage_id>/environment-build/hf-download",
    methods=["POST"],
)
@role_required(["admin", "jury"])
@jury_access_required
@api.validate(resp=HF_DOWNLOAD_RESPONSES, tags=["Environment"], security=[{"cookieAuth": []}])
def download_stage_hf(challenge_id: Any, stage_id: Any) -> list[dict[str, Any]] | ErrorResult:
    """Download one stage's models and datasets now instead of on first use."""
    return _download(_challenge(challenge_id), _stage(challenge_id, stage_id))
