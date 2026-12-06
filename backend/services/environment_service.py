"""nanoColab environments: derived from the competition setting, built, synced, published and
launched."""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import time
import uuid
from collections import Counter
from collections.abc import Collection
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from flask import Response, current_app
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import defer

from config import Config
from models import (
    Challenge,
    Environment,
    Stage,
    Task,
    User,
    Workspace,
    WorkspaceSetting,
    db,
)
from services import environment_build as builds
from services.audit_service import log_action
from services.contest_rules import CLOSED, grace_period, window_state
from services.environment_package import (
    PackageError,
    build,
    content_version,
    data_gib,
    export_paths,
    fingerprint,
    package_contents,
    package_entries,
    package_plan,
    solution_path,
)
from services.environment_resolver import Pin, normalized_requirements, parse_requirements
from services.execution import notebook_runs_available
from services.nanocolab_client import (
    STAFF,
    SYSTEM,
    NanoColabClient,
    NanoColabError,
    NanoColabUnavailableError,
)
from services.nanocolab_limits import (
    LimitsUnavailableError,
    cpu_profiles,
    current_limits,
    gpu_types,
    refresh_limits,
    workspace_gib_range,
)
from services.nanocolab_problems import (
    EXPORT_RETRY_SECONDS,
    file_too_large,
    nanocolab_error,
    sync_failed,
)
from services.stage_service import stages_of
from services.status_service import live_gpu_types
from utils.cache_utils import cache_lock, get_cached, get_coordination_client, set_cached
from utils.dates import parse_iso_utc, to_tz_iso, utcnow
from utils.error_utils import err, with_retry_after
from utils.request_helpers import end_db_transaction
from utils.sse_utils import publish_environment_update
from utils.text import numbered_folder_name

logger = logging.getLogger(__name__)

ErrorResult = tuple[Response, int]

READY = "READY"
FAILED = "FAILED"
UPLOADING = "UPLOADING"
VALIDATING = "VALIDATING"
NANOCOLAB_VALIDATING = frozenset({"UPLOADING", "QUEUED", "PROCESSING"})
SYNC_ACTOR = "lavbench:job:sync"
ROSTER_ACTOR = "lavbench:job:sync_roster"
# A changed roster goes out at the next sync, an unchanged one every ten minutes
ROSTER_SWEEP_SECONDS = 600
ROSTER_KEEP_SECONDS = 7 * 86400
DEFAULT_RETENTION_DAYS = 30
WORKSPACE_DEFAULT_GIB = 10
MIN_ATTENDANCE_HEADROOM = 2
# Owner decision: test stages stop servers idle for an hour unless the admin changes it
TEST_STAGE_IDLE_SHUTDOWN_SECONDS = 3600
SYNC_LOCK_TTL = 3600
READINESS_TTL = 86400
RECONCILE_LOCK = "nanocolab_reconcile"
# Last answer from nanoColab and last time it could not be reached, for the status page
NANOCOLAB_CONTACT_KEY = "nanocolab:contact"
NANOCOLAB_CONTACT_TTL = 86400
MAX_CANCELS_PER_RUN = 20
EXTERNAL_ID_RE = re.compile(
    r"(stage|challenge)-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)
# The environment and compute a stage runs in: the competition's default, or its own
CHOICE_FIELDS = (
    "python_version",
    "requirements",
    "lock",
    "profile_id",
    "cpu_cores",
    "memory_gib",
    "gpu_type",
)
SETTING_FIELDS = ("enabled", "auto_publish", "workspace_gib", "archive_until", *CHOICE_FIELDS)


def event_external_id(stage_id: Any, challenge_id: Any) -> str:
    """nanoColab's id for the event of a stage, or of a competition without stages."""
    return f"stage-{stage_id}" if stage_id else f"challenge-{challenge_id}"


@dataclass(frozen=True)
class Owner:
    """The stage, or the competition when it has no stages, that an environment belongs to."""

    challenge: Challenge
    stage: Stage | None

    @property
    def start(self) -> datetime:
        return (self.stage or self.challenge).start_time  # type: ignore[no-any-return]

    @property
    def end(self) -> datetime:
        return (self.stage or self.challenge).end_time  # type: ignore[no-any-return]

    @property
    def external_id(self) -> str:
        return event_external_id(self.stage.id if self.stage else None, self.challenge.id)

    @property
    def title(self) -> str:
        return str((self.stage or self.challenge).title)

    @property
    def name(self) -> str:
        title = self.challenge.title
        if self.stage is not None:
            title = f"{title} - {self.stage.title}"
        return title if len(title) >= 3 else f"LavBench {title}"

    def tasks(self) -> list[Task]:
        query = Task.query.filter_by(challenge_id=self.challenge.id)
        if self.stage is not None:
            query = Task.query.filter_by(stage_id=self.stage.id)
        else:
            query = query.filter(Task.stage_id.is_(None))
        return list(query.order_by(Task.id).all())

    def environment(self, for_update: bool = False) -> Environment | None:
        """The owner's environment; ``for_update`` reads it again and locks its row to write."""
        if self.stage is not None:
            query = Environment.query.filter_by(stage_id=self.stage.id)
        else:
            query = Environment.query.filter_by(challenge_id=self.challenge.id)
        if for_update:
            query = query.with_for_update().populate_existing()
        env: Environment | None = query.first()
        return env


def nanocolab_enabled() -> bool:
    return bool(Config.NANOCOLAB_API_URL)


def workspaces_on(env: Environment | None) -> bool:
    """Students of the environment's owner work in nanoColab workspaces, so its tasks' data
    ships in a package; pass the owner's environment (``Owner.environment``,
    ``environment_for_task`` or ``task_environments`` for many)."""
    return nanocolab_enabled() and env is not None and bool(env.enabled)


def owner_of(env: Environment) -> Owner:
    stage = db.session.get(Stage, env.stage_id) if env.stage_id else None
    if stage is not None:
        return Owner(challenge=stage.challenge, stage=stage)
    return Owner(challenge=db.get_or_404(Challenge, env.challenge_id), stage=None)


def workspace_owners(challenge: Challenge) -> list[Owner]:
    """Every stage of the competition, or the competition itself when it has none."""
    stages = stages_of(challenge.id)
    if not stages:
        return [Owner(challenge=challenge, stage=None)]
    return [Owner(challenge=challenge, stage=stage) for stage in stages]


def owner_of_task(task: Task) -> Owner:
    stage = db.session.get(Stage, task.stage_id) if task.stage_id else None
    return Owner(challenge=task.challenge, stage=stage)


def environment_for_task(task: Task) -> Environment | None:
    return owner_of_task(task).environment()


def task_environments(tasks: list[Task]) -> dict[str, Environment | None]:
    """Each task's environment (its stage's, or its competition's), from one query."""
    if not tasks:
        return {}
    stage_ids = {task.stage_id for task in tasks if task.stage_id}
    challenge_ids = {task.challenge_id for task in tasks if not task.stage_id}
    rows = Environment.query.filter(
        db.or_(Environment.stage_id.in_(stage_ids), Environment.challenge_id.in_(challenge_ids))
    ).all()
    by_owner = {_owner_key(env.stage_id or env.challenge_id): env for env in rows}
    return {
        str(task.id): by_owner.get(_owner_key(task.stage_id or task.challenge_id)) for task in tasks
    }


def _utc_iso(value: datetime) -> str:
    return value.replace(tzinfo=UTC).isoformat()


def user_actor(user_id: Any) -> str:
    """nanoColab's audit actor for a LavBench user: an opaque id, never a name."""
    return f"lavbench:user:{str(user_id).lower()}"


def attendance(owner: Owner) -> int:
    """Registered students plus a headroom percentage, at least two spare seats."""
    registered = int(
        User.query.filter_by(role="competitor", challenge_id=owner.challenge.id).count()
    )
    headroom = max(
        math.ceil(registered * Config.NANOCOLAB_ATTENDANCE_HEADROOM_PERCENT / 100),
        MIN_ATTENDANCE_HEADROOM,
    )
    return min(registered + headroom, int(current_limits()["events"]["max_attendance"]))


def _attendance(owner: Owner) -> int | None:
    """The attendance to show; unknown until nanoColab sends its limits."""
    try:
        return attendance(owner)
    except LimitsUnavailableError:
        return None


def closes_at(env: Environment | None, owner: Owner) -> datetime:
    """When the workspaces close: the time sent at publish, else the end plus the grace."""
    if env is not None and env.closes_at is not None:
        return env.closes_at  # type: ignore[no-any-return]
    return owner.end + grace_period()


def default_archive_until(env: Environment | None, owner: Owner) -> datetime:
    return closes_at(env, owner) + timedelta(days=DEFAULT_RETENTION_DAYS)


def retention_days(env: Environment, owner: Owner) -> int:
    archive_until = env.archive_until or default_archive_until(env, owner)
    days = math.ceil((archive_until - closes_at(env, owner)).total_seconds() / 86400)
    return max(1, min(days, int(current_limits()["events"]["retention_days_max"])))


def idle_shutdown_seconds(env: Environment, owner: Owner) -> int | None:
    """When nanoColab stops an idle server: test stages only, never during a contest."""
    if owner.stage is None or not owner.stage.is_test:
        return None
    if env.idle_shutdown_seconds is None:
        return TEST_STAGE_IDLE_SHUTDOWN_SECONDS
    return env.idle_shutdown_seconds or None


def event_payload(
    env: Environment,
    owner: Owner,
    actor: str,
    published: bool,
    extension_reason: str | None = None,
) -> dict[str, Any]:
    """The full desired state; after publish attendance and retention only grow."""
    frozen = env.is_published
    payload: dict[str, Any] = {
        "name": owner.name[:200],
        "starts_at": _utc_iso(owner.start),
        "ends_at": _utc_iso(closes_at(env, owner)),
        "profile": {
            "compute_kind": env.compute_kind,
            "cpu_cores": env.cpu_cores,
            "memory_gib": env.memory_gib,
            # The work space only: nanoColab adds the package and filesystem overhead
            "disk_gib": env.workspace_gib,
            "gpu_type": env.gpu_type if env.compute_kind == "GPU" else None,
        },
        "image_id": env.image_id,
        "asset_version": env.asset_version,
        "max_attendance": max(env.max_attendance or 0, attendance(owner))
        if frozen
        else attendance(owner),
        "retention_days": max(env.retention_days or 0, retention_days(env, owner))
        if frozen
        else retention_days(env, owner),
        "idle_shutdown_seconds": idle_shutdown_seconds(env, owner),
        "published": published,
        "export_paths": export_paths(owner.tasks()),
        "actor": actor,
        "actor_role": SYSTEM if actor.startswith("lavbench:job:") else STAFF,
    }
    if extension_reason:
        payload["extension_reason"] = extension_reason
    return payload


def _window(env: Environment) -> tuple[datetime, datetime]:
    owner = owner_of(env)
    return owner.start, closes_at(env, owner)


def find_overlap(
    challenge_id: Any, start: datetime, ends_at: datetime, exclude_id: Any = None
) -> Environment | None:
    """Another enabled environment of the competition whose window overlaps this one."""
    # A student has one Hub server, and every student of a competition is in all of its stages
    stage_ids = [s.id for s in Stage.query.filter_by(challenge_id=challenge_id).all()]
    candidates: list[Environment] = Environment.query.filter(
        Environment.enabled.is_(True),
        db.or_(
            Environment.challenge_id == challenge_id,
            Environment.stage_id.in_(stage_ids) if stage_ids else db.false(),
        ),
    ).all()
    for other in candidates:
        if exclude_id is not None and str(other.id) == str(exclude_id):
            continue
        other_start, other_end = _window(other)
        if other_start < ends_at and start < other_end:
            return other
    return None


def overlap_error(first: str, second: str) -> ErrorResult:
    return err(
        "ERR_ENVIRONMENT_OVERLAP",
        409,
        message=f"{first}, {second} would have workspaces open at the same time, counting the "
        "grace period after each end. A student has one workspace at a time, so leave a gap "
        "between them.",
        stages=f"{first}, {second}",
    )


def _overlap_with(owner_title: str, other: Environment) -> ErrorResult:
    return overlap_error(owner_title, owner_of(other).title)


def windows_overlap(windows: list[tuple[str, datetime, datetime]]) -> ErrorResult | None:
    """The first two of these ``(title, start, ends_at)`` windows that overlap, as an error."""
    for index, (title, start, ends_at) in enumerate(windows):
        for other_title, other_start, other_ends_at in windows[index + 1 :]:
            if start < other_ends_at and other_start < ends_at:
                return overlap_error(title, other_title)
    return None


# ── Locks used by the stage, competition and task routes ──


def window_change_blocked(
    env: Environment | None, owner: Owner, new_start: datetime, new_end: datetime
) -> ErrorResult | None:
    """Times move freely until the start or publish; after that only Extend moves the end."""
    if (new_start, new_end) != (owner.start, owner.end) and started_or_published(env, owner):
        return err("ERR_TIMES_LOCKED", 409)
    if env is None or not env.enabled:
        return None
    other = find_overlap(owner.challenge.id, new_start, new_end + grace_period(), exclude_id=env.id)
    if other is not None:
        return _overlap_with(owner.title, other)
    return None


def delete_blocked(envs: list[Environment | None]) -> ErrorResult | None:
    if any(env is not None and env.is_published for env in envs):
        return err("ERR_ENVIRONMENT_LOCKED", 409)
    return None


def stage_delete_blocked(owner: Owner) -> ErrorResult | None:
    """A stage stays once it has started or its workspaces are published."""
    if started_or_published(owner.environment(), owner):
        return err("ERR_STAGE_LOCKED", 409)
    return None


def stage_create_blocked(
    challenge: Challenge, title: str, start: datetime, end: datetime
) -> ErrorResult | None:
    """A started or published competition gets no first stage; a new stage must not overlap."""
    env = Owner(challenge=challenge, stage=None).environment()
    if env is not None and env.is_published:
        return err("ERR_ENVIRONMENT_LOCKED", 409)
    # A first stage would move the started competition's tasks into a new window
    if challenge.is_started and not challenge.stages:
        return err("ERR_FIRST_STAGE_AFTER_START", 409)
    if not challenge.workspace_setting.enabled:
        return None
    ends_at = end + grace_period()
    for owner in workspace_owners(challenge):
        if owner.stage is None:
            continue
        if start < closes_at(owner.environment(), owner) and owner.start < ends_at:
            return overlap_error(title, owner.title)
    return None


def challenge_environments(challenge: Challenge) -> list[Environment | None]:
    envs: list[Environment | None] = [Owner(challenge=challenge, stage=None).environment()]
    stages = Stage.query.filter_by(challenge_id=challenge.id).all()
    envs.extend(Owner(challenge=challenge, stage=stage).environment() for stage in stages)
    return envs


def published_owners(challenge_id: Any) -> set[str | None]:
    """Owners with a published environment: stage ids, and None for the competition itself."""
    stage_ids = db.session.query(Stage.id).filter(Stage.challenge_id == challenge_id)
    rows = (
        db.session.query(Environment.stage_id)
        .filter(
            Environment.published_at.isnot(None),
            db.or_(
                Environment.challenge_id == challenge_id,
                Environment.stage_id.in_(stage_ids),
            ),
        )
        .all()
    )
    return {_owner_key(stage_id) for (stage_id,) in rows}


def _owner_key(stage_id: Any) -> str | None:
    return str(uuid.UUID(str(stage_id))) if stage_id else None


def owner_published(published: set[str | None], stage_id: Any) -> bool:
    """The single rule: a task's public files and folder freeze with its owner's publish."""
    return _owner_key(stage_id) in published


def task_files_locked(challenge: Challenge, stage_ids: list[Any]) -> ErrorResult | None:
    """Public task files ship in the published package, so they freeze with it."""
    published = published_owners(challenge.id)
    if any(owner_published(published, stage_id) for stage_id in stage_ids):
        return err("ERR_TASK_FILES_LOCKED", 409)
    return None


def _stage_folders(challenge_id: Any, stage_id: Any, exclude_task_id: Any = None) -> set[str]:
    """Folder names used in the stage, or by the competition's tasks without a stage."""
    query = db.session.query(Task.folder_name).filter(Task.challenge_id == challenge_id)
    query = query.filter(Task.stage_id == stage_id if stage_id else Task.stage_id.is_(None))
    if exclude_task_id is not None:
        query = query.filter(Task.id != exclude_task_id)
    return {name for (name,) in query.all() if name}


def folder_name_taken(
    challenge_id: Any, stage_id: Any, folder_name: str, exclude_task_id: Any = None
) -> bool:
    return folder_name in _stage_folders(challenge_id, stage_id, exclude_task_id)


def unique_folder_name(
    challenge_id: Any,
    stage_id: Any,
    folder_name: str,
    reserved: Collection[str] = (),
    exclude_task_id: Any = None,
) -> str:
    """The name, or the first free ``name-2``, ``name-3``... in the stage; ``reserved`` names
    are taken by tasks not stored yet."""
    taken = _stage_folders(challenge_id, stage_id, exclude_task_id) | set(reserved)
    candidate, number = folder_name, 2
    while candidate in taken:
        candidate = numbered_folder_name(folder_name, number)
        number += 1
    return candidate


def folder_locked(task: Task) -> ErrorResult | None:
    if owner_published(published_owners(task.challenge_id), task.stage_id):
        return err("ERR_ENVIRONMENT_LOCKED", 409)
    return None


# ── Readiness cache and status ──


def _readiness_key(env_id: Any) -> str:
    return f"nanocolab:readiness:{env_id}"


def cached_readiness(env: Environment) -> dict[str, Any] | None:
    value = get_cached(_readiness_key(env.id))
    return value if isinstance(value, dict) else None


def _store_readiness(env: Environment, readiness: dict[str, Any]) -> None:
    now = utcnow()
    status = str(readiness.get("status") or "PREPARING")
    previous = cached_readiness(env) or {}
    since = previous.get("preparing_since") if previous.get("status") == status else None
    entry = {
        "status": status,
        "message": str(readiness.get("message") or "")[:500],
        "retry_after": int(readiness.get("retry_after_seconds") or 10),
        "fetched_at": _utc_iso(now),
        "preparing_since": since or (_utc_iso(now) if status == "PREPARING" else None),
    }
    set_cached(_readiness_key(env.id), entry, timeout=READINESS_TTL)


def _error_fields(env: Environment) -> dict[str, Any]:
    fields = env.package_error_fields or {}
    return {key: fields.get(key) for key in ("limit", "detail", "folder", "reason")}


def environment_status(env: Environment | None, timezone: str = "UTC") -> dict[str, Any]:
    """Admin and jury chip: off, uploading, preparing, ready, problem or unknown."""
    status: dict[str, Any] = {
        "state": "off",
        "published": bool(env and env.is_published),
        "progress": None,
        "since": None,
        "alert": False,
        "code": None,
        "message": None,
        "limit": None,
        "detail": None,
        "folder": None,
        "reason": None,
        "fetched_at": None,
    }
    if env is None or not env.enabled:
        return status
    if env.package_state == FAILED:
        return {
            **status,
            "state": "problem",
            "code": env.package_error_code,
            "message": env.package_error,
            **_error_fields(env),
        }
    if env.build_state == builds.FAILED and not env.is_published:
        return {
            **status,
            "state": "problem",
            "code": "ERR_ENVIRONMENT_BUILD_FAILED",
            "message": env.build_error,
        }
    if digest_mismatch(env):
        return {**status, "state": "problem", "code": "ERR_ENVIRONMENT_DIGEST_MISMATCH"}
    if env.sync_error:
        return {
            **status,
            "state": "problem",
            "code": "ERR_ENVIRONMENT_SYNC_FAILED",
            "message": env.sync_error,
        }
    if env.package_state == UPLOADING:
        return {**status, "state": "uploading", "progress": env.package_progress}
    if not draft_ready(env):
        return {**status, "state": "preparing"}
    if not env.is_published:
        return {**status, "state": "ready"}
    readiness = cached_readiness(env)
    fetched_at = parse_iso_utc(readiness.get("fetched_at")) if readiness else None
    if readiness is None or fetched_at is None:
        return {**status, "state": "unknown"}
    status["fetched_at"] = to_tz_iso(fetched_at, timezone)
    if (utcnow() - fetched_at).total_seconds() > Config.NANOCOLAB_STATUS_STALE_SECONDS:
        return {**status, "state": "unknown"}
    if readiness["status"] == "READY":
        return {**status, "state": "ready"}
    if readiness["status"] == "BLOCKED":
        return {**status, "state": "problem", "message": readiness.get("message")}
    since = parse_iso_utc(readiness.get("preparing_since")) or fetched_at
    alert_after = timedelta(minutes=Config.NANOCOLAB_PREPARING_ALERT_MINUTES)
    return {
        **status,
        "state": "preparing",
        "since": to_tz_iso(since, timezone),
        "alert": utcnow() - since > alert_after,
        "message": readiness.get("message"),
    }


def student_window(env: Environment, owner: Owner) -> str:
    """not_open, open or closed for students: the window rule plus publish; an emergency
    freeze pauses submissions only, so the workspaces stay open through it."""
    now = utcnow()
    state = window_state(owner.challenge, owner.stage, now).state
    if state == CLOSED or now >= closes_at(env, owner):
        return "closed"
    if not env.is_published or now < owner.start:
        return "not_open"
    return "open"


def student_status(env: Environment, owner: Owner) -> str:
    """One word for the task card: not_open, preparing, ready, unknown or closed."""
    window = student_window(env, owner)
    if window != "open":
        return window
    state = environment_status(env)["state"]
    return state if state in ("ready", "unknown") else "preparing"


def environment_phase(env: Environment | None, owner: Owner) -> str:
    """Admin and jury phase line: off, unpublished, overdue, published, open or ended."""
    if env is None or not env.enabled:
        return "off"
    now = utcnow()
    if now >= closes_at(env, owner):
        return "ended"
    if not env.is_published:
        return "overdue" if now >= owner.start else "unpublished"
    return "open" if now >= owner.start else "published"


def auto_publish_at(env: Environment | None, owner: Owner) -> datetime | None:
    """When the sync publishes an unpublished environment by itself, or None."""
    if env is None or not env.enabled or not env.auto_publish or env.is_published:
        return None
    return owner.start - timedelta(hours=Config.NANOCOLAB_AUTO_PUBLISH_LEAD_HOURS)


def auto_publish_due(env: Environment, owner: Owner, now: datetime) -> bool:
    """True once an automatic publish should have happened but has not yet."""
    publish_at = auto_publish_at(env, owner)
    return publish_at is not None and now >= publish_at


def setting_locked(envs: list[Environment | None]) -> bool:
    """True when every stage's workspaces are published, so the setting can no longer change."""
    return bool(envs) and all(env is not None and env.is_published for env in envs)


def started_or_published(env: Environment | None, owner: Owner) -> bool:
    """True once the owner's start has passed or its workspaces are published."""
    return (env is not None and env.is_published) or utcnow() >= owner.start


def attach_time_locks(payload: dict[str, Any], challenge: Challenge) -> dict[str, Any]:
    """Set times_locked and can_extend on a staff payload of the competition and its stages."""
    listed: list[Stage] = list(challenge.stages)
    stages = {str(stage.id): stage for stage in listed}
    rows = Environment.query.filter(
        db.or_(
            Environment.challenge_id == challenge.id,
            Environment.stage_id.in_([stage.id for stage in stages.values()])
            if stages
            else db.false(),
        )
    ).all()
    by_owner = {str(env.stage_id) if env.stage_id else None: env for env in rows}
    now = utcnow()

    def flags(stage: Stage | None) -> dict[str, bool]:
        owner = Owner(challenge=challenge, stage=stage)
        env = by_owner.get(str(stage.id) if stage else None)
        locked = started_or_published(env, owner)
        return {"times_locked": locked, "can_extend": locked and now < closes_at(env, owner)}

    payload.update(flags(None))
    for row in payload.get("stages") or []:
        row.update(flags(stages[str(row["id"])]))
    return payload


def environment_frozen(env: Environment | None, owner: Owner) -> bool:
    """A chosen environment and compute freeze once the workspaces are published or the stage
    (or the competition without stages) starts; one not chosen yet still takes its first."""
    return env is not None and bool(env.lock) and started_or_published(env, owner)


def every_environment_frozen(rows: list[tuple[Environment | None, Owner]]) -> bool:
    """True when no stage's environment can change, so the competition's choice is locked."""
    return bool(rows) and all(environment_frozen(env, owner) for env, owner in rows)


def environment_data_gib(owner: Owner) -> int:
    """The task data's size in GiB, measured from the files, which publishing freezes."""
    try:
        return data_gib(package_contents(owner.tasks()))
    except PackageError:
        return 0


def build_dict(env: Environment | None, show_message: bool) -> dict[str, Any]:
    """The environment image's build, as the setup screens show it."""
    if env is None:
        return {"state": builds.NONE, "error_code": None, "error": None, "digest": None}
    return {
        "state": env.build_state,
        "error_code": env.build_error_code,
        "error": env.build_error if show_message else None,
        "digest": env.image_digest if env.build_state == builds.READY else None,
    }


def environment_dict(
    env: Environment | None, owner: Owner, show_message: bool = True
) -> dict[str, Any]:
    """Settings and status; nanoColab's raw texts (status message, build error) are for admins."""
    timezone = owner.challenge.timezone or "UTC"
    source: Environment | WorkspaceSetting = env or owner.challenge.workspace_setting
    archive_until = env.archive_until if env else None
    status = environment_status(env, timezone)
    if not show_message:
        status["message"] = None
    workspace_gib = int(source.workspace_gib)
    data = environment_data_gib(owner)
    publish_at = auto_publish_at(env, owner)
    # Once due it is no longer a time ahead; the phase line then says it publishes when ready
    if publish_at is not None and utcnow() >= publish_at:
        publish_at = None
    return {
        "id": env.id if env else None,
        "challenge_id": owner.challenge.id,
        "stage_id": owner.stage.id if owner.stage else None,
        "stage_title": owner.stage.title if owner.stage else None,
        "enabled": bool(env and env.enabled),
        "auto_publish": bool(env and env.auto_publish),
        "published_at": to_tz_iso(env.published_at, timezone) if env and env.published_at else None,
        "follows_default": env.follows_default if env else True,
        "locked": environment_frozen(env, owner),
        "python_version": source.python_version,
        "requirements": source.requirements,
        "profile_id": source.profile_id,
        "compute_kind": "GPU" if source.gpu_type else "CPU",
        "cpu_cores": source.cpu_cores,
        "memory_gib": source.memory_gib,
        "gpu_type": source.gpu_type,
        "workspace_gib": workspace_gib,
        "data_gib": data,
        "disk_gib": workspace_gib + data,
        "idle_shutdown_seconds": idle_shutdown_seconds(env, owner) if env else None,
        "image_id": env.image_id if env else "",
        "image_digest": env.image_digest if env else None,
        "build": build_dict(env, show_message),
        "archive_until": to_tz_iso(archive_until or default_archive_until(env, owner), timezone),
        "max_attendance": env.max_attendance if env and env.is_published else _attendance(owner),
        "starts_at": to_tz_iso(owner.start, timezone),
        "closes_at": to_tz_iso(closes_at(env, owner), timezone),
        "asset_version": env.asset_version if env else None,
        "folders": [task.folder_name for task in owner.tasks()],
        "status": status,
        "phase": environment_phase(env, owner),
        "auto_publish_at": to_tz_iso(publish_at, timezone) if publish_at else None,
    }


# ── Competition setting and stage choices ──


def workspace_catalog() -> dict[str, Any] | ErrorResult:
    """The Python versions nanoColab builds and the compute it offers, for the setup forms."""
    client = NanoColabClient.from_config()
    if client is None:
        return err("ERR_NANOCOLAB_UNAVAILABLE", 503)
    try:
        catalog = client.catalog()
    except NanoColabError as exc:
        logger.warning("nanoColab image catalog failed: %s", exc.message)
        return nanocolab_error(exc)
    refresh_limits(client)
    versions = [
        {key: base[key] for key in ("version", "python", "name", "default")}
        for base in builds.python_bases(catalog["images"])
    ]
    try:
        low, high = workspace_gib_range()
        return {
            "python_versions": versions,
            "profiles": cpu_profiles(),
            "gpu_types": worker_gpu_types(gpu_types()),
            "workspace_gib": {"min": low, "max": high, "default": default_workspace_gib()},
        }
    except LimitsUnavailableError as exc:
        return nanocolab_error(exc)


def worker_gpu_types(offered: list[str]) -> list[str]:
    """The offered GPU types a live worker has, so graded runs get the workspace's GPU.

    Without evaluation workers (NOTEBOOK_RUNNER=none) a GPU only serves the workspaces.
    """
    if not offered or not notebook_runs_available():
        return offered
    live = live_gpu_types()
    return [gpu for gpu in offered if gpu in live]


def compute_choice(
    profile_id: str, gpu_type: str | None, field: str
) -> dict[str, Any] | ErrorResult:
    """nanoColab's CPU profile (its default when none is named) and an offered GPU type."""
    profiles = cpu_profiles()
    profile = next(
        (p for p in profiles if p["id"] == profile_id or (not profile_id and p["default"])), None
    )
    if profile is None:
        names = ", ".join(str(p["name"]) for p in profiles)
        return err(
            "ERR_INVALID_WORKSPACE_PROFILE",
            422,
            message=f"Machine must be one of: {names}.",
            field=f"{field}profile_id",
            allowed=names,
        )
    offered = gpu_types()
    if gpu_type and gpu_type not in offered:
        allowed = ", ".join(offered)
        return err(
            "ERR_INVALID_GPU_TYPE",
            422,
            message=f"GPU must be one of: {allowed}." if offered else "nanoColab offers no GPU.",
            field=f"{field}gpu_type",
            allowed=allowed,
        )
    if gpu_type and not worker_gpu_types([gpu_type]):
        return err(
            "ERR_GPU_TYPE_NO_WORKER",
            422,
            message=f"No live evaluation worker has the {gpu_type} GPU, so runs could not use it.",
            field=f"{field}gpu_type",
        )
    return {
        "profile_id": profile["id"],
        "cpu_cores": profile["cpu_cores"],
        "memory_gib": profile["memory_gib"],
        "gpu_type": gpu_type or None,
    }


def check_choice(
    stored: dict[str, Any],
    values: dict[str, Any],
    *,
    field: str,
    name: str,
    actor: str,
    frozen: bool,
) -> dict[str, Any] | ErrorResult:
    """Check a Python version, requirements and compute against what is stored.

    Only a changed choice, or one nanoColab has not checked yet (no lock), asks nanoColab, so
    other edits work while it is down. Returns the stored values with the changes and the
    resolved lock.
    """
    requirements = normalized_requirements(values.get("requirements") or "")
    python_version = values.get("python_version") or stored["python_version"]
    profile_id = values.get("profile_id") or stored["profile_id"]
    gpu_type = values.get("gpu_type") or None
    unchecked = stored["lock"] is None
    environment_changed = unchecked or (python_version, requirements) != (
        stored["python_version"],
        stored["requirements"],
    )
    compute_changed = unchecked or (profile_id, gpu_type) != (
        stored["profile_id"],
        stored["gpu_type"],
    )
    choice = dict(stored)
    if not environment_changed and not compute_changed:
        return choice
    if frozen and not unchecked:
        changed = {
            "python_version": python_version,
            "requirements": requirements,
            "profile_id": profile_id,
            "gpu_type": gpu_type,
        }
        first = next(key for key, value in changed.items() if value != stored[key])
        return err("ERR_ENVIRONMENT_FROZEN", 409, field=f"{field}{first}")
    # Nothing is written yet, so no connection waits on nanoColab or the package index
    end_db_transaction()
    if compute_changed:
        refresh_limits()
        try:
            compute = compute_choice(profile_id, gpu_type, field)
        except LimitsUnavailableError as exc:
            return nanocolab_error(exc)
        if isinstance(compute, tuple):
            return compute
        choice.update(compute)
    if environment_changed:
        prepared = builds.prepare(python_version, requirements, field=field, name=name, actor=actor)
        if isinstance(prepared, tuple):
            return prepared
        choice.update(prepared)
    return choice


def _setting_values(setting: WorkspaceSetting) -> dict[str, Any]:
    return {key: getattr(setting, key) for key in SETTING_FIELDS}


def default_workspace_gib() -> int:
    """LavBench's storage default, clamped into the range nanoColab accepts."""
    low, high = workspace_gib_range()
    return min(max(WORKSPACE_DEFAULT_GIB, low), high)


def workspace_limits_error(values: dict[str, Any], ends_at: datetime) -> ErrorResult | None:
    """The storage and archive date against nanoColab's limits."""
    low, high = workspace_gib_range()
    if not low <= values["workspace_gib"] <= high:
        return err(
            "ERR_INVALID_WORKSPACE_SIZE",
            422,
            message=f"Storage per student must be between {low} and {high} GiB.",
            field="workspace.workspace_gib",
            min=low,
            max=high,
        )
    archive_until = values["archive_until"]
    latest = ends_at + timedelta(days=int(current_limits()["events"]["retention_days_max"]))
    if archive_until is not None and not ends_at < archive_until <= latest:
        return err("ERR_INVALID_ARCHIVE_DATE", 422, field="workspace.archive_until")
    return None


def check_workspace_setting(
    challenge: Challenge, values: dict[str, Any], ends_at: datetime, actor: str
) -> dict[str, Any] | ErrorResult:
    """Check a setting against the competition's end plus grace; adds the lock and resources."""
    stored = _setting_values(challenge.workspace_setting)
    rows = [(owner.environment(), owner) for owner in workspace_owners(challenge)]
    workspace_keys = ("enabled", "auto_publish", "workspace_gib", "archive_until")
    locked = setting_locked([env for env, _ in rows])
    if values["workspace_gib"] is None and (locked or not values["enabled"]):
        values["workspace_gib"] = stored["workspace_gib"]
    if locked and any(values[key] != stored[key] for key in workspace_keys):
        return err("ERR_ENVIRONMENT_LOCKED", 409)
    if values["enabled"]:
        # Nothing is written yet, so no connection waits on nanoColab
        end_db_transaction()
        refresh_limits()
        try:
            if values["workspace_gib"] is None:
                values["workspace_gib"] = default_workspace_gib()
            refused = workspace_limits_error(values, ends_at)
        except LimitsUnavailableError as exc:
            return nanocolab_error(exc)
        if refused:
            return refused
    choice = check_choice(
        {key: stored[key] for key in CHOICE_FIELDS},
        values,
        field="workspace.",
        name=challenge.title,
        actor=actor,
        frozen=every_environment_frozen(rows),
    )
    if isinstance(choice, tuple):
        return choice
    return {**{key: values[key] for key in workspace_keys}, **choice}


def save_workspace_setting(challenge: Challenge, values: dict[str, Any]) -> bool:
    """Store a checked setting; True when it changed."""
    setting = challenge.workspace_setting
    changed = _setting_values(setting) != {key: values[key] for key in SETTING_FIELDS}
    for key in SETTING_FIELDS:
        setattr(setting, key, values[key])
    return changed


def _take_choice(env: Environment, choice: dict[str, Any], actor_id: Any) -> None:
    """Give the environment a Python version, requirements and compute; changed ones rebuild.

    The lock counts as the same when it was resolved from the same Python version and
    requirements, since the sync resolves it again when nanoColab's required packages change.
    """
    same = bool(env.lock) == bool(choice["lock"]) and (env.python_version, env.requirements) == (
        choice["python_version"],
        choice["requirements"],
    )
    env.profile_id = choice["profile_id"]
    env.cpu_cores = choice["cpu_cores"]
    env.memory_gib = choice["memory_gib"]
    env.gpu_type = choice["gpu_type"] or None
    env.compute_kind = "GPU" if env.gpu_type else "CPU"
    env.python_version = choice["python_version"]
    env.requirements = choice["requirements"]
    if same and env.build_state != builds.NONE:
        return
    env.lock = choice["lock"]
    builds.reset_build(env)
    env.requested_by = actor_id


def _derive(env: Environment, owner: Owner, setting: WorkspaceSetting, actor_id: Any) -> None:
    for key in ("enabled", "auto_publish", "workspace_gib", "archive_until"):
        setattr(env, key, getattr(setting, key))
    env.sync_error = None
    if env.follows_default and not environment_frozen(env, owner):
        _take_choice(env, {key: getattr(setting, key) for key in CHOICE_FIELDS}, actor_id)


def needs_sync(env: Environment) -> bool:
    """Workspaces to keep in step with nanoColab, or an image still to build."""
    return bool(env.enabled or env.build_state in builds.ACTIVE_STATES)


def new_environment(owner: Owner) -> Environment:
    # Column defaults apply only at insert, and the derivation reads these before it
    env = Environment(
        stage_id=owner.stage.id if owner.stage else None,
        challenge_id=None if owner.stage else owner.challenge.id,
        follows_default=True,
        build_state=builds.NONE,
        enabled=False,
    )
    db.session.add(env)
    return env


def apply_workspace_setting(challenge: Challenge, actor_id: Any = None) -> None:
    """Derive every unpublished environment of the competition from its setting, then sync."""
    setting = challenge.workspace_setting
    owners = workspace_owners(challenge)
    if owners[0].stage is not None:
        _retire_competition_environment(challenge)
    to_sync = []
    for owner in owners:
        env = owner.environment(for_update=True) or new_environment(owner)
        if not env.is_published:
            _derive(env, owner, setting, actor_id)
        if needs_sync(env):
            to_sync.append(env)
    db.session.commit()
    for env in to_sync:
        enqueue_sync(env.id)
    publish_environment_update(challenge.id)


def _retire_competition_environment(challenge: Challenge) -> None:
    """Once a competition has stages they own its tasks: its own environment is turned off,
    so it never overlaps a stage, and kept with its draft event, which a cancel would make
    unusable when every stage is deleted again. A published one refuses the first stage."""
    env = Owner(challenge=challenge, stage=None).environment(for_update=True)
    if env is not None and not env.is_published:
        env.enabled = False


def stage_choice_values(env: Environment) -> dict[str, Any]:
    return {key: getattr(env, key) for key in CHOICE_FIELDS}


def check_stage_choice(
    stage: Stage, values: dict[str, Any], actor: str
) -> dict[str, Any] | ErrorResult:
    """Check a stage's own environment and compute, or its return to the competition's."""
    setting = stage.challenge.workspace_setting
    owner = Owner(challenge=stage.challenge, stage=stage)
    env = owner.environment()
    frozen = environment_frozen(env, owner)
    follows = env is None or env.follows_default
    if frozen and follows != values["use_default"]:
        return err("ERR_ENVIRONMENT_FROZEN", 409, field="environment.use_default")
    if values["use_default"]:
        return {"use_default": True}
    # A stage that follows the competition starts its own choice from the competition's
    source = env if env is not None and env.lock else setting
    choice = check_choice(
        {key: getattr(source, key) for key in CHOICE_FIELDS},
        values,
        field="environment.",
        name=owner.name,
        actor=actor,
        frozen=frozen,
    )
    if isinstance(choice, tuple):
        return choice
    return {"use_default": False, **choice}


def save_stage_choice(stage: Stage, checked: dict[str, Any], actor_id: Any) -> bool:
    """Store a checked stage choice; True when it changed. The caller applies the setting."""
    owner = Owner(challenge=stage.challenge, stage=stage)
    env = owner.environment(for_update=True) or new_environment(owner)
    if environment_frozen(env, owner):
        return False
    before = (env.follows_default, stage_choice_values(env))
    env.follows_default = bool(checked["use_default"])
    if not env.follows_default:
        _take_choice(env, {key: checked[key] for key in CHOICE_FIELDS}, actor_id)
    return before != (env.follows_default, stage_choice_values(env))


def retry_build(env: Environment, actor_id: Any) -> None:
    """Ask nanoColab again for a failed build; it rebuilds a failed environment on request.

    A frozen environment may build again, since the requirements it builds stay the same.
    """
    env = builds.row_for_update(env)
    if env.build_state != builds.FAILED:
        return
    env.build_state = builds.WAITING
    env.build_error_code = env.build_error = None
    env.requested_by = actor_id
    log_action(
        admin_id=actor_id,
        action_type="retry_build",
        target_type="environment",
        target_id=env.id,
        details={"python_version": env.python_version},
    )
    db.session.commit()
    enqueue_sync(env.id)
    publish_environment_update(owner_of(env).challenge.id)
    return None


COMPUTE_KEYS = ("profile_id", "cpu_cores", "memory_gib", "gpu_type")


def _pins(env: Environment) -> set[Pin]:
    return set(parse_requirements(env.requirements or ""))


def differences_from_test_stage(challenge: Challenge) -> list[dict[str, Any]]:
    """Each contest stage whose Python, listed packages or compute differ from the test stage's.

    Packages compare the listed pins, not the lock, since another Python resolves another
    lock from the same pins.
    """
    stages = list(challenge.stages)
    test_stage = next((stage for stage in stages if stage.is_test), None)
    if test_stage is None:
        return []
    # One query for every stage, without the locks, since admin lists build this per competition
    envs = {
        env.stage_id: env
        for env in Environment.query.filter(Environment.stage_id.in_([s.id for s in stages]))
        .options(defer(Environment.lock))
        .all()
    }
    test_env = envs.get(test_stage.id)
    if test_env is None:
        return []
    test_pins = _pins(test_env)
    differences = []
    for stage in stages:
        env = envs.get(stage.id)
        if env is None or stage.is_test:
            continue
        differs = [
            name
            for name, differ in (
                ("python_version", env.python_version != test_env.python_version),
                ("packages", _pins(env) != test_pins),
                ("compute", any(getattr(env, k) != getattr(test_env, k) for k in COMPUTE_KEYS)),
            )
            if differ
        ]
        if differs:
            differences.append({"stage_title": stage.title, "differs": differs})
    return differences


def enqueue_sync(environment_id: Any) -> None:
    from tasks import sync_environment as sync_task

    try:
        sync_task.apply_async(
            args=[str(environment_id)], expires=Config.NANOCOLAB_SYNC_INTERVAL_SECONDS
        )
    except Exception:
        logger.exception("Could not queue the environment sync for %s", environment_id)


# ── Sync loop ──


def _problem_signature(env: Environment) -> tuple[str | None, str | None, str | None]:
    drift = "ERR_ENVIRONMENT_DIGEST_MISMATCH" if digest_mismatch(env) else None
    return env.package_error_code, drift, env.sync_error


def _package_failed(
    env: Environment, code: str, message: str, fields: dict[str, str] | None = None
) -> None:
    env.package_state = FAILED
    env.package_error_code = code
    env.package_error = message[:500]
    env.package_error_fields = fields or None
    env.package_progress = 0


def _apply_asset(env: Environment, asset: dict[str, Any]) -> None:
    state = str(asset.get("state") or "")
    if state == READY:
        env.package_state, env.package_progress = READY, 100
        env.package_error_code = env.package_error = env.package_error_fields = None
    elif state in NANOCOLAB_VALIDATING:
        env.package_state = VALIDATING
    else:
        message = str(asset.get("error") or "nanoColab rejected the package.")
        _package_failed(env, "ERR_ENVIRONMENT_PACKAGE_FAILED", message)


def _upload_progress(env: Environment, size: int, challenge_id: Any) -> Any:
    def report(sent: int) -> None:
        percent = min(99, sent * 100 // max(size, 1))
        if percent >= env.package_progress + 10:
            env.package_progress = percent
            db.session.commit()
            publish_environment_update(challenge_id)

    return report


def ensure_package(env: Environment, owner: Owner, client: NanoColabClient) -> None:
    """Build and upload the package when the tasks' files changed since the last upload.

    The change check uses the task columns; only a changed package reads the HF ZIPs.
    """
    tasks = owner.tasks()
    try:
        plan = package_plan(tasks)
    except PackageError as exc:
        _package_failed(env, exc.code, exc.message, exc.fields)
        env.package_fingerprint = None
        return
    current = fingerprint(plan)
    if current == env.package_fingerprint and env.asset_version:
        if env.package_state in (READY, FAILED):
            return
        if env.package_state == VALIDATING:
            _apply_asset(env, client.get_asset(env.asset_version))
            return
    try:
        entries, duplicates = package_entries(tasks)
    except PackageError as exc:
        _package_failed(env, exc.code, exc.message, exc.fields)
        env.package_fingerprint = current
        return
    version = content_version(entries)
    env.package_fingerprint = current
    if version == env.asset_version and env.package_state == READY:
        return
    try:
        existing = client.get_asset(version)
    except NanoColabError as exc:
        if exc.status != 404:
            raise
    else:
        if existing.get("state") != "UPLOADING":
            env.asset_version = version
            _apply_asset(env, existing)
            return
    env.package_state, env.package_progress = UPLOADING, 0
    env.package_error_code = env.package_error = env.package_error_fields = None
    env.asset_version = version
    db.session.commit()
    publish_environment_update(owner.challenge.id)
    try:
        built = build(
            entries,
            version,
            os.path.join(Config.UPLOAD_FOLDER, "environment_packages"),
            duplicates,
        )
    except PackageError as exc:
        # The fingerprint stays, so the next sync does not rebuild the same failing package
        _package_failed(env, exc.code, exc.message, exc.fields)
        return
    try:
        asset = client.start_asset_upload(built.version, built.size, built.sha256)
        if asset.get("upload"):
            client.upload_asset(
                asset["upload"], built.path, _upload_progress(env, built.size, owner.challenge.id)
            )
        if asset.get("state") in ("UPLOADING", "QUEUED"):
            asset = client.complete_asset_upload(built.version)
    finally:
        os.unlink(built.path)
    _apply_asset(env, asset)


def _put_event(
    env: Environment,
    owner: Owner,
    client: NanoColabClient,
    actor: str,
    published: bool,
    extension_reason: str | None = None,
    actor_id: Any = None,
) -> None:
    payload = event_payload(env, owner, actor, published, extension_reason)
    _apply_event(env, payload, client.put_event(owner.external_id, payload), actor_id)


def _apply_event(
    env: Environment, payload: dict[str, Any], event: dict[str, Any], actor_id: Any = None
) -> None:
    env.event_id = str(event.get("event_id") or "")[:64] or None
    if payload["published"]:
        env.closes_at = parse_iso_utc(payload["ends_at"])
    if env.is_published:
        _audit_growth(env, payload, actor_id)
    env.max_attendance = payload["max_attendance"]
    env.retention_days = payload["retention_days"]
    env.synced_at = utcnow()
    env.sync_error = None
    env.event_digest = str(event.get("environment_digest") or "")[:500] or None
    if digest_mismatch(env) and not payload["published"]:
        # A draft runs nothing yet, so its image is asked for again to take nanoColab's digest
        builds.rebuild_lost_image(
            env, f"nanoColab runs {env.event_digest} for this event, not {env.image_digest}."
        )


def digest_mismatch(env: Environment) -> bool:
    """nanoColab's last event answer names another image digest than the runs use."""
    return env.event_digest is not None and env.event_digest != env.image_digest


def _audit_growth(env: Environment, payload: dict[str, Any], actor_id: Any) -> None:
    """A published event's attendance and retention only grow; each raise is audited."""
    for field, action in (
        ("max_attendance", "attendance_raised"),
        ("retention_days", "retention_extended"),
    ):
        old = getattr(env, field)
        if old is not None and payload[field] > old:
            log_action(
                admin_id=actor_id,
                action_type=action,
                target_type="environment",
                target_id=env.id,
                details={"old": old, "new": payload[field]},
            )


def _audit_publish(env: Environment, actor_id: Any) -> None:
    log_action(
        admin_id=actor_id,
        action_type="publish",
        target_type="environment",
        target_id=env.id,
        details={"asset_version": env.asset_version, "max_attendance": env.max_attendance},
    )


def roster_due(env: Environment, owner: Owner, now: datetime) -> bool:
    """A published contest stage within the roster lead time before its start."""
    lead = Config.NANOCOLAB_ROSTER_LEAD_HOURS
    if lead <= 0 or not env.is_published or (owner.stage is not None and owner.stage.is_test):
        return False
    return owner.start - timedelta(hours=lead) <= now < owner.start


def sync_roster(env: Environment, owner: Owner, client: NanoColabClient) -> None:
    """Create every registered student's workspace record; a repeat creates nothing."""
    users = sorted(
        str(user_id).lower()
        for (user_id,) in db.session.query(User.id).filter_by(
            role="competitor", challenge_id=owner.challenge.id
        )
    )
    if not users:
        return
    key = f"nanocolab:roster:{env.id}"
    fingerprint = hashlib.sha256("\n".join(users).encode()).hexdigest()
    cached = get_cached(key)
    last: dict[str, Any] = cached if isinstance(cached, dict) else {}
    changed = last.get("fingerprint") != fingerprint
    if not changed and 0 <= time.time() - float(last.get("sent_at") or 0) < ROSTER_SWEEP_SECONDS:
        return
    size = max(1, int(current_limits()["roster"]["users_per_request_max"]))
    disks: Counter[str] = Counter()
    attendance: dict[str, Any] = {}
    for first in range(0, len(users), size):
        answer = client.ensure_roster(owner.external_id, users[first : first + size], ROSTER_ACTOR)
        attendance = answer.get("attendance") or {}
        disks.update(
            str((row.get("disk") or {}).get("state"))
            for row in answer.get("workspaces") or []
            if isinstance(row, dict)
        )
    set_cached(
        key, {"fingerprint": fingerprint, "sent_at": time.time()}, timeout=ROSTER_KEEP_SECONDS
    )
    if changed:
        log_action(
            admin_id=None,
            action_type="roster_sync",
            target_type="environment",
            target_id=env.id,
            details={
                "users": len(users),
                "used": attendance.get("used"),
                "max": attendance.get("max"),
                "disks": dict(sorted(disks.items())),
            },
        )


def sync_environment(environment_id: Any) -> str:
    """One sync run: image build, package, event, auto-publish and readiness."""
    client = NanoColabClient.from_config()
    if client is None:
        return "disabled"
    with cache_lock(f"nanocolab_sync:{environment_id}", ttl=SYNC_LOCK_TTL) as got:
        if not got:
            return "busy"
        env = db.session.get(Environment, environment_id)
        if env is None or not needs_sync(env):
            return "skipped"
        owner = owner_of(env)
        now = utcnow()
        # An ended owner's workspaces are done, but its image still builds for staff runs
        ended = now >= closes_at(env, owner)
        if ended and env.build_state not in builds.ACTIVE_STATES:
            return "ended"
        # The package and the event are checked against the limits
        refresh_limits(client)
        before = _problem_signature(env)
        unreachable: NanoColabUnavailableError | None = None
        built = False
        try:
            # The error shown is this run's; a call that fails below sets it again
            env.sync_error = None
            if not env.is_published:
                built = builds.ensure_image(env, client, owner.name, SYNC_ACTOR)
                # Releases the row ensure_image locked before the package and event calls
                db.session.commit()
            if env.enabled and not ended:
                _sync_event(env, owner, client, now)
        except NanoColabError as exc:
            message = exc.message or f"nanoColab returned {exc.status}"
            if exc.code in builds.IMAGE_LOST and not env.is_published:
                builds.rebuild_lost_image(env, message)
            else:
                env.sync_error = message[:500]
            if isinstance(exc, NanoColabUnavailableError):
                unreachable = exc
        _note_contact(unreachable)
        after = _problem_signature(env)
        if after != before:
            log_action(
                admin_id=None,
                action_type="sync",
                target_type="environment",
                target_id=env.id,
                details={"code": after[0] or after[1], "message": after[2] or env.package_error},
            )
        db.session.commit()
        if built:
            rerun_baselines(owner, env.requested_by)
    publish_environment_update(owner.challenge.id)
    return "problem" if any(after) else "ok"


def _sync_event(env: Environment, owner: Owner, client: NanoColabClient, now: datetime) -> None:
    """Package, event, auto-publish and roster; the event waits for a READY image."""
    if not env.is_published:
        ensure_package(env, owner, client)
    if env.package_state == READY and image_ready(env):
        publish_now = env.is_published or auto_publish_due(env, owner, now)
        _put_event(env, owner, client, SYNC_ACTOR, publish_now)
        if publish_now and not env.is_published:
            env.published_at = now
            _audit_publish(env, None)
        if env.is_published:
            _store_readiness(env, client.get_readiness(owner.external_id))
        # After the PUT, so the attendance already covers every registered student
        if roster_due(env, owner, now):
            sync_roster(env, owner, client)
    elif auto_publish_due(env, owner, now) and env.package_state != UPLOADING:
        env.sync_error = "Automatic publish is due, but the package or environment is not ready."


def image_ready(env: Environment) -> bool:
    return env.build_state == builds.READY and bool(env.image_id and env.image_digest)


def draft_ready(env: Environment) -> bool:
    """The package, the image and the draft event are all in place, so it can be published."""
    return env.package_state == READY and bool(env.event_id) and image_ready(env)


def rerun_baselines(owner: Owner, user_id: Any) -> None:
    """A new environment image reruns the owner's notebook baselines, which settle readiness."""
    from services.baseline_service import schedule_baseline

    user_id = (
        user_id or db.session.query(User.id).filter_by(role="admin").order_by(User.id).scalar()
    )
    if user_id is None:
        return
    for task in owner.tasks():
        if not task.is_file_mode:
            schedule_baseline(task, user_id)


def _note_contact(unreachable: NanoColabUnavailableError | None) -> None:
    r = get_coordination_client()
    if not r:
        return
    now = _utc_iso(utcnow())
    fields: dict[str | bytes, str] = (
        {"ok_at": now}
        if unreachable is None
        else {"unavailable_at": now, "unavailable_error": (unreachable.message or "")[:300]}
    )
    try:
        pipe = r.pipeline(transaction=False)
        pipe.hset(NANOCOLAB_CONTACT_KEY, mapping=fields)
        pipe.expire(NANOCOLAB_CONTACT_KEY, NANOCOLAB_CONTACT_TTL)
        pipe.execute()
    except Exception as e:
        logger.warning("Failed to record the nanoColab contact: %s", e)


def _with_owner(*columns: Any) -> Any:
    """A query of environment columns joined to the stage or competition that owns them."""
    return (
        db.session.query(*columns)
        .outerjoin(Stage, Environment.stage_id == Stage.id)
        .outerjoin(Challenge, Environment.challenge_id == Challenge.id)
    )


def _owner_ended() -> Any:
    """The owner's end plus the grace has passed, as a condition on ``_with_owner``."""
    cutoff = utcnow() - timedelta(seconds=Config.DEADLINE_GRACE_PERIOD_SECONDS)
    return db.func.coalesce(Stage.end_time, Challenge.end_time) <= cutoff


def enabled_environment_ids() -> list[str]:
    """Environments with an image to build, or with workspaces whose owner has not yet ended."""
    query = _with_owner(Environment.id).filter(
        db.or_(
            Environment.build_state.in_(sorted(builds.ACTIVE_STATES)),
            db.and_(Environment.enabled.is_(True), db.not_(_owner_ended())),
        )
    )
    return [str(env_id) for (env_id,) in query.all()]


# ── Publish and extension ──


def package_error(exc: PackageError) -> ErrorResult:
    if exc.code == "ERR_ENVIRONMENT_PACKAGE_EMPTY":
        return err("ERR_ENVIRONMENT_PACKAGE_EMPTY", 422, message=exc.message)
    if exc.code == "ERR_ENVIRONMENT_PACKAGE_TOO_LARGE":
        return err("ERR_ENVIRONMENT_PACKAGE_TOO_LARGE", 413, message=exc.message, **exc.fields)
    if exc.code == "ERR_HF_FOLDER_CONFLICT":
        return err("ERR_HF_FOLDER_CONFLICT", 409, message=exc.message, **exc.fields)
    if exc.code == "ERR_ENVIRONMENT_TOO_MANY_TASKS":
        return err("ERR_ENVIRONMENT_TOO_MANY_TASKS", 409, message=exc.message, limit=exc.limit)
    return err("ERR_ENVIRONMENT_PACKAGE_FAILED", 422, message=exc.message)


def _preparing() -> ErrorResult:
    return with_retry_after(
        err("ERR_ENVIRONMENT_PREPARING", 503), Config.NANOCOLAB_SYNC_INTERVAL_SECONDS
    )


def publish_environment(env: Environment, actor_id: Any) -> ErrorResult | None:
    if not env.enabled:
        return err("ERR_ENVIRONMENT_NOT_ENABLED", 409)
    if env.is_published:
        return None
    owner = owner_of(env)
    if utcnow() >= closes_at(env, owner):
        return err("ERR_ENVIRONMENT_NOT_OPEN", 409)
    try:
        current = fingerprint(package_plan(owner.tasks()))
    except PackageError as exc:
        return package_error(exc)
    except LimitsUnavailableError as exc:
        return nanocolab_error(exc)
    if env.package_state == FAILED and current == env.package_fingerprint:
        return err("ERR_ENVIRONMENT_PACKAGE_FAILED", 422, message=env.package_error)
    if current != env.package_fingerprint:
        enqueue_sync(env.id)
        return _preparing()
    if env.build_state == builds.FAILED:
        return err("ERR_ENVIRONMENT_BUILD_FAILED", 409, detail=env.build_error)
    if not draft_ready(env):
        return _preparing()
    other = find_overlap(owner.challenge.id, owner.start, closes_at(env, owner), exclude_id=env.id)
    if other is not None:
        return _overlap_with(owner.title, other)
    client = NanoColabClient.from_config()
    if client is None:
        return err("ERR_NANOCOLAB_UNAVAILABLE", 503)
    with cache_lock(f"nanocolab_sync:{env.id}", ttl=SYNC_LOCK_TTL) as got:
        if not got:
            return _preparing()
        payload = event_payload(env, owner, user_actor(actor_id), published=True)
        external_id = owner.external_id
        end_db_transaction()
        try:
            event = client.put_event(external_id, payload)
        except NanoColabError as exc:
            if exc.code in builds.IMAGE_LOST:
                builds.rebuild_lost_image(env, exc.message or "nanoColab no longer has the image.")
                db.session.commit()
                enqueue_sync(env.id)
            return nanocolab_error(exc, fallback=sync_failed)
        _apply_event(env, payload, event)
        env.published_at = utcnow()
        db.session.commit()
        _audit_publish(env, actor_id)
        db.session.commit()
    enqueue_sync(env.id)
    publish_environment_update(owner.challenge.id)
    return None


def extend_end(owner: Owner, new_end: datetime, reason: str, actor_id: Any) -> ErrorResult | None:
    """Move the stage's or competition's end later, before it closes, with a reason."""
    env = owner.environment()
    old_close = closes_at(env, owner)
    if utcnow() >= old_close:
        return err("ERR_EXTENSION_TOO_LATE", 409)
    if new_end <= owner.end:
        return err("ERR_INVALID_DATE_RANGE", 400, field="end_time")
    if owner.stage is not None and new_end > owner.challenge.end_time:
        return err("ERR_STAGE_OUT_OF_COMPETITION_BOUNDS", 400, field="end_time")
    old_end = owner.end
    new_close = old_close + (new_end - old_end)
    if env is not None and env.enabled:
        other = find_overlap(owner.challenge.id, owner.start, new_close, exclude_id=env.id)
        if other is not None:
            return _overlap_with(owner.title, other)
    (owner.stage or owner.challenge).end_time = new_end
    if env is not None:
        if env.closes_at is not None:
            env.closes_at = new_close
        if env.archive_until is not None:
            env.archive_until += new_end - old_end
    if env is not None and env.is_published:
        error = _put_extension(env, owner, reason, actor_id)
        if error:
            return error
    log_action(
        admin_id=actor_id,
        action_type="extend",
        target_type="stage" if owner.stage else "challenge",
        target_id=(owner.stage or owner.challenge).id,
        details={"old_end": _utc_iso(old_end), "new_end": _utc_iso(new_end)},
        reason=reason,
    )
    db.session.commit()
    if env is not None and env.enabled and not env.is_published:
        enqueue_sync(env.id)
    publish_environment_update(owner.challenge.id)
    return None


def _put_extension(
    env: Environment, owner: Owner, reason: str, actor_id: Any
) -> ErrorResult | None:
    """Send the published event its later end; nothing is saved when nanoColab refuses."""
    client = NanoColabClient.from_config()
    if client is None:
        db.session.rollback()
        return err("ERR_NANOCOLAB_UNAVAILABLE", 503)
    with cache_lock(f"nanocolab_sync:{env.id}", ttl=SYNC_LOCK_TTL) as got:
        if not got:
            db.session.rollback()
            return _preparing()
        try:
            _put_event(env, owner, client, user_actor(actor_id), True, reason, actor_id)
        except NanoColabError as exc:
            db.session.rollback()
            return nanocolab_error(exc, fallback=sync_failed)
        db.session.commit()
    return None


def set_idle_shutdown(env: Environment, seconds: int | None, actor_id: Any) -> ErrorResult | None:
    """Store a test stage's idle shutdown; the next sync sends it, published or not."""
    owner = owner_of(env)
    if owner.stage is None or not owner.stage.is_test:
        return err("ERR_IDLE_SHUTDOWN_TEST_STAGE_ONLY", 409)
    if seconds is not None:
        end_db_transaction()
        refresh_limits()
        try:
            events = current_limits()["events"]
        except LimitsUnavailableError as exc:
            return nanocolab_error(exc)
        low, high = events["idle_shutdown_seconds_min"], events["idle_shutdown_seconds_max"]
        if not low <= seconds <= high:
            return err(
                "ERR_INVALID_IDLE_SHUTDOWN",
                422,
                message=(
                    f"Idle shutdown must be between {low // 60} and {high // 60} minutes, or off."
                ),
                field="idle_shutdown_seconds",
                min=low // 60,
                max=high // 60,
            )
    old = idle_shutdown_seconds(env, owner)
    env.idle_shutdown_seconds = seconds or 0
    log_action(
        admin_id=actor_id,
        action_type="update",
        target_type="environment",
        target_id=env.id,
        details={"idle_shutdown_seconds": {"old": old, "new": seconds}},
    )
    db.session.commit()
    if env.enabled:
        enqueue_sync(env.id)
    publish_environment_update(owner.challenge.id)
    return None


# ── Students ──


def _workspace_row(env_id: Any, user_id: Any, workspace_id: str) -> Workspace:
    row: Workspace | None = Workspace.query.filter_by(
        environment_id=env_id, user_id=user_id
    ).first()
    if row is not None:
        return row
    row = Workspace(environment_id=env_id, user_id=user_id, workspace_id=workspace_id)
    db.session.add(row)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        row = Workspace.query.filter_by(environment_id=env_id, user_id=user_id).one()
    return row


def launch_workspace(task: Task, user_id: Any) -> dict[str, Any] | ErrorResult:
    """Create the student's workspace on the first click, then mint a launch token.

    No transaction is open during the nanoColab calls; the row is written afterwards.
    """
    owner = owner_of_task(task)
    env = owner.environment()
    if env is None or not workspaces_on(env):
        return err("ERR_ENVIRONMENT_NOT_ENABLED", 409)
    now = utcnow()
    if student_window(env, owner) != "open":
        return err("ERR_ENVIRONMENT_NOT_OPEN", 409)
    readiness = cached_readiness(env)
    if readiness and readiness.get("status") == "PREPARING":
        return with_retry_after(
            err("ERR_ENVIRONMENT_PREPARING", 503), int(readiness.get("retry_after") or 10)
        )
    client = NanoColabClient.from_config()
    if client is None:
        return err("ERR_NANOCOLAB_UNAVAILABLE", 503)
    env_id, external_id, task_id = env.id, owner.external_id, str(task.id)
    open_path = solution_path(task)
    subject = str(user_id).lower()
    end_db_transaction()
    try:
        workspace_id = str(client.ensure_workspace(external_id, subject)["workspace_id"])
        launch = client.launch(workspace_id, subject)
    except NanoColabError as exc:
        return nanocolab_error(exc)
    except KeyError:
        return err("ERR_NANOCOLAB_UNAVAILABLE", 503)
    row = _workspace_row(env_id, user_id, workspace_id)
    row.workspace_id = workspace_id
    row.last_launched_at = now
    log_action(
        admin_id=None,
        action_type="launch",
        target_type="environment",
        target_id=env_id,
        details={"task_id": task_id},
        target_user_id=user_id,
    )
    db.session.commit()
    return {
        "launch_url": str(launch.get("launch_url") or ""),
        "launch_token": str(launch.get("launch_token") or ""),
        "expires_at": str(launch.get("expires_at") or ""),
        "open_path": open_path,
    }


# ── Workspace exports ──


@dataclass(frozen=True)
class ExportedFile:
    """A file read from the student's workspace into a local path."""

    path: str
    size: int
    sha256: str
    source: str | None
    modified_at: str | None


def _missing(filename: str, folder: str) -> ErrorResult:
    if filename == "solution.ipynb":
        return err(
            "ERR_WORKSPACE_NOTEBOOK_MISSING",
            404,
            message=f"No solution.ipynb in {folder}/ of your workspace.",
            folder=folder,
        )
    return err(
        "ERR_WORKSPACE_FILE_MISSING",
        404,
        message=(
            f"No {filename} in {folder}/ of your workspace. "
            "Save it from solution.ipynb, then Submit again."
        ),
        file=filename,
        folder=folder,
    )


def published_environment(task: Task) -> Environment | ErrorResult:
    """The task's environment when students can read files from it."""
    if not nanocolab_enabled():
        return err("ERR_NANOCOLAB_DISABLED", 404)
    env = environment_for_task(task)
    if env is None or not workspaces_on(env) or not env.is_published:
        return err("ERR_TASK_NOT_WORKSPACE_BACKED", 409)
    return env


@dataclass(frozen=True)
class WorkspaceSource:
    """The student's own workspace for a task, resolved from LavBench's records only."""

    env_id: Any
    workspace_id: str
    subject: str
    folder: str
    task_id: str
    user_id: Any


@dataclass(frozen=True)
class ExportMeta:
    """Size and sha256 nanoColab reports for one declared file, before any content moves."""

    filename: str
    remote: str
    size: int
    sha256: str
    source: str | None
    modified_at: str | None


def workspace_source(task: Task, user_id: Any) -> WorkspaceSource | ErrorResult:
    """Database lookups only; the caller ends the transaction before any nanoColab call."""
    env = published_environment(task)
    if not isinstance(env, Environment):
        return env
    row: Workspace | None = Workspace.query.filter_by(
        environment_id=env.id, user_id=user_id
    ).first()
    if row is None:
        return with_retry_after(
            err("ERR_WORKSPACE_EXPORT_UNAVAILABLE", 409),
            EXPORT_RETRY_SECONDS,
        )
    return WorkspaceSource(
        env_id=env.id,
        workspace_id=row.workspace_id,
        subject=str(user_id).lower(),
        folder=task.folder_name,
        task_id=str(task.id),
        user_id=user_id,
    )


def _client() -> NanoColabClient | ErrorResult:
    client = NanoColabClient.from_config()
    if client is None:
        return with_retry_after(err("ERR_NANOCOLAB_UNAVAILABLE", 503), EXPORT_RETRY_SECONDS)
    return client


def export_describe(
    source: WorkspaceSource, filenames: list[str]
) -> list[ExportMeta] | ErrorResult:
    """Size and sha256 of the task folder's files in one call, without moving their content."""
    client = _client()
    if not isinstance(client, NanoColabClient):
        return client
    remotes = [f"{source.folder}/{filename}" for filename in filenames]
    try:
        described = client.export_describe(source.workspace_id, source.subject, remotes)
    except NanoColabError as exc:
        return nanocolab_error(exc, missing=_missing(filenames[0], source.folder))
    files = {str(item.get("path")): item for item in described.get("files") or []}
    metas = []
    for filename, remote in zip(filenames, remotes, strict=True):
        meta = files.get(remote) or {"status": "MISSING"}
        size = meta.get("size")
        if meta.get("status") == "MISSING":
            return _missing(filename, source.folder)
        if (
            meta.get("status") == "TOO_LARGE"
            or not isinstance(size, int)
            or size > Config.NANOCOLAB_EXPORT_MAX_BYTES
        ):
            return file_too_large()
        metas.append(
            ExportMeta(
                filename=filename,
                remote=remote,
                size=size,
                sha256=str(meta.get("sha256") or ""),
                source=str(described.get("source") or "") or None,
                modified_at=str(meta.get("modified_at") or "") or None,
            )
        )
    return metas


def fetch_export(
    source: WorkspaceSource, meta: ExportMeta, directory: str
) -> ExportedFile | ErrorResult:
    """Stream one file and require exactly the size and sha256 its metadata announced.

    Touches no database, so several files can be fetched at once.
    """
    client = _client()
    if not isinstance(client, NanoColabClient):
        return client
    local = os.path.join(directory, meta.filename)
    limit = Config.NANOCOLAB_EXPORT_MAX_BYTES
    try:
        with open(local, "wb") as target:
            got = client.export_raw(source.workspace_id, source.subject, meta.remote, target, limit)
    except NanoColabError as exc:
        return nanocolab_error(exc, missing=_missing(meta.filename, source.folder))
    if got["sha256"] != meta.sha256 or got["size"] != meta.size:
        return err("ERR_WORKSPACE_EXPORT_INTEGRITY", 502)
    return ExportedFile(
        path=local,
        size=int(got["size"]),
        sha256=str(got["sha256"]),
        source=str(got.get("source") or meta.source or "") or None,
        modified_at=meta.modified_at,
    )


def fetch_exports(
    source: WorkspaceSource, metas: list[ExportMeta], directory: str
) -> list[ExportedFile] | ErrorResult:
    """Fetch the files concurrently; the first error wins."""
    app = current_app._get_current_object()  # type: ignore[attr-defined]

    def fetch(meta: ExportMeta) -> ExportedFile | ErrorResult:
        # The thread needs the app only to build error responses; it never uses the database
        with app.app_context():
            return fetch_export(source, meta, directory)

    with ThreadPoolExecutor(max_workers=len(metas)) as pool:
        results = list(pool.map(fetch, metas))
    for result in results:
        if not isinstance(result, ExportedFile):
            return result
    return [result for result in results if isinstance(result, ExportedFile)]


def audit_exports(source: WorkspaceSource, files: list[ExportedFile]) -> None:
    for exported in files:
        log_action(
            admin_id=None,
            action_type="export",
            target_type="environment",
            target_id=source.env_id,
            details={
                "task_id": source.task_id,
                "path": f"{source.folder}/{os.path.basename(exported.path)}",
                "size": exported.size,
                "sha256": exported.sha256,
                "source": exported.source,
            },
            target_user_id=source.user_id,
        )
    db.session.commit()


# ── Event cancel and orphan reconciliation ──


def _cancel(client: NanoColabClient, external_id: str, reason: str) -> bool:
    try:
        client.cancel_event(external_id, SYNC_ACTOR, reason)
    except NanoColabError as exc:
        if exc.status == 404:
            return True
        logger.warning("Could not cancel nanoColab event %s: %s", external_id, exc.message)
        return False
    return True


def cancel_events(external_ids: list[str], reason: str) -> None:
    """Cancel the nanoColab events of owners being deleted; the reconciliation retries failures."""
    if not external_ids or not nanocolab_enabled():
        return
    client = NanoColabClient.from_config()
    if client is None:
        return
    # The owners are already deleted and committed; no connection waits on nanoColab
    end_db_transaction()
    for external_id in external_ids:
        _cancel(client, external_id, reason)


def synced_external_ids(envs: list[Environment | None]) -> list[str]:
    """The event ids of the environments that reached nanoColab."""
    return [
        event_external_id(env.stage_id, env.challenge_id)
        for env in envs
        if env is not None and env.event_id
    ]


def _audit_cancel(external_id: str, env_id: Any = None) -> None:
    log_action(
        admin_id=None,
        action_type="cancel",
        target_type="environment",
        target_id=env_id,
        details={"external_id": external_id},
    )


def _cancel_ended_drafts(client: NanoColabClient) -> tuple[int, int]:
    """Cancel the draft events of owners that ended unpublished; returns (cancelled, failed).

    A cancel cannot be undone and nanoColab refuses later writes to the event, so a draft is
    kept while its workspaces could still be turned on and published.
    """
    rows = (
        _with_owner(Environment.id, Environment.stage_id, Environment.challenge_id)
        .filter(
            Environment.event_id.isnot(None),
            Environment.published_at.is_(None),
            _owner_ended(),
        )
        .limit(MAX_CANCELS_PER_RUN)
        .all()
    )
    # No connection waits on nanoColab
    db.session.commit()
    cancelled = failed = 0
    for env_id, stage_id, challenge_id in rows:
        external_id = event_external_id(stage_id, challenge_id)
        if not _cancel(client, external_id, "It ended without being published"):
            failed += 1
            continue
        cancelled += 1
        Environment.query.filter_by(id=env_id, published_at=None).update(
            {"event_id": None, "event_digest": None}
        )
        _audit_cancel(external_id, env_id)
        db.session.commit()
    return cancelled, failed


def known_external_ids() -> set[str]:
    rows = db.session.query(Environment.stage_id, Environment.challenge_id).all()
    return {event_external_id(stage_id, challenge_id) for stage_id, challenge_id in rows}


def _never_published(event: dict[str, Any]) -> bool:
    # A missing field is not proof, so only an explicit null counts
    return "published_at" in event and event["published_at"] is None


def reconcile_events() -> dict[str, int]:
    """Cancel never-published events of this client whose owner LavBench deleted or that
    ended unpublished.

    A cancel cannot be undone and LavBench deletes only unpublished owners, so an unknown
    published event is only logged, and nothing is cancelled while LavBench knows no event.
    """
    client = NanoColabClient.from_config()
    if client is None:
        return {"cancelled": 0, "failed": 0}
    with cache_lock(RECONCILE_LOCK, ttl=SYNC_LOCK_TTL) as got:
        if not got:
            return {"cancelled": 0, "failed": 0}
        if Environment.query.filter(Environment.event_id.isnot(None)).first() is None:
            logger.warning("LavBench knows no nanoColab event, so the reconciliation cancels none")
            return {"cancelled": 0, "failed": 0}
        cancelled, failed = _cancel_ended_drafts(client)
        try:
            events = client.list_events()
        except NanoColabError as exc:
            logger.warning("Could not list nanoColab events: %s", exc.message)
            return {"cancelled": cancelled, "failed": failed}
        # Read after the list, so an event created meanwhile is never taken for an orphan
        known = known_external_ids()
        orphans = []
        for event in events:
            external_id = str(event.get("external_id") or "")
            if event.get("cancelled_at") or external_id in known:
                continue
            # Only ids LavBench itself builds are ever put into the cancel path
            if not EXTERNAL_ID_RE.fullmatch(external_id):
                logger.warning("Skipping a nanoColab event with a foreign id")
                continue
            if not _never_published(event):
                logger.warning(
                    "nanoColab event %s is published but unknown to LavBench; left alone",
                    external_id,
                )
                continue
            orphans.append(external_id)
        for external_id in orphans[:MAX_CANCELS_PER_RUN]:
            if _cancel(client, external_id, "LavBench no longer has this environment"):
                cancelled += 1
                _audit_cancel(external_id)
            else:
                failed += 1
        db.session.commit()
    return {"cancelled": cancelled, "failed": failed}
