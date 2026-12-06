"""Route handlers for the challenges blueprint."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import stat
import tempfile
import zipfile
from datetime import datetime, timedelta
from pathlib import PurePosixPath
from typing import Any

from flask import Blueprint, after_this_request, current_app, request
from flask import Response as FlaskResponse
from spectree import Response
from sqlalchemy import or_
from sqlalchemy.orm import joinedload
from werkzeug.utils import secure_filename

from config import Config
from models import AuditLog, Challenge, ResultSnapshot, Stage, Submission, Task, User, db
from models.submission import remove_submission_files
from schemas.challenge import CreateChallengeSchema, ExtendEndSchema, UpdateChallengeSchema
from schemas.environment import WorkspaceSettingSchema
from schemas.exceptions import SchemaError
from schemas.responses import (
    ArchiveResponse,
    ChallengeResponse,
    ErrorResponse,
    FinalizeChallengeResponse,
    FinalizeStatusResponse,
    MessageResponse,
    PaginatedResponse,
    RevealResultsResponse,
    StageResponse,
)
from schemas.responses.challenge import MyStatusResponse
from schemas.stage import (
    CreateStageSchema,
    RevealResultsSchema,
    UpdateStageSchema,
)
from services import contest_rules, environment_service, stage_service
from services.audit_service import challenge_audit_conditions
from services.file_submission import labels_sha256, prune_label_cache
from services.file_validation import validate_extension
from services.leaderboard_service import record_result_snapshot
from services.notebook_mode import notebook_mode_available, notebook_mode_unavailable
from services.submission_service import my_status
from services.task_data import export_files, remove_unreferenced_hf_zip
from utils.access import ensure_registered
from utils.audit import log_audit
from utils.auth_utils import jury_access_required, login_required, rate_limit, role_required
from utils.cache import invalidate_entity_cache
from utils.cache_helpers import cached_or_compute
from utils.cache_utils import invalidate_challenge_cache, invalidate_leaderboard_cache
from utils.dates import iso_z
from utils.dates import to_utc as _to_utc
from utils.error_utils import err, format_size
from utils.files import copy_with_digest
from utils.json_utils import safe_json_loads
from utils.pagination import extract_pagination, paginated_response
from utils.request_helpers import release_db_before_body
from utils.spec import api
from utils.streaming import attachment, stream_open_handle_response
from utils.task_visibility import filter_challenge_for_competitor

logger = logging.getLogger(__name__)
challenges_bp = Blueprint("challenges", __name__)

_CHALLENGE_WRITE_ERRORS = {
    "HTTP_400": ErrorResponse,
    "HTTP_409": ErrorResponse,
    "HTTP_422": ErrorResponse,
    "HTTP_503": ErrorResponse,
}


def _check_workspace(
    challenge: Challenge, workspace: WorkspaceSettingSchema, timezone: str, end_time: datetime
) -> dict[str, Any] | tuple[FlaskResponse, int]:
    """The workspace section as checked values to store, or a field error."""
    if not environment_service.nanocolab_enabled():
        if not workspace.enabled:
            return {}
        return err("ERR_NANOCOLAB_DISABLED", 422, field="workspace.enabled")
    values = workspace.model_dump()
    if values["archive_until"] is not None:
        values["archive_until"] = _to_utc(values["archive_until"], timezone)
    ends_at = end_time + timedelta(seconds=Config.DEADLINE_GRACE_PERIOD_SECONDS)
    actor = environment_service.user_actor(request.user["user_id"])
    return environment_service.check_workspace_setting(challenge, values, ends_at, actor)


def _first_check(
    challenge: Challenge, workspace: WorkspaceSettingSchema, timezone: str, end_time: datetime
) -> dict[str, Any]:
    """A new competition's choice as checked values, or none while nanoColab cannot check it:
    the choice then stays unchecked and readiness reports its environments not ready."""
    checked = _check_workspace(challenge, workspace, timezone, end_time)
    if isinstance(checked, tuple):
        logger.warning(
            "Competition %s keeps an unchecked environment: %s",
            challenge.title,
            checked[0].get_json().get("code"),
        )
        return {}
    return checked


def _save_workspace(challenge: Challenge, values: dict[str, Any]) -> dict[str, Any] | None:
    """Store the setting and derive the environments; the audit summary when it changed."""
    changed = bool(values) and environment_service.save_workspace_setting(challenge, values)
    db.session.commit()
    environment_service.apply_workspace_setting(challenge, request.user["user_id"])
    if not changed:
        return None
    keys = (
        "enabled",
        "auto_publish",
        "python_version",
        "profile_id",
        "gpu_type",
        "workspace_gib",
    )
    return {key: values[key] for key in keys}


def _validate_challenge_archive(archive: zipfile.ZipFile) -> None:
    """Validate archive structure and resource bounds before reading members."""
    infos = archive.infolist()
    if len(infos) > Config.CHALLENGE_ARCHIVE_MAX_MEMBERS:
        raise ValueError("ZIP archive contains too many members.")

    names: set[str] = set()
    targets: set[tuple[str, str]] = set()
    total_uncompressed = 0
    for info in infos:
        name = info.filename
        if name in names:
            raise ValueError(f"ZIP archive contains duplicate member {name!r}.")
        names.add(name)

        if info.flag_bits & 0x1:
            raise ValueError("Encrypted ZIP members are not supported.")
        if "\\" in name:
            raise ValueError(f"Invalid archive member path {name!r}.")

        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts or not path.parts:
            raise ValueError(f"Invalid archive member path {name!r}.")

        mode = info.external_attr >> 16
        file_type = stat.S_IFMT(mode)
        if file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
            raise ValueError(f"Special archive member {name!r} is not supported.")

        if not info.is_dir():
            if name == "challenge.json":
                pass
            elif path.parts[0] == "tasks" and len(path.parts) in (3, 4):
                relative_parts = path.parts[2:]
                if len(relative_parts) == 2 and not relative_parts[0].startswith(
                    ("baseline-", "solution-")
                ):
                    raise ValueError(f"Unexpected archive member {name!r}.")
                safe_parts = tuple(secure_filename(part) for part in relative_parts)
                if not all(safe_parts):
                    raise ValueError(f"Invalid archive filename {name!r}.")
                target = (path.parts[1], "/".join(safe_parts))
                if target in targets:
                    raise ValueError(f"Archive members resolve to duplicate target {name!r}.")
                targets.add(target)
            else:
                raise ValueError(f"Unexpected archive member {name!r}.")

        if info.file_size > Config.CHALLENGE_ARCHIVE_MAX_MEMBER_BYTES:
            raise ValueError(f"Archive member {name!r} exceeds the per-file size limit.")
        total_uncompressed += info.file_size
        if total_uncompressed > Config.CHALLENGE_ARCHIVE_MAX_UNCOMPRESSED_BYTES:
            raise ValueError("ZIP archive exceeds the aggregate uncompressed size limit.")
        if info.file_size and info.file_size / max(info.compress_size, 1) > (
            Config.CHALLENGE_ARCHIVE_MAX_COMPRESSION_RATIO
        ):
            raise ValueError(f"Archive member {name!r} exceeds the compression-ratio limit.")

    if "challenge.json" not in names:
        raise ValueError("challenge.json not found in the ZIP archive.")


@challenges_bp.route("", methods=["GET"])
@login_required
@api.validate(
    resp=Response(HTTP_200=PaginatedResponse[ChallengeResponse]),
    tags=["Challenges"],
    security=[{"cookieAuth": []}],
)
def get_challenges() -> dict[str, Any] | tuple[FlaskResponse, int]:
    """List all available challenges with their tasks and stages."""
    user_id = request.user["user_id"]
    user_role = request.user["role"]

    if user_role == "competitor":
        user = db.session.get(User, user_id)
        if not user or not user.challenge_id:
            return paginated_response(items=[], total=0, page=1, pages=0)
        challenge_id = user.challenge_id

        challenge = db.session.get(Challenge, challenge_id)
        if not challenge or challenge.is_archived:
            return paginated_response(items=[], total=0, page=1, pages=0)

        # Never cached: the filter depends on the current time, so a cached copy
        # would hide tasks after a challenge or stage starts
        items = [filter_challenge_for_competitor(challenge)]
        return paginated_response(items=items, total=len(items), page=1, pages=1)

    if user_role == "jury":
        from models import JuryChallenge

        assigned_challenges = JuryChallenge.query.filter_by(jury_id=user_id).all()
        assigned_ids = [jc.challenge_id for jc in assigned_challenges]
        if not assigned_ids:
            return paginated_response(items=[], total=0, page=1, pages=0)

        page_arg = request.args.get("page", type=int)
        if page_arg is not None:
            _, per_page = extract_pagination(request, default_per_page=10, max_per_page=100)
            pagination = (
                Challenge.query.filter(Challenge.id.in_(assigned_ids))
                .options(joinedload(Challenge.tasks), joinedload(Challenge.stages))
                .paginate(page=page_arg, per_page=per_page, error_out=False)
            )
            return paginated_response(
                items=[c.to_dict(view_role=user_role) for c in pagination.items],
                total=pagination.total,
                page=pagination.page,
                pages=pagination.pages,
            )

        items = [
            c.to_dict(view_role=user_role)
            for c in Challenge.query.filter(Challenge.id.in_(assigned_ids))
            .options(joinedload(Challenge.tasks), joinedload(Challenge.stages))
            .all()
        ]
        return paginated_response(items=items, total=len(items), page=1, pages=1)

    page_arg = request.args.get("page", type=int)
    if page_arg is not None:
        _, per_page = extract_pagination(request, default_per_page=10, max_per_page=100)
        pagination = Challenge.query.options(
            joinedload(Challenge.tasks), joinedload(Challenge.stages)
        ).paginate(page=page_arg, per_page=per_page, error_out=False)
        return paginated_response(
            items=[c.to_dict(view_role=user_role) for c in pagination.items],
            total=pagination.total,
            page=pagination.page,
            pages=pagination.pages,
        )

    items = [
        c.to_dict(view_role=user_role)
        for c in Challenge.query.options(
            joinedload(Challenge.tasks), joinedload(Challenge.stages)
        ).all()
    ]
    return paginated_response(items=items, total=len(items), page=1, pages=1)


@challenges_bp.route("/<uuid:challenge_id>", methods=["GET"])
@login_required
@jury_access_required
@api.validate(
    resp=Response(HTTP_200=ChallengeResponse, HTTP_403=ErrorResponse, HTTP_404=ErrorResponse),
    tags=["Challenges"],
    security=[{"cookieAuth": []}],
)
def get_challenge(challenge_id: Any) -> dict[str, Any] | tuple[FlaskResponse, int]:
    """Get detailed information about a specific challenge."""
    user_id = request.user["user_id"]
    user_role = request.user["role"]

    if user_role == "competitor":
        if not ensure_registered(user_id, challenge_id):
            return err("ERR_NOT_REGISTERED", 403)

        challenge = db.session.get(Challenge, challenge_id)
        if not challenge or challenge.is_archived:
            return err("ERR_CHALLENGE_NOT_FOUND", 404)

        # Never cached: the time-based filter must reveal tasks the moment they start
        challenge_dict = filter_challenge_for_competitor(challenge)
    else:
        cache_key = f"challenge:{challenge_id}"
        challenge_dict = cached_or_compute(
            cache_key,
            lambda: db.get_or_404(Challenge, challenge_id).to_dict(view_role=user_role),
            timeout=600,
        )
        # Windows and time locks follow the clock, so a cached copy gets fresh ones
        challenge = db.get_or_404(Challenge, challenge_id)
        contest_rules.attach_windows(challenge_dict, challenge, user_role)
        environment_service.attach_time_locks(challenge_dict, challenge)

    return challenge_dict


@challenges_bp.route("/<uuid:challenge_id>/my-status", methods=["GET"])
@login_required
@rate_limit(max_requests=60, window_seconds=60)
@api.validate(
    resp=Response(HTTP_200=MyStatusResponse, HTTP_403=ErrorResponse, HTTP_404=ErrorResponse),
    tags=["Challenges"],
    security=[{"cookieAuth": []}],
)
def get_my_status(challenge_id: Any) -> dict[str, Any] | tuple[FlaskResponse, int]:
    """The competitor's runs left per task, active runs and queue places; staff use the queue."""
    if request.user["role"] != "competitor":
        return err("ERR_ACCESS_DENIED", 403)
    user_id = request.user["user_id"]
    if not ensure_registered(user_id, challenge_id):
        return err("ERR_NOT_REGISTERED", 403)
    challenge = db.get_or_404(Challenge, challenge_id)
    return my_status(user_id, challenge)


@challenges_bp.route("", methods=["POST"])
@role_required(["admin"])
@api.validate(
    json=CreateChallengeSchema,
    resp=Response(HTTP_201=ChallengeResponse, **_CHALLENGE_WRITE_ERRORS),
    tags=["Challenges"],
    security=[{"cookieAuth": []}],
)
def create_challenge(json: CreateChallengeSchema) -> dict[str, Any] | tuple[FlaskResponse, int]:
    """Create a new competition with start/end times, resource limits, and privacy settings."""
    title, description = json.title, json.description
    max_eval_requests, time_limit_sec = json.max_eval_requests, json.time_limit_sec
    double_blind, is_frozen = json.double_blind, json.is_frozen
    start_time, end_time = (
        _to_utc(json.start_time, json.timezone),
        _to_utc(json.end_time, json.timezone),
    )

    if not start_time or not end_time:
        return err("ERR_DATETIME_REQUIRED", 400)
    refused = _test_stage_refusal(_requested_test_end(json, json.timezone), start_time)
    if refused:
        return refused

    challenge = Challenge(
        title=title,
        description=description,
        max_eval_requests=max_eval_requests,
        time_limit_sec=time_limit_sec,
        start_time=start_time,
        end_time=end_time,
        is_frozen=is_frozen,
        double_blind=double_blind,
        timezone=json.timezone,
    )
    if json.workspace is None:
        workspace = _first_check(challenge, WorkspaceSettingSchema(), json.timezone, end_time)
    else:
        checked = _check_workspace(challenge, json.workspace, json.timezone, end_time)
        if isinstance(checked, tuple):
            return checked
        workspace = checked
    db.session.add(challenge)
    db.session.commit()

    test_stage_start = json.test_stage_start_time
    test_stage_end = json.test_stage_end_time
    if test_stage_start and test_stage_end:
        _create_test_stage_for_challenge(challenge, test_stage_start, test_stage_end)
    workspace_audit = _save_workspace(challenge, workspace)

    details: dict[str, Any] = {"title": challenge.title}
    if workspace_audit:
        details["workspace"] = workspace_audit
    log_audit(
        request.user["user_id"], "create", "challenge", target_id=challenge.id, details=details
    )
    db.session.commit()

    invalidate_challenge_cache()

    return challenge.to_dict(view_role="admin"), 201


def _requested_test_end(
    json: CreateChallengeSchema | UpdateChallengeSchema, timezone: str
) -> datetime | None:
    """The end of the test stage a request sets, in UTC, or None when it sets none."""
    if json.test_stage_start_time and json.test_stage_end_time:
        return _to_utc(json.test_stage_end_time, timezone)
    return None


def _test_stage_refusal(
    test_end: datetime | None, start: datetime
) -> tuple[FlaskResponse, int] | None:
    """Refuse a test stage that ends after the competition starts, before anything is saved."""
    if test_end is not None and test_end > start:
        return err("ERR_TEST_STAGE_AFTER_START", 422, field="test_stage_end_time")
    return None


def _create_test_stage_for_challenge(challenge: Any, start_time: Any, end_time: Any) -> Any:
    """Create a test stage with warm-up task for the given challenge."""
    tz = challenge.timezone or "UTC"
    start_time = _to_utc(start_time, tz)
    end_time = _to_utc(end_time, tz)

    existing = Stage.query.filter_by(challenge_id=challenge.id, is_test=True).first()
    if existing:
        existing.start_time = start_time
        existing.end_time = end_time
        db.session.commit()
        return existing

    stage = Stage(
        challenge_id=challenge.id,
        stage_number=0,
        title="Test Stage",
        start_time=start_time,
        end_time=end_time,
        is_test=True,
    )
    db.session.add(stage)
    db.session.commit()

    routes_dir = os.path.dirname(os.path.abspath(__file__))
    backend_dir = os.path.dirname(routes_dir)
    templates_dir = os.path.join(backend_dir, "test_stage_templates")
    config_path = os.path.join(templates_dir, "task_config.json")

    with open(config_path, encoding="utf-8") as f:
        task_config = json.load(f)

    test_task = Task(
        challenge_id=challenge.id,
        stage_id=stage.id,
        title=task_config.get("title", "Warm-up Test Task"),
        description=task_config.get("description"),
        custom_eval_code=None,
        time_limit_sec=task_config.get("time_limit_sec"),
        public_eval_percentage=task_config["public_eval_percentage"],
        ban_magic_commands=task_config.get("ban_magic_commands", True),
        whitelisted_imports=task_config.get("whitelisted_imports"),
        metrics_config=task_config.get("metrics_config"),
        files="[]",
    )
    db.session.add(test_task)
    db.session.commit()

    upload_folder = current_app.config.get("UPLOAD_FOLDER")
    if upload_folder:
        task_upload_dir = os.path.join(upload_folder, f"task_{test_task.id}")
        os.makedirs(task_upload_dir, exist_ok=True)

        # Copy baseline notebook
        baseline_filename = "baseline_warmup.ipynb"
        src_baseline = os.path.join(templates_dir, baseline_filename)
        dest_baseline = os.path.join(task_upload_dir, baseline_filename)
        shutil.copy(src_baseline, dest_baseline)
        test_task.baseline_notebook_path = dest_baseline
        test_task.baseline_notebook_size = os.path.getsize(dest_baseline)

        # Copy labels.parquet
        labels_filename = "labels.parquet"
        src_labels = os.path.join(templates_dir, labels_filename)
        dest_labels = os.path.join(task_upload_dir, labels_filename)
        with open(src_labels, "rb") as source, open(dest_labels, "wb") as target:
            labels_size, labels_sha256 = copy_with_digest(source, target)

        files_meta = [
            {
                "filename": labels_filename,
                "saved_name": labels_filename,
                "size_bytes": labels_size,
                "sha256": labels_sha256,
            }
        ]
        test_task.files = json.dumps(files_meta)
        db.session.commit()

        # Queue baseline submission
        from services.baseline_service import requeue_baseline

        requeue_baseline(test_task, challenge, request.user["user_id"])

    log_audit(
        request.user["user_id"],
        "create",
        "stage",
        target_id=stage.id,
        details={"title": stage.title, "challenge_id": challenge.id, "type": "test"},
    )
    db.session.commit()

    return stage


@challenges_bp.route("/<uuid:challenge_id>", methods=["PUT"])
@role_required(["admin"])
@jury_access_required
@api.validate(
    json=UpdateChallengeSchema,
    resp=Response(HTTP_200=ChallengeResponse, **_CHALLENGE_WRITE_ERRORS),
    tags=["Challenges"],
    security=[{"cookieAuth": []}],
)
def update_challenge(
    challenge_id: Any, json: UpdateChallengeSchema
) -> dict[str, Any] | tuple[FlaskResponse, int]:
    """Update the configuration of an existing challenge."""
    challenge = db.get_or_404(Challenge, challenge_id)

    fields = json.model_fields_set

    timezone = json.timezone if "timezone" in fields else (challenge.timezone or "UTC")
    if timezone is None:
        return err("ERR_INVALID_TIMEZONE", 400)

    effective_start = challenge.start_time
    effective_end = challenge.end_time
    if "start_time" in fields:
        if json.start_time is None:
            return err("ERR_DATETIME_REQUIRED", 400)
        effective_start = _to_utc(json.start_time, timezone)
    if "end_time" in fields:
        if json.end_time is None:
            return err("ERR_DATETIME_REQUIRED", 400)
        effective_end = _to_utc(json.end_time, timezone)
    if effective_start is None or effective_end is None:
        return err("ERR_DATETIME_REQUIRED", 400)
    if effective_end <= effective_start:
        return err("ERR_INVALID_DATE_RANGE", 400)
    if "test_stage_start_time" in fields or "test_stage_end_time" in fields:
        test_end = _requested_test_end(json, timezone)
    elif "start_time" in fields:
        test_stage = Stage.query.filter_by(challenge_id=challenge.id, is_test=True).first()
        test_end = test_stage.end_time if test_stage else None
    else:
        test_end = None
    refused = _test_stage_refusal(test_end, effective_start)
    if "test_stage_start_time" in fields or "test_stage_end_time" in fields:
        refused = refused or _test_stage_change_refusal(challenge, json, timezone)
    if refused:
        return refused

    owner = environment_service.Owner(challenge=challenge, stage=None)
    blocked = environment_service.window_change_blocked(
        owner.environment(), owner, effective_start, effective_end
    )
    if blocked:
        return blocked

    workspace: dict[str, Any] = {}
    if "workspace" in fields and json.workspace is not None:
        checked = _check_workspace(challenge, json.workspace, timezone, effective_end)
        if isinstance(checked, tuple):
            return checked
        workspace = checked
        if workspace.get("enabled"):
            overlap = environment_service.windows_overlap(_stage_windows(challenge, json, timezone))
            if overlap:
                return overlap

    if "title" in fields:
        challenge.title = json.title
    if "description" in fields:
        challenge.description = json.description
    if "max_eval_requests" in fields and json.max_eval_requests is not None:
        challenge.max_eval_requests = json.max_eval_requests
    if "time_limit_sec" in fields and json.time_limit_sec is not None:
        challenge.time_limit_sec = json.time_limit_sec

    if "start_time" in fields:
        challenge.start_time = effective_start
    if "end_time" in fields:
        challenge.end_time = effective_end

    if "is_frozen" in fields:
        challenge.is_frozen = json.is_frozen
    if "double_blind" in fields:
        challenge.double_blind = json.double_blind
    if "timezone" in fields:
        challenge.timezone = json.timezone

    if "test_stage_start_time" in fields or "test_stage_end_time" in fields:
        test_stage_start = json.test_stage_start_time
        test_stage_end = json.test_stage_end_time
        if test_stage_start and test_stage_end:
            _create_test_stage_for_challenge(challenge, test_stage_start, test_stage_end)
        else:
            existing = Stage.query.filter_by(challenge_id=challenge.id, is_test=True).first()
            if existing:
                _remove_stage(existing)

    db.session.commit()
    workspace_audit = _save_workspace(challenge, workspace)

    details: dict[str, Any] = {"title": challenge.title}
    if workspace_audit:
        details["workspace"] = workspace_audit
    log_audit(
        request.user["user_id"], "update", "challenge", target_id=challenge.id, details=details
    )
    db.session.commit()

    invalidate_entity_cache(challenge_id)

    return challenge.to_dict(view_role="admin")


_EXTEND_ERRORS = {
    "HTTP_400": ErrorResponse,
    "HTTP_404": ErrorResponse,
    "HTTP_409": ErrorResponse,
    "HTTP_422": ErrorResponse,
    "HTTP_502": ErrorResponse,
    "HTTP_503": ErrorResponse,
}


@challenges_bp.route("/<uuid:challenge_id>/extension", methods=["POST"])
@role_required(["admin"])
@api.validate(
    json=ExtendEndSchema,
    resp=Response(HTTP_200=ChallengeResponse, **_EXTEND_ERRORS),
    tags=["Challenges"],
    security=[{"cookieAuth": []}],
)
def extend_challenge(
    challenge_id: Any, json: ExtendEndSchema
) -> dict[str, Any] | tuple[FlaskResponse, int]:
    """Move the competition's end later, with a reason; its times are otherwise fixed."""
    challenge = db.get_or_404(Challenge, challenge_id)
    owner = environment_service.Owner(challenge=challenge, stage=None)
    new_end = _to_utc(json.end_time, challenge.timezone or "UTC")
    error = environment_service.extend_end(owner, new_end, json.reason, request.user["user_id"])
    if error:
        return error
    invalidate_entity_cache(challenge_id)
    return challenge.to_dict(view_role="admin")


def _test_stage_change_refusal(
    challenge: Challenge, json: UpdateChallengeSchema, timezone: str
) -> tuple[FlaskResponse, int] | None:
    """Adding the test stage as the first stage, or removing it, follows the stage rules."""
    existing = Stage.query.filter_by(challenge_id=challenge.id, is_test=True).first()
    if json.test_stage_start_time and json.test_stage_end_time:
        start = _to_utc(json.test_stage_start_time, timezone)
        end = _to_utc(json.test_stage_end_time, timezone)
        if existing is not None:
            return environment_service.window_change_blocked(
                existing.environment,
                environment_service.Owner(challenge=challenge, stage=existing),
                start,
                end,
            )
        return stage_service.test_stage_refusal(
            challenge.id
        ) or environment_service.stage_create_blocked(challenge, "Test Stage", start, end)
    if existing is None:
        return None
    return environment_service.stage_delete_blocked(
        environment_service.Owner(challenge=challenge, stage=existing)
    ) or stage_service.delete_refusal(existing)


def _remove_stage(stage: Stage) -> None:
    """Delete a stage the stage rules allow, with its snapshots, and cancel its event."""
    event_ids = environment_service.synced_external_ids([stage.environment])
    ResultSnapshot.query.filter_by(stage_id=stage.id).delete(synchronize_session=False)
    db.session.delete(stage)
    db.session.commit()
    environment_service.cancel_events(event_ids, "The stage was deleted")


def _stage_windows(
    challenge: Challenge, json: UpdateChallengeSchema, timezone: str
) -> list[tuple[str, datetime, datetime]]:
    """Each stage's workspace window once this update's test stage change is applied."""
    grace = timedelta(seconds=Config.DEADLINE_GRACE_PERIOD_SECONDS)
    fields = json.model_fields_set
    test_changed = "test_stage_start_time" in fields or "test_stage_end_time" in fields
    windows = [
        (stage.title, stage.start_time, stage.end_time + grace)
        for stage in challenge.stages
        if not (stage.is_test and test_changed)
    ]
    if test_changed and json.test_stage_start_time and json.test_stage_end_time:
        start = _to_utc(json.test_stage_start_time, timezone)
        end = _to_utc(json.test_stage_end_time, timezone)
        windows.append(("Test Stage", start, end + grace))
    return windows


@challenges_bp.route("/<uuid:challenge_id>", methods=["DELETE"])
@role_required(["admin"])
@api.validate(
    resp=Response(HTTP_200=MessageResponse, HTTP_409=ErrorResponse),
    tags=["Challenges"],
    security=[{"cookieAuth": []}],
)
def delete_challenge(challenge_id: Any) -> MessageResponse | tuple[FlaskResponse, int]:
    """Permanently delete a challenge and all its tasks and submissions."""
    challenge = db.get_or_404(Challenge, challenge_id)
    environments = environment_service.challenge_environments(challenge)
    blocked = environment_service.delete_blocked(environments)
    if blocked:
        return blocked

    # Find all jury assignments for this challenge to check later
    from models import JuryChallenge, Stage, Submission, Task, User

    assigned_juries = JuryChallenge.query.filter_by(challenge_id=challenge_id).all()
    jury_ids_to_check = [jc.jury_id for jc in assigned_juries]

    # Collect on-disk paths before bulk delete — ORM after_delete hooks do not
    # fire for synchronize_session=False bulk deletes, so cleanup happens here
    sub_paths = (
        Submission.query.filter_by(challenge_id=challenge_id)
        .with_entities(Submission.code_storage_path, Submission.log_storage_path)
        .all()
    )
    sub_ids = [
        row[0]
        for row in Submission.query.filter_by(challenge_id=challenge_id)
        .with_entities(Submission.id)
        .all()
    ]
    event_ids = environment_service.synced_external_ids(environments)
    task_upload_dirs = [
        os.path.join(current_app.config["UPLOAD_FOLDER"], f"task_{row[0]}")
        for row in Task.query.filter_by(challenge_id=challenge_id).with_entities(Task.id).all()
    ]
    task_files = [
        row[0]
        for row in Task.query.filter_by(challenge_id=challenge_id).with_entities(Task.files).all()
    ]
    hf_shas = {
        row[0]
        for row in Task.query.filter_by(challenge_id=challenge_id)
        .with_entities(Task.hf_zip_sha256)
        .all()
        if row[0]
    }

    # Delete submissions first (child of users/tasks/challenge)
    Submission.query.filter_by(challenge_id=challenge_id).delete(synchronize_session=False)

    # Delete tasks (child of challenge)
    Task.query.filter_by(challenge_id=challenge_id).delete(synchronize_session=False)

    for environment in environments:
        if environment is not None:
            db.session.delete(environment)
    db.session.flush()

    ResultSnapshot.query.filter_by(challenge_id=challenge_id).delete(synchronize_session=False)

    # Delete stages (child of challenge)
    Stage.query.filter_by(challenge_id=challenge_id).delete(synchronize_session=False)

    # Delete competitors (child of challenge)
    User.query.filter_by(challenge_id=challenge_id, role="competitor").delete(
        synchronize_session=False
    )

    # Nullify challenge_id for non-competitors
    User.query.filter_by(challenge_id=challenge_id).filter(User.role != "competitor").update(
        {User.challenge_id: None}, synchronize_session=False
    )

    db.session.delete(challenge)
    db.session.commit()

    # Clean up juries who have no other assigned challenges
    for j_id in jury_ids_to_check:
        other_assignments_count = JuryChallenge.query.filter_by(jury_id=j_id).count()
        if other_assignments_count == 0:
            jury_user = db.session.get(User, j_id)
            if jury_user and jury_user.role == "jury":
                db.session.delete(jury_user)
    db.session.commit()

    # Remove on-disk submission/task files only after the transaction succeeded
    for code_path, log_path in sub_paths:
        for p in (code_path, log_path):
            if p and os.path.exists(p):
                with contextlib.suppress(OSError):
                    os.remove(p)
    for task_dir in task_upload_dirs:
        shutil.rmtree(task_dir, ignore_errors=True)
    for sub_id in sub_ids:
        remove_submission_files(sub_id)
    for files in task_files:
        prune_label_cache(labels_sha256(files))
    for sha256 in hf_shas:
        remove_unreferenced_hf_zip(sha256)
    environment_service.cancel_events(event_ids, "The competition was deleted")

    log_audit(
        request.user["user_id"],
        "delete",
        "challenge",
        target_id=challenge.id,
        details={"title": challenge.title},
    )
    db.session.commit()

    invalidate_entity_cache(challenge_id, leaderboard_delete_only=True)

    return MessageResponse(
        message=(
            f"Competition '{challenge.title}' and all its associated "
            f"tasks and submissions have been deleted successfully."
        )
    )


def _finalize_refusal(
    readiness: contest_rules.FinalizeReadiness, is_stage: bool
) -> tuple[FlaskResponse, int] | None:
    """The 409 that says which finalise condition is not met and from when it can be."""
    if readiness.ready:
        return None
    when = iso_z(readiness.available_at)
    if readiness.reason == contest_rules.FINALIZE_NOT_ENDED:
        message = f"Finalizing is possible after the deadline and its grace period, from {when}."
        if is_stage:
            return err("ERR_STAGE_NOT_ENDED", 409, message=message, available_at=when)
        return err("ERR_COMPETITION_NOT_ENDED", 409, message=message, available_at=when)
    if readiness.reason == contest_rules.FINALIZE_RUNS_PENDING:
        count = readiness.pending_runs
        return err(
            "ERR_EVALUATIONS_PENDING",
            409,
            message=f"{count} submissions are still waiting to be scored. "
            "Finalizing is possible once they are scored.",
            count=count,
        )
    return err(
        "ERR_FINAL_SELECTION_OPEN",
        409,
        message=f"Competitors can still choose their final submissions until {when}. "
        "Finalizing is possible after that.",
        available_at=when,
    )


def _readiness_dict(readiness: contest_rules.FinalizeReadiness) -> dict[str, Any]:
    return {
        "ready": readiness.ready,
        "reason": readiness.reason,
        "available_at": iso_z(readiness.available_at),
        "pending_runs": readiness.pending_runs,
    }


@challenges_bp.route("/<uuid:challenge_id>/finalize-status", methods=["GET"])
@role_required(["admin", "jury"])
@jury_access_required
@api.validate(
    resp=Response(HTTP_200=FinalizeStatusResponse, HTTP_404=ErrorResponse),
    tags=["Challenges"],
    security=[{"cookieAuth": []}],
)
def get_finalize_status(challenge_id: Any) -> FinalizeStatusResponse:
    """Whether the competition and each stage can be finalised now; if not, why and when."""
    challenge = db.get_or_404(Challenge, challenge_id)
    stages = Stage.query.filter_by(challenge_id=challenge_id).all()
    return FinalizeStatusResponse.model_validate(
        {
            "challenge": _readiness_dict(contest_rules.finalize_readiness(challenge)),
            "stages": [
                {
                    "stage_id": stage.id,
                    **_readiness_dict(contest_rules.finalize_readiness(challenge, stage)),
                }
                for stage in stages
            ],
        }
    )


@challenges_bp.route("/<uuid:challenge_id>/finalize", methods=["POST"])
@role_required(["jury"])
@jury_access_required
@api.validate(
    json=RevealResultsSchema,
    resp=Response(
        HTTP_200=FinalizeChallengeResponse, HTTP_400=ErrorResponse, HTTP_409=ErrorResponse
    ),
    tags=["Challenges"],
    security=[{"cookieAuth": []}],
)
def finalize_challenge(
    challenge_id: Any, json: RevealResultsSchema
) -> dict[str, Any] | tuple[FlaskResponse, int]:
    """Finalize the competition scores. Locks rankings and reveals competitor identities."""
    challenge = db.get_or_404(Challenge, challenge_id)
    if challenge.scores_finalized:
        return err("ERR_ALREADY_FINALIZED", 400)

    refused = _finalize_refusal(contest_rules.finalize_readiness(challenge), is_stage=False)
    if refused:
        return refused

    # Check if manual points are entered for all competitors for all tasks
    competitors = User.query.filter_by(role="competitor", challenge_id=challenge_id).all()
    if not competitors:
        return err("ERR_NO_COMPETITORS", 400)
    tasks = challenge.tasks

    # Precompute (competitor, task) pairs with submissions in a single query
    # (avoids the N x M per-row COUNT queries on large competitions)
    submitted_pairs = {
        (r[0], r[1])
        for r in Submission.query.with_entities(Submission.user_id, Submission.task_id)
        .filter(Submission.challenge_id == challenge_id)
        .all()
    }

    for comp in competitors:
        manual_points_dict = safe_json_loads(comp.manual_points, {})

        for task in tasks:
            # Check if this competitor has any submissions for this task
            if (comp.id, task.id) in submitted_pairs:
                pts = manual_points_dict.get(str(task.id))
                if pts is None:
                    # The alias only: the jury may still be blind to real identities
                    return err(
                        "ERR_MISSING_MANUAL_POINTS",
                        400,
                        message=(
                            f"Cannot finalize. Competitor '{comp.alias_id}' is "
                            f"missing manual points for task '{task.title}'."
                        ),
                    )

    challenge.scores_finalized = True
    challenge.reveal_results = json.reveal_results if json.reveal_results is not None else False
    record_result_snapshot(challenge, None, request.user["user_id"])
    db.session.commit()

    log_audit(
        request.user["user_id"],
        "finalize",
        "challenge",
        target_id=challenge.id,
        details={"title": challenge.title},
    )
    db.session.commit()

    invalidate_entity_cache(challenge_id)

    return {
        "message": (
            "Competition finalized! Competitor identities and "
            "private scores are now fully revealed to everyone."
        ),
        "challenge": challenge.to_dict(),
    }


@challenges_bp.route("/<uuid:challenge_id>/reveal-results", methods=["PUT"])
@role_required(["admin", "jury"])
@jury_access_required
@api.validate(
    json=RevealResultsSchema,
    resp=Response(HTTP_200=RevealResultsResponse, HTTP_400=ErrorResponse),
    tags=["Challenges"],
    security=[{"cookieAuth": []}],
)
def toggle_reveal_results(
    challenge_id: Any, json: RevealResultsSchema
) -> dict[str, Any] | tuple[FlaskResponse, int]:
    """Toggle reveal of private scores and manual points to competitors."""
    challenge = db.get_or_404(Challenge, challenge_id)
    if not challenge.scores_finalized:
        return err("ERR_SCORES_NOT_FINALIZED", 400)
    challenge.reveal_results = json.reveal_results if json.reveal_results is not None else True
    db.session.commit()

    invalidate_leaderboard_cache(challenge_id)
    return {"reveal_results": challenge.reveal_results, "challenge": challenge.to_dict()}


@challenges_bp.route("/<uuid:challenge_id>/archive", methods=["POST"])
@role_required(["admin", "jury"])
@jury_access_required
@api.validate(
    resp=Response(HTTP_200=ArchiveResponse), tags=["Challenges"], security=[{"cookieAuth": []}]
)
def archive_challenge(challenge_id: Any) -> dict[str, Any] | tuple[FlaskResponse, int]:
    """Toggle archive state. Archived challenges are hidden from competitors."""
    challenge = db.get_or_404(Challenge, challenge_id)
    challenge.is_archived = not challenge.is_archived
    db.session.commit()

    log_audit(
        request.user["user_id"],
        "archive" if challenge.is_archived else "unarchive",
        "challenge",
        target_id=challenge.id,
        details={"title": challenge.title},
    )
    db.session.commit()

    invalidate_challenge_cache(challenge_id)

    action = "archived" if challenge.is_archived else "restored"
    return {
        "message": f"Competition has been successfully {action}!",
        "challenge": challenge.to_dict(),
    }


@challenges_bp.route("/<uuid:challenge_id>/stages", methods=["POST"])
@role_required(["admin", "jury"])
@jury_access_required
@api.validate(
    json=CreateStageSchema,
    resp=Response(HTTP_201=StageResponse, HTTP_400=ErrorResponse, HTTP_409=ErrorResponse),
    tags=["Challenges"],
    security=[{"cookieAuth": []}],
)
def create_stage(
    challenge_id: Any, json: CreateStageSchema
) -> tuple[dict[str, Any], int] | tuple[FlaskResponse, int]:
    """Add a new stage to a challenge with its own deadline and score visibility rules."""
    challenge = db.get_or_404(Challenge, challenge_id)
    start_time = _to_utc(json.start_time, challenge.timezone or "UTC")
    end_time = _to_utc(json.end_time, challenge.timezone or "UTC")

    if not start_time or not end_time:
        return err("ERR_INVALID_DATE_FORMAT", 400)
    blocked = environment_service.stage_create_blocked(challenge, json.title, start_time, end_time)
    if blocked:
        return blocked

    if challenge.start_time and start_time < challenge.start_time:
        return err("ERR_STAGE_OUT_OF_COMPETITION_BOUNDS", 400)

    if challenge.end_time and end_time > challenge.end_time:
        return err("ERR_STAGE_OUT_OF_COMPETITION_BOUNDS", 400)

    stage_number = json.stage_number
    if not stage_number:
        max_num = (
            db.session.query(db.func.max(Stage.stage_number))
            .filter_by(challenge_id=challenge_id)
            .scalar()
            or 0
        )
        stage_number = max_num + 1

    stage = Stage(
        challenge_id=challenge_id,
        stage_number=stage_number,
        title=json.title,
        start_time=start_time,
        end_time=end_time,
    )

    db.session.add(stage)
    db.session.flush()
    # The first stage takes the competition's tasks, in the same transaction
    moved = stage_service.take_stageless_tasks(stage)
    details: dict[str, Any] = {"title": stage.title, "challenge_id": challenge_id}
    if moved:
        details["moved_task_ids"] = moved
    log_audit(request.user["user_id"], "create", "stage", target_id=stage.id, details=details)
    db.session.commit()
    environment_service.apply_workspace_setting(challenge)

    invalidate_entity_cache(challenge_id)

    return stage.to_dict(challenge.timezone or "UTC"), 201


def _checked_stage_environment(
    stage: Stage, json: UpdateStageSchema
) -> dict[str, Any] | tuple[FlaskResponse, int] | None:
    """The stage environment the request sets, checked; None when it sets none."""
    if "environment" not in json.model_fields_set or json.environment is None:
        return None
    if request.user["role"] != "admin":
        return err("ERR_ACCESS_DENIED", 403)
    if not environment_service.nanocolab_enabled():
        return err("ERR_NANOCOLAB_DISABLED", 422, field="environment.use_default")
    return environment_service.check_stage_choice(
        stage,
        json.environment.model_dump(),
        environment_service.user_actor(request.user["user_id"]),
    )


@challenges_bp.route("/<uuid:challenge_id>/stages/<uuid:stage_id>", methods=["PUT"])
@role_required(["admin", "jury"])
@jury_access_required
@api.validate(
    json=UpdateStageSchema,
    resp=Response(
        HTTP_200=StageResponse,
        HTTP_400=ErrorResponse,
        HTTP_403=ErrorResponse,
        HTTP_409=ErrorResponse,
        HTTP_422=ErrorResponse,
        HTTP_503=ErrorResponse,
    ),
    tags=["Challenges"],
    security=[{"cookieAuth": []}],
)
def update_stage(
    challenge_id: Any, stage_id: Any, json: UpdateStageSchema
) -> dict[str, Any] | tuple[FlaskResponse, int]:
    """Update an existing stage configuration."""
    challenge = db.get_or_404(Challenge, challenge_id)

    stage = Stage.query.filter_by(id=stage_id, challenge_id=challenge_id).first_or_404()
    fields = json.model_fields_set

    effective_start = stage.start_time
    effective_end = stage.end_time
    if "start_time" in fields:
        if json.start_time is None:
            return err("ERR_DATETIME_REQUIRED", 400)
        effective_start = _to_utc(json.start_time, challenge.timezone or "UTC")
    if "end_time" in fields:
        if json.end_time is None:
            return err("ERR_DATETIME_REQUIRED", 400)
        effective_end = _to_utc(json.end_time, challenge.timezone or "UTC")
    if effective_end <= effective_start:
        return err("ERR_INVALID_DATE_RANGE", 400)

    if challenge.start_time and effective_start < challenge.start_time:
        return err("ERR_STAGE_OUT_OF_COMPETITION_BOUNDS", 400)

    if challenge.end_time and effective_end > challenge.end_time:
        return err("ERR_STAGE_OUT_OF_COMPETITION_BOUNDS", 400)

    blocked = environment_service.window_change_blocked(
        stage.environment,
        environment_service.Owner(challenge=challenge, stage=stage),
        effective_start,
        effective_end,
    )
    if blocked:
        return blocked

    checked_env = _checked_stage_environment(stage, json)
    if isinstance(checked_env, tuple):
        return checked_env

    if "title" in fields:
        stage.title = json.title
    if "stage_number" in fields:
        stage.stage_number = json.stage_number
    if "start_time" in fields:
        stage.start_time = effective_start
    if "end_time" in fields:
        stage.end_time = effective_end

    details: dict[str, Any] = {"title": stage.title, "challenge_id": challenge_id}
    if checked_env is not None and environment_service.save_stage_choice(
        stage, checked_env, request.user["user_id"]
    ):
        details["environment"] = {
            key: checked_env.get(key)
            for key in ("use_default", "python_version", "profile_id", "gpu_type")
        }
    db.session.commit()

    log_audit(request.user["user_id"], "update", "stage", target_id=stage.id, details=details)
    db.session.commit()
    environment_service.apply_workspace_setting(challenge, request.user["user_id"])

    invalidate_entity_cache(challenge_id)

    return stage.to_dict(challenge.timezone or "UTC")


@challenges_bp.route("/<uuid:challenge_id>/stages/<uuid:stage_id>/extension", methods=["POST"])
@role_required(["admin", "jury"])
@jury_access_required
@api.validate(
    json=ExtendEndSchema,
    resp=Response(HTTP_200=StageResponse, **_EXTEND_ERRORS),
    tags=["Challenges"],
    security=[{"cookieAuth": []}],
)
def extend_stage(
    challenge_id: Any, stage_id: Any, json: ExtendEndSchema
) -> dict[str, Any] | tuple[FlaskResponse, int]:
    """Move the stage's end later, with a reason; its times are otherwise fixed."""
    challenge = db.get_or_404(Challenge, challenge_id)
    stage = Stage.query.filter_by(id=stage_id, challenge_id=challenge_id).first_or_404()
    owner = environment_service.Owner(challenge=challenge, stage=stage)
    new_end = _to_utc(json.end_time, challenge.timezone or "UTC")
    error = environment_service.extend_end(owner, new_end, json.reason, request.user["user_id"])
    if error:
        return error
    invalidate_entity_cache(challenge_id)
    return stage.to_dict(challenge.timezone or "UTC")


@challenges_bp.route("/<uuid:challenge_id>/stages/<uuid:stage_id>/reveal-results", methods=["PUT"])
@login_required
@role_required(["admin", "jury"])
@jury_access_required
@api.validate(
    json=RevealResultsSchema,
    resp=Response(HTTP_200=RevealResultsResponse, HTTP_400=ErrorResponse),
    tags=["Challenges"],
    security=[{"cookieAuth": []}],
)
def toggle_stage_reveal_results(
    challenge_id: Any, stage_id: Any, json: RevealResultsSchema
) -> dict[str, Any] | tuple[FlaskResponse, int]:
    """Toggle reveal_results on a finalized stage."""
    challenge = db.get_or_404(Challenge, challenge_id)

    stage = Stage.query.filter_by(id=stage_id, challenge_id=challenge_id).first_or_404()
    if not stage.is_finalized:
        return err("ERR_NOT_FINALIZED", 400)
    stage.reveal_results = (
        json.reveal_results if json.reveal_results is not None else not stage.reveal_results
    )
    db.session.commit()

    invalidate_entity_cache(challenge_id)
    return stage.to_dict(challenge.timezone or "UTC")


@challenges_bp.route("/<uuid:challenge_id>/stages/<uuid:stage_id>", methods=["DELETE"])
@role_required(["admin", "jury"])
@jury_access_required
@api.validate(
    resp=Response(HTTP_200=MessageResponse, HTTP_409=ErrorResponse),
    tags=["Challenges"],
    security=[{"cookieAuth": []}],
)
def delete_stage(challenge_id: Any, stage_id: Any) -> MessageResponse | tuple[FlaskResponse, int]:
    """Remove a stage from a challenge."""
    challenge = db.get_or_404(Challenge, challenge_id)

    stage = Stage.query.filter_by(id=stage_id, challenge_id=challenge_id).first_or_404()
    blocked = environment_service.stage_delete_blocked(
        environment_service.Owner(challenge=challenge, stage=stage)
    ) or stage_service.delete_refusal(stage)
    if blocked:
        return blocked
    _remove_stage(stage)

    log_audit(
        request.user["user_id"],
        "delete",
        "stage",
        target_id=stage.id,
        details={"title": stage.title, "challenge_id": challenge_id},
    )
    db.session.commit()
    environment_service.apply_workspace_setting(challenge)

    invalidate_entity_cache(challenge_id)

    return MessageResponse(message=f"Stage '{stage.title}' has been deleted.")


@challenges_bp.route("/<uuid:challenge_id>/stages/<uuid:stage_id>/finalize", methods=["POST"])
@role_required(["jury"])
@jury_access_required
@api.validate(
    json=RevealResultsSchema,
    resp=Response(HTTP_200=StageResponse, HTTP_400=ErrorResponse, HTTP_409=ErrorResponse),
    tags=["Challenges"],
    security=[{"cookieAuth": []}],
)
def finalize_stage(
    challenge_id: Any, stage_id: Any, json: RevealResultsSchema
) -> dict[str, Any] | tuple[FlaskResponse, int]:
    """Finalize a specific stage. Locks stage scores."""
    challenge = db.get_or_404(Challenge, challenge_id)

    stage = Stage.query.filter_by(id=stage_id, challenge_id=challenge_id).first_or_404()
    if stage.is_finalized:
        return err("ERR_ALREADY_FINALIZED", 400)

    refused = _finalize_refusal(contest_rules.finalize_readiness(challenge, stage), is_stage=True)
    if refused:
        return refused

    # Check if manual points are entered for all competitors for all tasks in this stage
    competitors = User.query.filter_by(role="competitor", challenge_id=challenge_id).all()
    if not competitors:
        return err("ERR_NO_COMPETITORS", 400)
    stage_tasks = Task.query.filter_by(stage_id=stage_id).all()

    # Precompute (competitor, task) pairs with submissions in a single query
    # (avoids the N x M per-row COUNT queries on large stages)
    stage_task_ids = [t.id for t in stage_tasks]
    submitted_pairs: set[tuple[Any, Any]] = set()
    if stage_task_ids:
        submitted_pairs = {
            (r[0], r[1])
            for r in Submission.query.with_entities(Submission.user_id, Submission.task_id)
            .filter(Submission.task_id.in_(stage_task_ids))
            .all()
        }

    for comp in competitors:
        manual_points_dict = safe_json_loads(comp.manual_points, {})

        for task in stage_tasks:
            # Check if this competitor has any submissions for this task
            if (comp.id, task.id) in submitted_pairs:
                pts = manual_points_dict.get(str(task.id))
                if pts is None:
                    # The alias only: the jury may still be blind to real identities
                    return err(
                        "ERR_MISSING_MANUAL_POINTS",
                        400,
                        message=(
                            f"Cannot finalize. Competitor '{comp.alias_id}' is "
                            f"missing manual points for task '{task.title}'."
                        ),
                    )

    stage.is_finalized = True
    stage.reveal_results = json.reveal_results if json.reveal_results is not None else False
    record_result_snapshot(challenge, stage, request.user["user_id"])
    db.session.commit()

    log_audit(
        request.user["user_id"],
        "finalize",
        "stage",
        target_id=stage.id,
        details={"title": stage.title, "challenge_id": challenge_id},
    )
    db.session.commit()

    invalidate_entity_cache(challenge_id)

    return stage.to_dict(challenge.timezone or "UTC")


@challenges_bp.route("/<uuid:challenge_id>/export", methods=["GET"])
@role_required(["admin", "jury"])
@jury_access_required
@api.validate(resp=Response(HTTP_200=None), tags=["Challenges"], security=[{"cookieAuth": []}])
def export_challenge(
    challenge_id: Any,
) -> tuple[Any, int, dict[str, str]]:
    """Export a challenge configuration as ZIP, including tasks, stages, and uploaded files."""

    challenge = db.get_or_404(Challenge, challenge_id)
    user_role = request.user["role"]
    data = challenge.to_dict(view_role=user_role)
    custom_folders = {str(task.id) for task in challenge.tasks if task.folder_name_custom}
    for task_data in data["tasks"]:
        task_data["folder_name_custom"] = str(task_data["id"]) in custom_folders

    fd, archive_path = tempfile.mkstemp(prefix="lavbench-challenge-", suffix=".zip")
    os.close(fd)
    try:
        with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("challenge.json", json.dumps(data, default=str, indent=2))

            # Only the files a task lists: no upload temps, nothing a crash left behind
            for task in challenge.tasks:
                for path, relative in export_files(task):
                    zf.write(path, f"tasks/{task.id}/{relative}")
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(archive_path)
        raise

    download_name = f"challenge_{challenge.title}.zip"

    archive_handle = open(archive_path, "rb")  # noqa: SIM115 — closed by the generator

    @after_this_request
    def remove_archive(response: FlaskResponse) -> FlaskResponse:
        with contextlib.suppress(OSError):
            os.unlink(archive_path)
        return response

    return stream_open_handle_response(archive_handle, "application/zip", download_name)


@challenges_bp.route("/import", methods=["POST"])
@role_required(["admin"])
@rate_limit(max_requests=5, window_seconds=120)
@release_db_before_body
@api.validate(
    resp=Response(HTTP_201=ChallengeResponse, HTTP_400=ErrorResponse),
    tags=["Challenges"],
    security=[{"cookieAuth": []}],
)
def import_challenge() -> tuple[dict[str, Any], int] | tuple[FlaskResponse, int]:
    """Import a challenge configuration from a ZIP archive."""
    if not request.content_type or "multipart/form-data" not in request.content_type:
        return err("ERR_INVALID_UPLOAD_FORMAT", 400)

    if "file" not in request.files:
        return err("ERR_FILE_REQUIRED", 400)

    f = request.files["file"]
    valid_ext, ext_err = validate_extension(f.filename, {".zip"})
    if not valid_ext:
        return err("ERR_INVALID_FILE_TYPE", 400, message=ext_err)

    max_compressed = Config.CHALLENGE_ARCHIVE_MAX_COMPRESSED_BYTES
    zip_too_large = f"The ZIP file exceeds the {format_size(max_compressed)} limit."
    if f.content_length and f.content_length > max_compressed:
        return err(
            "ERR_FILE_TOO_LARGE", 413, message=zip_too_large, limit=format_size(max_compressed)
        )

    fd, archive_path = tempfile.mkstemp(prefix="lavbench-import-", suffix=".zip")
    os.close(fd)
    zip_ref: zipfile.ZipFile | None = None
    try:
        total = 0
        with open(archive_path, "wb") as destination:
            while chunk := f.stream.read(1024 * 1024):
                total += len(chunk)
                if total > max_compressed:
                    return err(
                        "ERR_FILE_TOO_LARGE",
                        413,
                        message=zip_too_large,
                        limit=format_size(max_compressed),
                    )
                destination.write(chunk)
        if total == 0:
            return err("ERR_NO_DATA_PROVIDED", 400)

        try:
            zip_ref = zipfile.ZipFile(archive_path, "r")
            _validate_challenge_archive(zip_ref)
            info = zip_ref.getinfo("challenge.json")
            with zip_ref.open(info) as challenge_file:
                content = challenge_file.read(Config.CHALLENGE_ARCHIVE_MAX_MEMBER_BYTES + 1)
            if len(content) > Config.CHALLENGE_ARCHIVE_MAX_MEMBER_BYTES:
                raise ValueError("challenge.json exceeds the per-file size limit.")
            import_data = json.loads(content.decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError, zipfile.BadZipFile):
            logger.warning("Challenge import refused an archive", exc_info=True)
            return err("ERR_INVALID_ARCHIVE", 400)

        if not isinstance(import_data, dict):
            return err("ERR_INVALID_IMPORT_DATA", 400)

        from services.challenge_service import (
            IMPORTED_CHOICE,
            import_challenge_from_dict,
            imports_notebook_tasks,
        )

        # The same rule as creating a task: without workers or nanoColab only file tasks run
        if imports_notebook_tasks(import_data) and not notebook_mode_available():
            return notebook_mode_unavailable(422)

        try:
            challenge = import_challenge_from_dict(import_data, zip_ref=zip_ref)
        except SchemaError as e:
            return err("ERR_INVALID_TIMEZONE", 400, message=e.message)
        except ValueError:
            logger.warning("Challenge import refused its data", exc_info=True)
            return err("ERR_INVALID_IMPORT_DATA", 400)

    finally:
        if zip_ref:
            with contextlib.suppress(Exception):
                zip_ref.close()
        with contextlib.suppress(OSError):
            os.unlink(archive_path)

    imported = WorkspaceSettingSchema.model_validate(
        {key: getattr(challenge.workspace_setting, key) for key in IMPORTED_CHOICE}
    )
    timezone = challenge.timezone or "UTC"
    _save_workspace(challenge, _first_check(challenge, imported, timezone, challenge.end_time))
    log_audit(
        request.user["user_id"],
        "import",
        "challenge",
        target_id=challenge.id,
        details={"title": challenge.title},
    )
    db.session.commit()

    return challenge.to_dict(), 201


@challenges_bp.route("/<uuid:challenge_id>/audit-logs/download", methods=["GET"])
@role_required(["admin"])
@rate_limit(max_requests=5, window_seconds=60)
@api.validate(
    resp=Response(HTTP_200=None, HTTP_404=ErrorResponse),
    tags=["Challenges"],
    security=[{"cookieAuth": []}],
)
def download_audit_logs(
    challenge_id: Any,
) -> tuple[bytes, int, dict[str, str]] | tuple[FlaskResponse, int]:
    """Download challenge audit logs dynamically as a JSON stream."""
    import json
    import tempfile

    challenge = db.get_or_404(Challenge, challenge_id)

    conditions = challenge_audit_conditions(challenge)

    def audit_to_dict(log):
        return {
            "id": str(log.id),
            "admin_id": str(log.admin_id) if log.admin_id else None,
            "action_type": log.action_type,
            "target_type": log.target_type,
            "target_id": str(log.target_id) if log.target_id else None,
            "details": log.details,
            "ip_address": log.ip_address,
            "target_user_id": str(log.target_user_id) if log.target_user_id else None,
            "task_id": str(log.task_id) if log.task_id else None,
            "old_score": log.old_score,
            "new_score": log.new_score,
            "reason": log.reason,
            "timestamp": log.timestamp.isoformat() + "Z" if log.timestamp else None,
        }

    # Stream audit logs to a temp file in batches
    with tempfile.NamedTemporaryFile(delete=False, suffix=".json", mode="w") as tmp:
        tmp.write("[")
        first = True
        for log in (
            AuditLog.query.filter(or_(*conditions))
            .order_by(AuditLog.timestamp.desc())
            .yield_per(Config.AUDIT_LOG_YIELD_PER)
        ):
            if not first:
                tmp.write(",\n")
            tmp.write(json.dumps(audit_to_dict(log), indent=2))
            first = False
        tmp.write("\n]")

    with open(tmp.name, "rb") as fh:
        json_bytes = fh.read()
    os.unlink(tmp.name)
    return (
        json_bytes,
        200,
        {
            "Content-Type": "application/json",
            "Content-Disposition": attachment(f"audit_logs_{challenge.id}.json"),
        },
    )
