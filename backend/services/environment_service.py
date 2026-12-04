"""nanoColab environments: derived from the competition setting, synced, published and launched."""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from flask import Response, current_app
from sqlalchemy.exc import IntegrityError

from config import Config
from models import (
    Challenge,
    Environment,
    Stage,
    Submission,
    Task,
    User,
    Workspace,
    WorkspaceSetting,
    db,
)
from schemas.environment import WORKSPACE_DEFAULT_GIB
from services.audit_service import log_action
from services.environment_package import (
    PackageError,
    build,
    content_version,
    data_gib,
    export_paths,
    fingerprint,
    package_entries,
    package_plan,
    solution_path,
)
from services.nanocolab_client import (
    STAFF,
    SYSTEM,
    NanoColabClient,
    NanoColabError,
    NanoColabUnavailableError,
)
from services.nanocolab_limits import cpu_profiles, current_limits, refresh_limits
from services.nanocolab_problems import (
    EXPORT_RETRY_SECONDS,
    file_too_large,
    nanocolab_error,
    sync_failed,
)
from utils.cache_utils import cache_lock, get_cached, get_coordination_client, set_cached
from utils.dates import to_tz_iso, utcnow
from utils.error_utils import err, with_retry_after
from utils.identity import jury_sees_alias, shows_alias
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
MIN_ATTENDANCE_HEADROOM = 2
# Owner decision: test stages stop servers idle for an hour unless the admin changes it
TEST_STAGE_IDLE_SHUTDOWN_SECONDS = 3600
SYNC_LOCK_TTL = 3600
READINESS_TTL = 86400
RECONCILE_LOCK = "nanocolab_reconcile"
IMAGE_NAMES_KEY = "nanocolab:image_names"
# Kept a day so an outage does not blank the names; the sync beat refreshes them hourly
IMAGE_NAMES_TTL = 86400
IMAGE_NAMES_REFRESH_SECONDS = 3600
# Last answer from nanoColab and last time it could not be reached, for the status page
NANOCOLAB_CONTACT_KEY = "nanocolab:contact"
NANOCOLAB_CONTACT_TTL = 86400
MAX_CANCELS_PER_RUN = 20
EXTERNAL_ID_RE = re.compile(
    r"(stage|challenge)-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)
SETTING_FIELDS = (
    "enabled",
    "auto_publish",
    "image_id",
    "profile_id",
    "cpu_cores",
    "memory_gib",
    "workspace_gib",
    "archive_until",
)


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
    def ends_at(self) -> datetime:
        """Workspaces stay open through the submission grace period."""
        return self.end + timedelta(seconds=Config.DEADLINE_GRACE_PERIOD_SECONDS)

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

    def environment(self) -> Environment | None:
        if self.stage is not None:
            env: Environment | None = Environment.query.filter_by(stage_id=self.stage.id).first()
        else:
            env = Environment.query.filter_by(challenge_id=self.challenge.id).first()
        return env


def nanocolab_enabled() -> bool:
    return bool(Config.NANOCOLAB_API_URL)


def environments_on(challenge: Challenge) -> bool:
    """The competition's workspace setting is on, so task data ships in a package."""
    setting = challenge.workspace_setting
    return bool(setting is not None and setting.enabled)


def workspaces_on(challenge: Challenge) -> bool:
    """Students of this competition work in nanoColab workspaces."""
    return nanocolab_enabled() and environments_on(challenge)


def owner_of(env: Environment) -> Owner:
    stage = db.session.get(Stage, env.stage_id) if env.stage_id else None
    if stage is not None:
        return Owner(challenge=stage.challenge, stage=stage)
    return Owner(challenge=db.get_or_404(Challenge, env.challenge_id), stage=None)


def workspace_owners(challenge: Challenge) -> list[Owner]:
    """Every stage of the competition, or the competition itself when it has none."""
    stages = (
        Stage.query.filter_by(challenge_id=challenge.id)
        .order_by(Stage.start_time, Stage.stage_number)
        .all()
    )
    if not stages:
        return [Owner(challenge=challenge, stage=None)]
    return [Owner(challenge=challenge, stage=stage) for stage in stages]


def owner_of_task(task: Task) -> Owner:
    stage = db.session.get(Stage, task.stage_id) if task.stage_id else None
    return Owner(challenge=task.challenge, stage=stage)


def environment_for_task(task: Task) -> Environment | None:
    return owner_of_task(task).environment()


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


def default_archive_until(owner: Owner) -> datetime:
    return owner.ends_at + timedelta(days=DEFAULT_RETENTION_DAYS)


def retention_days(env: Environment, owner: Owner) -> int:
    archive_until = env.archive_until or default_archive_until(owner)
    days = math.ceil((archive_until - owner.ends_at).total_seconds() / 86400)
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
        "ends_at": _utc_iso(owner.ends_at),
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
    return owner.start, owner.ends_at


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
    if env is None or not env.enabled:
        return None
    if env.is_published and (new_start != owner.start or new_end != owner.end):
        return err("ERR_ENVIRONMENT_LOCKED", 409)
    grace = timedelta(seconds=Config.DEADLINE_GRACE_PERIOD_SECONDS)
    other = find_overlap(owner.challenge.id, new_start, new_end + grace, exclude_id=env.id)
    if other is not None:
        return _overlap_with(owner.title, other)
    return None


def delete_blocked(envs: list[Environment | None]) -> ErrorResult | None:
    if any(env is not None and env.is_published for env in envs):
        return err("ERR_ENVIRONMENT_LOCKED", 409)
    return None


def stage_create_blocked(
    challenge: Challenge, title: str, start: datetime, end: datetime
) -> ErrorResult | None:
    """A published competition environment keeps its tasks; a new stage must not overlap."""
    env = Owner(challenge=challenge, stage=None).environment()
    if env is not None and env.is_published:
        return err("ERR_ENVIRONMENT_LOCKED", 409)
    setting = challenge.workspace_setting
    if setting is None or not setting.enabled:
        return None
    ends_at = end + timedelta(seconds=Config.DEADLINE_GRACE_PERIOD_SECONDS)
    for owner in workspace_owners(challenge):
        if owner.stage is not None and start < owner.ends_at and owner.start < ends_at:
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
    challenge_id: Any, stage_id: Any, folder_name: str, exclude_task_id: Any = None
) -> str:
    """The name, or the first free ``name-2``, ``name-3``... in the stage."""
    taken = _stage_folders(challenge_id, stage_id, exclude_task_id)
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


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).astimezone(UTC).replace(tzinfo=None)
    except ValueError:
        return None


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
    if env.sync_error:
        return {
            **status,
            "state": "problem",
            "code": "ERR_ENVIRONMENT_SYNC_FAILED",
            "message": env.sync_error,
        }
    if env.package_state == UPLOADING:
        return {**status, "state": "uploading", "progress": env.package_progress}
    if env.package_state != READY or not env.event_id:
        return {**status, "state": "preparing"}
    if not env.is_published:
        return {**status, "state": "ready"}
    readiness = cached_readiness(env)
    fetched_at = _parse_iso(readiness.get("fetched_at")) if readiness else None
    if readiness is None or fetched_at is None:
        return {**status, "state": "unknown"}
    status["fetched_at"] = to_tz_iso(fetched_at, timezone)
    if (utcnow() - fetched_at).total_seconds() > Config.NANOCOLAB_STATUS_STALE_SECONDS:
        return {**status, "state": "unknown"}
    if readiness["status"] == "READY":
        return {**status, "state": "ready"}
    if readiness["status"] == "BLOCKED":
        return {**status, "state": "problem", "message": readiness.get("message")}
    since = _parse_iso(readiness.get("preparing_since")) or fetched_at
    alert_after = timedelta(minutes=Config.NANOCOLAB_PREPARING_ALERT_MINUTES)
    return {
        **status,
        "state": "preparing",
        "since": to_tz_iso(since, timezone),
        "alert": utcnow() - since > alert_after,
        "message": readiness.get("message"),
    }


def student_status(env: Environment, owner: Owner) -> str:
    """One word for the task card: not_open, preparing, ready, unknown or closed."""
    now = utcnow()
    if now >= owner.ends_at:
        return "closed"
    if not env.is_published or now < owner.start:
        return "not_open"
    state = environment_status(env)["state"]
    return state if state in ("ready", "unknown") else "preparing"


def environment_phase(env: Environment | None, owner: Owner) -> str:
    """Admin and jury phase line: off, unpublished, overdue, published, open or ended."""
    if env is None or not env.enabled:
        return "off"
    now = utcnow()
    if now >= owner.ends_at:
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


def environment_data_gib(owner: Owner) -> int:
    """The task data's size in GiB, measured from the files, which publishing freezes."""
    try:
        return data_gib(package_plan(owner.tasks()))
    except PackageError:
        return 0


def environment_dict(
    env: Environment | None,
    owner: Owner,
    show_message: bool = True,
    names: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Settings and status; the status message, nanoColab's raw text, is for admins only."""
    timezone = owner.challenge.timezone or "UTC"
    names = image_names() if names is None else names
    setting = owner.challenge.workspace_setting
    source: Environment | WorkspaceSetting | None = env or setting
    archive_until = env.archive_until if env else None
    status = environment_status(env, timezone)
    if not show_message:
        status["message"] = None
    workspace_gib = int(source.workspace_gib) if source else WORKSPACE_DEFAULT_GIB
    data = environment_data_gib(owner)
    image_id = source.image_id if source else ""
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
        "compute_kind": env.compute_kind if env else "CPU",
        "cpu_cores": source.cpu_cores if source else 2,
        "memory_gib": source.memory_gib if source else 8,
        "workspace_gib": workspace_gib,
        "data_gib": data,
        "disk_gib": workspace_gib + data,
        "idle_shutdown_seconds": idle_shutdown_seconds(env, owner) if env else None,
        "gpu_type": env.gpu_type if env else None,
        "image_id": image_id,
        "image_name": names.get(image_id),
        "image_digest": env.image_digest if env else None,
        "archive_until": to_tz_iso(archive_until or default_archive_until(owner), timezone),
        "max_attendance": env.max_attendance if env and env.is_published else attendance(owner),
        "starts_at": to_tz_iso(owner.start, timezone),
        "ends_at": to_tz_iso(owner.ends_at, timezone),
        "asset_version": env.asset_version if env else None,
        "folders": [task.folder_name for task in owner.tasks()],
        "status": status,
        "phase": environment_phase(env, owner),
        "auto_publish_at": to_tz_iso(publish_at, timezone) if publish_at else None,
    }


# ── Competition setting ──


def usable_image(image: dict[str, Any]) -> bool:
    """A base image, or a custom one whose build is READY; events cannot use a Python base."""
    # An older nanoColab lists only bases, without kind or build_state
    kind = image.get("kind", "base")
    state = image.get("build_state", READY if kind == "base" else None)
    return kind in ("base", "custom") and state == READY


def _image_names(images: list[dict[str, Any]]) -> dict[str, str]:
    return {
        str(image["image_id"]): str(image["name"])
        for image in images
        if image.get("image_id") and image.get("name")
    }


def workspace_catalog() -> dict[str, Any] | ErrorResult:
    """The images an event can use and the profiles, for the setting form and its checks."""
    client = NanoColabClient.from_config()
    if client is None:
        return err("ERR_NANOCOLAB_UNAVAILABLE", 503)
    try:
        catalog = client.catalog()
    except NanoColabError as exc:
        # The cached names stay as they are, so an outage does not blank them
        logger.warning("nanoColab image catalog failed: %s", exc.message)
        return nanocolab_error(exc)
    images = [image for image in catalog["images"] if usable_image(image)]
    names = {"names": _image_names(images), "fetched_at": _utc_iso(utcnow())}
    set_cached(IMAGE_NAMES_KEY, names, timeout=IMAGE_NAMES_TTL)
    refresh_limits(client)
    return {"images": images, "profiles": cpu_profiles()}


def _cached_image_names() -> dict[str, Any] | None:
    cached = get_cached(IMAGE_NAMES_KEY)
    if isinstance(cached, dict) and isinstance(cached.get("names"), dict):
        return cached
    return None


def image_names() -> dict[str, str]:
    """Image names by id from the cached catalog only; never asks nanoColab."""
    cached = _cached_image_names()
    return dict(cached["names"]) if cached else {}


def refresh_image_names() -> bool:
    """Ask nanoColab for the catalog when the cached names are missing or old; True if asked."""
    cached = _cached_image_names()
    fetched_at = _parse_iso(cached.get("fetched_at")) if cached else None
    if fetched_at is not None:
        age = (utcnow() - fetched_at).total_seconds()
        if 0 <= age < IMAGE_NAMES_REFRESH_SECONDS:
            return False
    workspace_catalog()
    return True


def _setting_values(setting: WorkspaceSetting | None) -> dict[str, Any] | None:
    return {key: getattr(setting, key) for key in SETTING_FIELDS} if setting else None


def check_workspace_setting(
    challenge: Challenge, values: dict[str, Any], ends_at: datetime
) -> dict[str, Any] | ErrorResult:
    """Check a setting against the competition's end plus grace; adds the profile's resources."""
    setting = challenge.workspace_setting
    stored = _setting_values(setting)
    resolved = {
        **values,
        "cpu_cores": setting.cpu_cores if setting else cpu_profiles()[0]["cpu_cores"],
        "memory_gib": setting.memory_gib if setting else cpu_profiles()[0]["memory_gib"],
    }
    if values["enabled"]:
        archive_until = values["archive_until"]
        latest = ends_at + timedelta(days=int(current_limits()["events"]["retention_days_max"]))
        if archive_until is not None and not ends_at < archive_until <= latest:
            return err(
                "ERR_INVALID_ARCHIVE_DATE",
                422,
                field="workspace.archive_until",
            )
        choice_changed = (
            stored is None
            or not stored["enabled"]
            or values["image_id"] != stored["image_id"]
            or values["profile_id"] != stored["profile_id"]
        )
        # Only a new image or profile asks nanoColab, so other edits work while it is down
        if choice_changed:
            # Nothing is written yet, so no connection waits on nanoColab
            end_db_transaction()
            catalog = workspace_catalog()
            if isinstance(catalog, tuple):
                return catalog
            if not any(i.get("image_id") == values["image_id"] for i in catalog["images"]):
                return err("ERR_INVALID_WORKSPACE_IMAGE", 422, field="workspace.image_id")
            profiles = catalog["profiles"]
            profile = next((p for p in profiles if p["id"] == values["profile_id"]), None)
            if profile is None:
                names = ", ".join(p["name"] for p in profiles)
                return err(
                    "ERR_INVALID_WORKSPACE_PROFILE",
                    422,
                    message=f"Machine must be one of: {names}.",
                    field="workspace.profile_id",
                    allowed=names,
                )
            resolved["cpu_cores"] = profile["cpu_cores"]
            resolved["memory_gib"] = profile["memory_gib"]
    if (
        stored is not None
        and resolved != stored
        and setting_locked([owner.environment() for owner in workspace_owners(challenge)])
    ):
        return err("ERR_ENVIRONMENT_LOCKED", 409)
    return resolved


def save_workspace_setting(challenge: Challenge, values: dict[str, Any]) -> bool:
    """Store a checked setting; True when it changed."""
    setting = challenge.workspace_setting
    if setting is None:
        setting = WorkspaceSetting(challenge_id=challenge.id)
        db.session.add(setting)
        challenge.workspace_setting = setting
    changed = _setting_values(setting) != values
    for key in SETTING_FIELDS:
        setattr(setting, key, values[key])
    return changed


def _derive(env: Environment, setting: WorkspaceSetting | None, owner: Owner) -> None:
    if setting is None:
        env.enabled = False
        return
    for key in ("enabled", "auto_publish", "image_id", "cpu_cores", "memory_gib"):
        setattr(env, key, getattr(setting, key))
    env.compute_kind, env.gpu_type = "CPU", None
    env.workspace_gib = setting.workspace_gib
    env.archive_until = setting.archive_until
    env.sync_error = None


def apply_workspace_setting(challenge: Challenge) -> None:
    """Derive every unpublished environment of the competition from its setting, then sync."""
    setting = challenge.workspace_setting
    owners = workspace_owners(challenge)
    to_sync = []
    for owner in owners:
        env = owner.environment()
        if env is None:
            if setting is None or not setting.enabled:
                continue
            env = Environment(
                stage_id=owner.stage.id if owner.stage else None,
                challenge_id=None if owner.stage else challenge.id,
            )
            db.session.add(env)
        if not env.is_published:
            _derive(env, setting, owner)
        if env.enabled:
            to_sync.append(env)
    if owners[0].stage is not None:
        # Once the competition has stages, its own environment no longer serves anyone
        own = Owner(challenge=challenge, stage=None).environment()
        if own is not None and not own.is_published:
            own.enabled = False
    db.session.commit()
    for env in to_sync:
        enqueue_sync(env.id)
    publish_environment_update(challenge.id)


def enqueue_sync(environment_id: Any) -> None:
    from tasks import sync_environment as sync_task

    try:
        sync_task.apply_async(
            args=[str(environment_id)], expires=Config.NANOCOLAB_SYNC_INTERVAL_SECONDS
        )
    except Exception:
        logger.exception("Could not queue the environment sync for %s", environment_id)


# ── Sync loop ──


def _problem_signature(env: Environment) -> tuple[str | None, str | None]:
    return env.package_error_code, env.sync_error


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
    env.image_digest = str(event.get("environment_digest") or "")[:500] or None
    if env.is_published:
        _audit_growth(env, payload, actor_id)
    env.max_attendance = payload["max_attendance"]
    env.retention_days = payload["retention_days"]
    env.synced_at = utcnow()
    env.sync_error = None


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
    """One sync run: package, event, auto-publish and readiness. Returns a short result."""
    client = NanoColabClient.from_config()
    if client is None:
        return "disabled"
    with cache_lock(f"nanocolab_sync:{environment_id}", ttl=SYNC_LOCK_TTL) as got:
        if not got:
            return "busy"
        env = db.session.get(Environment, environment_id)
        if env is None or not env.enabled:
            return "skipped"
        owner = owner_of(env)
        now = utcnow()
        if now >= owner.ends_at:
            return "ended"
        before = _problem_signature(env)
        unreachable: NanoColabUnavailableError | None = None
        try:
            if not env.is_published:
                ensure_package(env, owner, client)
            if env.package_state == READY:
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
                env.sync_error = "Automatic publish is due, but the package is not ready."
        except NanoColabError as exc:
            env.sync_error = (exc.message or f"nanoColab returned {exc.status}")[:500]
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
                details={"code": after[0], "message": after[1] or env.package_error},
            )
        db.session.commit()
    publish_environment_update(owner.challenge.id)
    return "problem" if any(after) else "ok"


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


def enabled_environment_ids() -> list[str]:
    """Enabled environments whose owner has not yet passed its end plus the grace period."""
    cutoff = utcnow() - timedelta(seconds=Config.DEADLINE_GRACE_PERIOD_SECONDS)
    query = (
        db.session.query(Environment.id)
        .outerjoin(Stage, Environment.stage_id == Stage.id)
        .outerjoin(Challenge, Environment.challenge_id == Challenge.id)
        .filter(
            Environment.enabled.is_(True),
            db.func.coalesce(Stage.end_time, Challenge.end_time) > cutoff,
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
    if utcnow() >= owner.ends_at:
        return err("ERR_ENVIRONMENT_NOT_OPEN", 409)
    try:
        current = fingerprint(package_plan(owner.tasks()))
    except PackageError as exc:
        return package_error(exc)
    if env.package_state == FAILED and current == env.package_fingerprint:
        return err("ERR_ENVIRONMENT_PACKAGE_FAILED", 422, message=env.package_error)
    if current != env.package_fingerprint:
        enqueue_sync(env.id)
        return _preparing()
    if env.package_state != READY or not env.event_id:
        return _preparing()
    other = find_overlap(owner.challenge.id, owner.start, owner.ends_at, exclude_id=env.id)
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
            return nanocolab_error(exc, fallback=sync_failed)
        _apply_event(env, payload, event)
        env.published_at = utcnow()
        db.session.commit()
        _audit_publish(env, actor_id)
        db.session.commit()
    enqueue_sync(env.id)
    publish_environment_update(owner.challenge.id)
    return None


def extend_environment(
    env: Environment, new_end: datetime, reason: str, actor_id: Any
) -> ErrorResult | None:
    """Move the owner's end later, before the current end plus grace has passed."""
    owner = owner_of(env)
    if utcnow() >= owner.ends_at:
        return err("ERR_EXTENSION_TOO_LATE", 409)
    if new_end <= owner.end:
        return err("ERR_INVALID_DATE_RANGE", 400)
    if owner.stage is not None and new_end > owner.challenge.end_time:
        return err("ERR_STAGE_OUT_OF_COMPETITION_BOUNDS", 400)
    grace = timedelta(seconds=Config.DEADLINE_GRACE_PERIOD_SECONDS)
    other = (
        find_overlap(owner.challenge.id, owner.start, new_end + grace, exclude_id=env.id)
        if env.enabled
        else None
    )
    if other is not None:
        return _overlap_with(owner.title, other)
    old_end = owner.end
    target = owner.stage or owner.challenge
    target.end_time = new_end
    if env.archive_until is not None:
        env.archive_until += new_end - old_end
    if env.is_published:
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
    db.session.commit()
    log_action(
        admin_id=actor_id,
        action_type="extend",
        target_type="environment",
        target_id=env.id,
        details={"old_end": _utc_iso(old_end), "new_end": _utc_iso(new_end)},
        reason=reason,
    )
    db.session.commit()
    if env.enabled and not env.is_published:
        enqueue_sync(env.id)
    publish_environment_update(owner.challenge.id)
    return None


def set_idle_shutdown(env: Environment, seconds: int | None, actor_id: Any) -> ErrorResult | None:
    """Store a test stage's idle shutdown; the next sync sends it, published or not."""
    owner = owner_of(env)
    if owner.stage is None or not owner.stage.is_test:
        return err("ERR_IDLE_SHUTDOWN_TEST_STAGE_ONLY", 409)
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
    if env is None or not env.enabled:
        return err("ERR_ENVIRONMENT_NOT_ENABLED", 409)
    now = utcnow()
    if not env.is_published or not owner.start <= now < owner.ends_at:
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


def _latest_submissions(task_ids: list[Any]) -> dict[str, Any]:
    """Each user's latest submission to these tasks, as ``created_at`` and ``status``."""
    if not task_ids:
        return {}
    newest = (
        db.session.query(Submission.user_id, db.func.max(Submission.created_at).label("latest"))
        .filter(Submission.task_id.in_(task_ids))
        .group_by(Submission.user_id)
        .subquery()
    )
    rows = (
        db.session.query(Submission.user_id, Submission.created_at, Submission.status)
        .join(
            newest,
            (Submission.user_id == newest.c.user_id) & (Submission.created_at == newest.c.latest),
        )
        .filter(Submission.task_id.in_(task_ids))
        .order_by(Submission.id)
        .all()
    )
    return {str(row.user_id): row for row in rows}


def workspace_rows(env: Environment, owner: Owner, viewer_role: str) -> list[dict[str, Any]]:
    """Every registered student with their workspace and latest submission in this owner."""
    timezone = owner.challenge.timezone or "UTC"
    by_alias = viewer_role == "jury" and jury_sees_alias(owner.challenge)
    show_alias = shows_alias(viewer_role, owner.challenge)
    students = (
        User.query.filter_by(role="competitor", challenge_id=owner.challenge.id)
        .order_by(User.alias_id)
        .all()
    )
    workspaces = {str(w.user_id): w for w in Workspace.query.filter_by(environment_id=env.id)}
    latest = _latest_submissions([task.id for task in owner.tasks()])
    rows = []
    for user in students:
        workspace = workspaces.get(str(user.id))
        sub = latest.get(str(user.id))
        rows.append(
            {
                "user_id": None if by_alias else user.id,
                "alias": user.alias_id if show_alias else None,
                "username": None if by_alias else user.username,
                "opened": workspace is not None,
                "created_at": to_tz_iso(workspace.created_at, timezone) if workspace else None,
                "last_launched_at": to_tz_iso(workspace.last_launched_at, timezone)
                if workspace and workspace.last_launched_at
                else None,
                "last_submission_at": to_tz_iso(sub.created_at, timezone) if sub else None,
                "last_submission_status": sub.status if sub else None,
            }
        )
    return rows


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
    if env is None or not env.enabled or not env.is_published:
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
        folder=str(task.folder_name),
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


def known_external_ids() -> set[str]:
    rows = db.session.query(Environment.stage_id, Environment.challenge_id).all()
    return {event_external_id(stage_id, challenge_id) for stage_id, challenge_id in rows}


def _never_published(event: dict[str, Any]) -> bool:
    # A missing field is not proof, so only an explicit null counts
    return "published_at" in event and event["published_at"] is None


def reconcile_events() -> dict[str, int]:
    """Cancel never-published events of this client whose owner LavBench deleted.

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
        try:
            events = client.list_events()
        except NanoColabError as exc:
            logger.warning("Could not list nanoColab events: %s", exc.message)
            return {"cancelled": 0, "failed": 0}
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
        cancelled = failed = 0
        for external_id in orphans[:MAX_CANCELS_PER_RUN]:
            if _cancel(client, external_id, "LavBench no longer has this environment"):
                cancelled += 1
                log_action(
                    admin_id=None,
                    action_type="cancel",
                    target_type="environment",
                    target_id=None,
                    details={"external_id": external_id},
                )
            else:
                failed += 1
        db.session.commit()
    return {"cancelled": cancelled, "failed": failed}
