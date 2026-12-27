"""Live workspaces from nanoColab's list: their state, what each viewer may do, and the actions."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import Any

from flask import Response, current_app

from config import Config
from models import Environment, Submission, Task, User, Workspace, db
from models.base import decrypt_field
from services.audit_service import log_action
from services.environment_service import Owner, closes_at, student_window, user_actor
from services.nanocolab_client import (
    STAFF,
    STUDENT,
    WORKSPACE_PAGE,
    NanoColabClient,
    NanoColabError,
)
from services.nanocolab_problems import nanocolab_error
from utils.cache_utils import cache_lock, get_redis_client
from utils.dates import iso_z, parse_iso_utc, to_tz_iso, utcnow
from utils.error_utils import err, with_retry_after
from utils.identity import jury_sees_alias, shows_alias
from utils.request_helpers import end_db_transaction
from utils.sse_utils import publish_environment_update

logger = logging.getLogger(__name__)

ErrorResult = tuple[Response, int]

# One list call per event every 15 s, shared by every page through Redis
LIST_FRESH_SECONDS = 15
LIST_KEEP_SECONDS = 3600
# nanoColab's controller reports every 15 s; three missed reports make a row unknown
STATUS_STALE_SECONDS = 45
CLOSED_LIFECYCLE = frozenset({"ARCHIVED", "PURGED"})
ACTIVE_OPERATION = frozenset({"QUEUED", "RUNNING"})
OPERATION_STATES = {"RESTART": "restarting", "RESTORE": "restoring", "RESET": "resetting"}
SERVER_STATES = {
    "STARTING": "starting",
    "RUNNING": "running",
    "STOPPING": "stopping",
    "STOPPED": "stopped",
}
WAITING_PHASES = frozenset({"ADDING_CAPACITY", "WAITING_FOR_CAPACITY"})
ADMIN_ACTIONS: dict[str, tuple[str, ...]] = {
    "running": ("open", "restart", "restore", "stop"),
    "starting": ("stop",),
    "restarting": ("stop",),
    "restoring": ("stop",),
    "problem": ("restart", "restore", "stop"),
    "unknown": ("restart", "restore", "stop"),
    # The server is off, so a stop here only keeps the workspace closed
    "stopped": ("restore", "stop"),
    "kept_closed": ("release",),
}
# nanoColab restarts only a running or failed server; a stopped one is opened again instead.
# A restore needs only the disk, so it works on a stopped workspace too
STUDENT_ACTIONS: dict[str, tuple[str, ...]] = {
    "running": ("restart", "restore"),
    "problem": ("restart", "restore"),
    "unknown": ("restart", "restore"),
    "stopped": ("restore",),
}
ACTOR_PREFIX = "lavbench:user:"


# ── The live list ──


@dataclass(frozen=True)
class LiveList:
    """nanoColab's rows by external user id, with how current they are."""

    rows: dict[str, dict[str, Any]] = field(default_factory=dict)
    updated_at: str | None = None
    stale: bool = False
    fresh_status: bool = False


def _list_key(external_id: str) -> str:
    """A hash: ``head`` holds when and how the list was read, ``u:<external user id>`` a row."""
    return f"nanocolab:workspaces:{external_id}:rows"


def _field(external_user_id: str) -> str:
    return f"u:{external_user_id}"


def _read(
    external_id: str, subjects: list[str] | None
) -> tuple[dict[str, Any] | None, dict[str, dict[str, Any]]]:
    """The stored head and rows: every row with no ``subjects``, else only theirs."""
    r = get_redis_client()
    if r is None:
        return None, {}
    key = _list_key(external_id)
    try:
        if subjects is None:
            stored = {k.decode(): v for k, v in r.hgetall(key).items()}
        else:
            names = ["head", *map(_field, subjects)]
            stored = dict(zip(names, r.hmget(key, names), strict=True))
    except Exception:
        logger.exception("Cache get error for %s", key)
        return None, {}
    raw = stored.pop("head", None)
    head = json.loads(raw) if raw else None
    if not isinstance(head, dict) or "fetched_at" not in head:
        return None, {}
    rows = {name[2:]: json.loads(value) for name, value in stored.items() if value is not None}
    return head, rows


def _write(external_id: str, head: dict[str, Any], rows: dict[str, dict[str, Any]] | None) -> None:
    """Store the head and rows in one transaction; ``None`` rows replace only the head."""
    r = get_redis_client()
    if r is None:
        return
    key = _list_key(external_id)
    mapping = {"head": json.dumps(head)}
    for name, row in (rows or {}).items():
        mapping[_field(name)] = json.dumps(row)
    try:
        with r.pipeline(transaction=True) as pipe:
            if rows is not None:
                # The old fields of students no longer listed go, freed off the main thread
                pipe.unlink(key)
            pipe.hset(key, mapping=mapping)  # type: ignore[arg-type]
            pipe.expire(key, LIST_KEEP_SECONDS)
            pipe.execute()
    except Exception:
        logger.exception("Cache set error for %s", key)


def _live(head: dict[str, Any] | None, rows: dict[str, dict[str, Any]]) -> LiveList:
    if head is None:
        return LiveList()
    observed = parse_iso_utc((head.get("sources") or {}).get("status_observed_at"))
    fresh = observed is not None and (utcnow() - observed).total_seconds() < STATUS_STALE_SECONDS
    generated = head.get("generated_at")
    return LiveList(
        rows=rows,
        updated_at=generated if isinstance(generated, str) else None,
        stale=not head.get("ok"),
        fresh_status=fresh,
    )


def live_workspaces(external_id: str, subjects: list[str] | None = None) -> LiveList:
    """The event's workspace list, or only the rows of ``subjects``; call it with no
    transaction open, since it may ask nanoColab."""
    head, rows = _read(external_id, subjects)
    if head and 0 <= time.time() - float(head["fetched_at"]) < LIST_FRESH_SECONDS:
        return _live(head, rows)
    client = NanoColabClient.from_config()
    if client is None:
        return _live(head, rows)
    # Each page is a call with its own deadline, so the lock covers as many pages as last time
    known = int((head or {}).get("count") or 0)
    lock_ttl = int(Config.NANOCOLAB_TIMEOUT_SECONDS) * (1 + known // WORKSPACE_PAGE) + 5
    with cache_lock(f"nanocolab:workspaces:{external_id}", ttl=lock_ttl) as got:
        if not got:
            # Another request is fetching; until it lands the last copy is the best there is
            return _live(head, rows)
        try:
            body = client.list_workspaces(external_id)
        except NanoColabError as exc:
            logger.warning("nanoColab workspace list failed: %s %s", exc.status, exc.code)
            # The rows stay as they were, marked stale
            failed = {**(head or {"count": 0}), "ok": False, "fetched_at": time.time()}
            _write(external_id, failed, None)
            return _live(failed, rows)
        listed = {
            str(row["external_user_id"]): row
            for row in body.get("workspaces") or []
            if isinstance(row, dict) and isinstance(row.get("external_user_id"), str)
        }
        fetched = {
            "fetched_at": time.time(),
            "ok": True,
            "generated_at": body.get("generated_at"),
            "sources": body.get("sources") or {},
            "count": len(listed),
        }
        _write(external_id, fetched, listed)
    if subjects is not None:
        listed = {name: listed[name] for name in subjects if name in listed}
    return _live(fetched, listed)


def _remember(external_id: str, rows: dict[str, dict[str, Any]]) -> None:
    """Put the rows an action changed into the shared copy, so every page sees them at once."""
    r = get_redis_client()
    if r is None or not rows:
        return
    key = _list_key(external_id)
    try:
        if not r.hexists(key, "head"):
            return
        with r.pipeline(transaction=True) as pipe:
            changed = {_field(name): json.dumps(row) for name, row in rows.items()}
            pipe.hset(key, mapping=changed)  # type: ignore[arg-type]
            pipe.expire(key, LIST_KEEP_SECONDS)
            pipe.execute()
    except Exception:
        logger.exception("Cache set error for %s", key)


# ── State and actions ──


def _operation(row: dict[str, Any] | None) -> dict[str, Any] | None:
    operation = (row or {}).get("operation")
    if isinstance(operation, dict) and operation.get("state") in ACTIVE_OPERATION:
        return operation
    return None


def _server(row: dict[str, Any] | None) -> dict[str, Any]:
    server = (row or {}).get("server")
    return server if isinstance(server, dict) else {}


def workspace_state(row: dict[str, Any] | None, *, opened: bool, ended: bool, fresh: bool) -> str:
    """The one mapper from nanoColab's row to the state LavBench shows, in precedence order."""
    if ended or (row or {}).get("state") in CLOSED_LIFECYCLE:
        return "closed"
    if (row or {}).get("block"):
        return "kept_closed"
    operation = _operation(row)
    if operation:
        return OPERATION_STATES.get(str(operation.get("kind")), "restarting")
    if row is None or not fresh:
        return "unknown" if opened else "not_opened"
    server = _server(row).get("state")
    if row.get("problem") or server == "FAILED":
        return "problem"
    if server in SERVER_STATES:
        return SERVER_STATES[str(server)]
    return "stopped" if opened else "not_opened"


def workspace_actions(state: str, row: dict[str, Any] | None, role: str) -> list[str]:
    """The one place that decides what this viewer may do to the workspace now."""
    if role == "competitor":
        return list(STUDENT_ACTIONS.get(state, ()))
    if role != "admin":
        return []
    actions = list(ADMIN_ACTIONS.get(state, ()))
    # A keep-closed stop whose server did not stop yet is finished by stopping again
    if state == "kept_closed" and _server(row).get("state") in ("STARTING", "RUNNING"):
        actions.append("stop")
    if state != "closed" and (row or {}).get("staff_sessions"):
        actions.append("end_access")
    return actions


def _local(value: Any, timezone: str) -> str | None:
    parsed = parse_iso_utc(value)
    return to_tz_iso(parsed, timezone) if parsed else None


def _state_since(state: str, row: dict[str, Any] | None) -> Any:
    if row is None or state in ("closed", "not_opened", "unknown"):
        return None
    if state == "kept_closed":
        return (row.get("block") or {}).get("since")
    operation = _operation(row)
    if operation:
        return operation.get("started_at") or operation.get("requested_at")
    if state == "problem" and isinstance(row.get("problem"), dict):
        return row["problem"].get("at")
    return _server(row).get("since")


@dataclass(frozen=True)
class Viewer:
    """Who looks at the rows: the role, and the admins' names for staff access."""

    role: str
    staff_names: dict[str, str] = field(default_factory=dict)


def _staff_access(
    row: dict[str, Any] | None, viewer: Viewer, timezone: str
) -> list[dict[str, Any]]:
    if viewer.role == "jury":
        return []
    admin = viewer.role == "admin"
    sessions = [s for s in (row or {}).get("staff_sessions") or [] if isinstance(s, dict)]
    return [
        {
            "session_id": session.get("session_id") if admin else None,
            "by": viewer.staff_names.get(str(session.get("staff_external_id"))) if admin else None,
            "since": _local(session.get("created_at"), timezone),
            "until": _local(session.get("expires_at"), timezone),
        }
        for session in sessions
    ]


def _actor_name(actor: Any, staff_names: dict[str, str]) -> str | None:
    if isinstance(actor, str) and actor.startswith(ACTOR_PREFIX):
        return staff_names.get(actor[len(ACTOR_PREFIX) :], actor)
    return str(actor) if actor else None


def live_view(
    row: dict[str, Any] | None,
    *,
    opened: bool,
    ended: bool,
    fresh: bool,
    viewer: Viewer,
    timezone: str,
) -> dict[str, Any]:
    """The live fields of one workspace for one viewer; problem text and staff names are for
    admins only."""
    state = workspace_state(row, opened=opened, ended=ended, fresh=fresh)
    admin = viewer.role == "admin"
    live = row or {}
    problem = live.get("problem") if state == "problem" else None
    last_exit = live.get("last_exit") if state != "closed" else None
    block = live.get("block") if admin else None
    usage = live.get("usage") if state == "running" else None
    activity = live.get("activity") if state != "closed" else None
    return {
        "state": state,
        "state_since": _local(_state_since(state, row), timezone),
        "waiting_for_capacity": state == "starting"
        and _server(row).get("launch_phase") in WAITING_PHASES,
        "problem": {
            "code": str(problem.get("code") or ""),
            "message": problem.get("detail") if admin else None,
            "at": _local(problem.get("at"), timezone),
        }
        if isinstance(problem, dict)
        else None,
        "last_exit": {
            "reason": str(last_exit.get("reason") or "").lower(),
            "at": _local(last_exit.get("at"), timezone),
        }
        if isinstance(last_exit, dict)
        else None,
        "last_activity_at": _local(activity.get("last_activity_at"), timezone)
        if isinstance(activity, dict)
        else None,
        "usage": {**usage, "sampled_at": _local(usage.get("sampled_at"), timezone)}
        if isinstance(usage, dict)
        else None,
        "staff_access": _staff_access(row, viewer, timezone) if state != "closed" else [],
        "kept_closed": {
            "by": _actor_name(block.get("actor"), viewer.staff_names),
            "reason": block.get("reason"),
            "since": _local(block.get("since"), timezone),
        }
        if isinstance(block, dict)
        else None,
        "actions": workspace_actions(state, row, viewer.role),
    }


# ── The staff list ──


def subject(user_id: Any) -> str:
    """nanoColab's external user id for a LavBench user."""
    return str(user_id).lower()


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


def display_name(user: User) -> str:
    """A person's name for staff views, else their username."""
    name = f"{decrypt_field(user.name) or ''} {decrypt_field(user.surname) or ''}".strip()
    return name or str(user.username)


def staff_names() -> dict[str, str]:
    """Every admin's display name by the id nanoColab knows them by."""
    return {subject(admin.id): display_name(admin) for admin in User.query.filter_by(role="admin")}


def workspace_list(env: Environment, owner: Owner, viewer_role: str) -> dict[str, Any]:
    """Every registered student with their live workspace and latest submission, as
    ``utils.identity`` lets this viewer see them; nanoColab is read with no transaction open."""
    timezone = owner.challenge.timezone or "UTC"
    by_alias = viewer_role == "jury" and jury_sees_alias(owner.challenge)
    show_alias = shows_alias(viewer_role, owner.challenge)
    admin = viewer_role == "admin"
    # Ordered by what the viewer is shown, so a row cannot be matched across the start
    students = (
        User.query.filter_by(role="competitor", challenge_id=owner.challenge.id)
        .order_by(User.alias_id if by_alias else User.username)
        .all()
    )
    workspaces = {str(w.user_id): w for w in Workspace.query.filter_by(environment_id=env.id)}
    tasks = owner.tasks()
    latest = _latest_submissions([task.id for task in tasks])
    rows: list[dict[str, Any]] = []
    subjects: list[str] = []
    for user in students:
        workspace = workspaces.get(str(user.id))
        sub = latest.get(str(user.id))
        subjects.append(subject(user.id))
        rows.append(
            {
                "user_id": None if by_alias else user.id,
                "alias": user.alias_id if show_alias else None,
                "name": display_name(user) if admin else None,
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
    viewer = Viewer(role=viewer_role, staff_names=staff_names() if admin else {})
    ended = utcnow() >= closes_at(env, owner)
    # Before publish nanoColab has no workspaces, and after the end every row is closed
    due = bool(env.is_published) and not ended
    external_id = owner.external_id
    end_db_transaction()
    live = live_workspaces(external_id) if due else LiveList()
    for key, row in zip(subjects, rows, strict=True):
        row.update(
            live_view(
                live.rows.get(key),
                opened=bool(row["opened"]),
                ended=ended,
                fresh=live.fresh_status,
                viewer=viewer,
                timezone=timezone,
            )
        )
    return {
        "updated_at": _local(live.updated_at, timezone),
        "stale": live.stale,
        # The tasks whose files a restore can bring back
        "tasks": [{"id": task.id, "title": task.title} for task in tasks],
        "workspaces": rows,
    }


# ── Actions ──


@dataclass(frozen=True)
class Target:
    """The student an action is for, with what nanoColab needs, read before the call."""

    env_id: Any
    challenge_id: Any
    external_id: str
    user_id: Any
    subject: str
    alias: str
    workspace_id: str
    opened: bool
    ended: bool
    timezone: str


def targets(
    env: Environment, owner: Owner, user_ids: list[Any]
) -> dict[str, Target | ErrorResult] | ErrorResult:
    """The students' workspaces in this environment, by user id, in two queries; asks the list
    once and only for students who never opened one."""
    if not env.is_published:
        return err("ERR_ENVIRONMENT_NOT_OPEN", 409)
    students = User.query.filter(
        User.id.in_(user_ids), User.role == "competitor", User.challenge_id == owner.challenge.id
    ).all()
    rows = {
        str(row.user_id): row
        for row in Workspace.query.filter(
            Workspace.environment_id == env.id,
            Workspace.user_id.in_([student.id for student in students]),
        )
    }
    ended = utcnow() >= closes_at(env, owner)
    found = {
        str(student.id): Target(
            env_id=env.id,
            challenge_id=owner.challenge.id,
            external_id=owner.external_id,
            user_id=student.id,
            subject=subject(student.id),
            alias=str(student.alias_id or "")[:64] or "student",
            workspace_id=rows[str(student.id)].workspace_id if str(student.id) in rows else "",
            opened=str(student.id) in rows,
            ended=ended,
            timezone=owner.challenge.timezone or "UTC",
        )
        for student in students
    }
    live = LiveList()
    if any(not item.workspace_id for item in found.values()):
        # A contest's roster creates workspaces before anyone opens them
        external_id = owner.external_id
        unopened = [item.subject for item in found.values() if not item.workspace_id]
        end_db_transaction()
        live = live_workspaces(external_id, unopened)
    answer: dict[str, Target | ErrorResult] = {}
    for user_id in map(str, user_ids):
        item = found.get(user_id)
        if item is None:
            answer[user_id] = err("ERR_USER_NOT_FOUND", 404)
            continue
        live_id = (live.rows.get(item.subject) or {}).get("workspace_id")
        if not item.workspace_id and not live_id:
            answer[user_id] = err("ERR_WORKSPACE_NOT_OPENED", 409)
            continue
        answer[user_id] = item if item.workspace_id else replace(item, workspace_id=str(live_id))
    return answer


def target(env: Environment, owner: Owner, user_id: Any) -> Target | ErrorResult:
    """The student's workspace in this environment; asks the list only for one never opened."""
    found = targets(env, owner, [user_id])
    return found if isinstance(found, tuple) else found[str(user_id)]


def operation_key(user_id: Any, header: str | None, workspace_id: str) -> str:
    """The Idempotency-Key for nanoColab: a browser's retry of one click repeats it."""
    if not header:
        return uuid.uuid4().hex
    return hashlib.sha256(f"lavbench:{user_id}:{header}:{workspace_id}".encode()).hexdigest()


@dataclass(frozen=True)
class Done:
    """An action's effect on the row and what the audit log records about it."""

    action: str
    patch: Callable[[dict[str, Any]], None]
    details: dict[str, Any] = field(default_factory=dict)
    answer: dict[str, Any] = field(default_factory=dict)
    # Set when nanoColab kept the change but asks for the call again, in seconds
    retry_after: int | None = None


@dataclass(frozen=True)
class Acted:
    done: Done
    row: dict[str, Any]


def _stop(
    client: NanoColabClient, item: Target, actor_id: Any, keep_closed: bool, reason: str | None
) -> Done:
    try:
        answer = client.stop_workspace(
            item.workspace_id,
            item.subject,
            user_actor(actor_id),
            STAFF,
            reason=reason or None,
            block=keep_closed,
        )
    except NanoColabError as exc:
        if not (keep_closed and (exc.problem or {}).get("block_recorded")):
            raise
        # The block holds although the Hub did not answer; stopping again ends the server
        block = {"actor": user_actor(actor_id), "reason": reason, "since": iso_z(utcnow())}
        return Done(
            action="workspace_keep_closed",
            patch=lambda row: row.update(block=row.get("block") or block),
            details={"server": "NOT_STOPPED"},
            retry_after=exc.retry_after or Config.NANOCOLAB_BUSY_RETRY_SECONDS,
        )

    def patch(row: dict[str, Any]) -> None:
        if answer.get("server") in ("STOPPED", "STOPPING"):
            row["server"] = {**_server(row), "state": answer["server"]}
        row["block"] = answer.get("block")
        row["staff_sessions"] = []

    return Done(
        action="workspace_keep_closed" if keep_closed else "workspace_stop",
        patch=patch,
        details={
            "server": answer.get("server"),
            "staff_sessions_ended": answer.get("staff_sessions_ended", 0),
            "sessions_revoked": answer.get("sessions_revoked", 0),
        },
    )


def _restart(
    client: NanoColabClient, item: Target, actor_id: Any, role: str, key: str, reason: str | None
) -> Done:
    answer = client.restart_workspace(
        item.workspace_id, item.subject, user_actor(actor_id), role, key, reason=reason or None
    )
    operation = answer.get("operation") or {}

    def patch(row: dict[str, Any]) -> None:
        row["operation"] = operation
        row["staff_sessions"] = []

    return Done(
        action="workspace_restart",
        patch=patch,
        details={"operation_id": operation.get("operation_id")},
    )


def _restore(
    client: NanoColabClient,
    item: Target,
    actor_id: Any,
    role: str,
    key: str,
    task: Task,
    reason: str | None,
) -> Done:
    answer = client.restore_workspace(
        item.workspace_id,
        item.subject,
        user_actor(actor_id),
        role,
        key,
        task.folder_name,
        reason=reason or None,
    )
    operation = answer.get("operation") or {}
    return Done(
        action="workspace_restore",
        patch=lambda row: row.update(operation=operation),
        details={
            "operation_id": operation.get("operation_id"),
            "task_id": str(task.id),
            "folder": task.folder_name,
        },
    )


def _live_row(item: Target, live: LiveList) -> dict[str, Any]:
    row = live.rows.get(item.subject)
    if row:
        return copy.deepcopy(row)
    return {"workspace_id": item.workspace_id, "external_user_id": item.subject}


def _act(
    item: Target,
    actor_id: Any,
    reason: str | None,
    work: Callable[[NanoColabClient], Done],
    *,
    by_student: bool = False,
) -> Acted | ErrorResult:
    """Call nanoColab with no transaction open, then audit the action, share the changed row
    with the student's and the staff's pages and return it as this viewer sees it."""
    if by_student:
        viewer = Viewer(role="competitor")
    else:
        viewer = Viewer(role="admin", staff_names=staff_names())
    end_db_transaction()
    client = NanoColabClient.from_config()
    if client is None:
        return err("ERR_NANOCOLAB_UNAVAILABLE", 503)
    try:
        done = work(client)
    except NanoColabError as exc:
        return nanocolab_error(exc)
    # Only this student's row and the list's head, not the whole event
    live = live_workspaces(item.external_id, [item.subject])
    row = _live_row(item, live)
    done.patch(row)
    _remember(item.external_id, {item.subject: row})
    log_action(
        admin_id=None if by_student else actor_id,
        action_type=done.action,
        target_type="environment",
        target_id=item.env_id,
        details=done.details,
        target_user_id=item.user_id,
        reason=reason or None,
    )
    db.session.commit()
    # The student's own pages and the staff's, not every page of the competition
    publish_environment_update(item.challenge_id, user_id=item.user_id)
    view = live_view(
        row,
        opened=item.opened,
        ended=item.ended,
        fresh=live.fresh_status,
        viewer=viewer,
        timezone=item.timezone,
    )
    return Acted(done=done, row={"user_id": item.user_id, "opened": item.opened, **view})


def stop(
    item: Target, actor_id: Any, keep_closed: bool, reason: str | None
) -> dict[str, Any] | ErrorResult:
    """Stop the student's server; keep closed also refuses every launch until released."""
    acted = _act(item, actor_id, reason, lambda c: _stop(c, item, actor_id, keep_closed, reason))
    if not isinstance(acted, Acted):
        return acted
    if acted.done.retry_after is not None:
        return with_retry_after(err("ERR_WORKSPACE_STOP_INCOMPLETE", 503), acted.done.retry_after)
    return acted.row


def release(item: Target, actor_id: Any, reason: str | None) -> dict[str, Any] | ErrorResult:
    """Let the student open the workspace again; it does not start the server."""

    def work(client: NanoColabClient) -> Done:
        client.release_workspace(
            item.workspace_id, item.subject, user_actor(actor_id), reason=reason or None
        )
        return Done(action="workspace_release", patch=lambda row: row.update(block=None))

    acted = _act(item, actor_id, reason, work)
    return acted.row if isinstance(acted, Acted) else acted


def restart(
    item: Target, actor_id: Any, role: str, key: str, reason: str | None
) -> dict[str, Any] | ErrorResult:
    """Queue a restart of the running server: running code stops, saved files stay."""
    by_student = role == STUDENT
    acted = _act(
        item,
        actor_id,
        reason,
        lambda c: _restart(c, item, actor_id, role, key, reason),
        by_student=by_student,
    )
    if not isinstance(acted, Acted):
        return acted
    return student_card(acted.row) if by_student else acted.row


def restore(
    item: Target, actor_id: Any, role: str, key: str, task: Task, reason: str | None
) -> dict[str, Any] | ErrorResult:
    """Queue a restore of the task's original files: the server keeps running, the student's own
    files and prepared runs stay."""
    by_student = role == STUDENT
    acted = _act(
        item,
        actor_id,
        reason,
        lambda c: _restore(c, item, actor_id, role, key, task, reason),
        by_student=by_student,
    )
    if not isinstance(acted, Acted):
        return acted
    return student_card(acted.row) if by_student else acted.row


def start_staff_access(item: Target, actor_id: Any, reason: str) -> dict[str, Any] | ErrorResult:
    """Open the running workspace to this admin for a while. nanoColab knows the student by
    alias only, and the student's card shows the access."""
    staff = subject(actor_id)

    def work(client: NanoColabClient) -> Done:
        answer = client.start_staff_session(
            item.workspace_id, item.subject, staff, item.alias, user_actor(actor_id), reason
        )
        mine = {
            "session_id": answer.get("session_id"),
            "staff_external_id": staff,
            "created_at": answer.get("created_at"),
            "opened_at": None,
            "expires_at": answer.get("expires_at"),
        }

        def patch(row: dict[str, Any]) -> None:
            others = [
                s
                for s in row.get("staff_sessions") or []
                if isinstance(s, dict) and s.get("session_id") != mine["session_id"]
            ]
            row["staff_sessions"] = [*others, mine]

        return Done(
            action="staff_access_start",
            patch=patch,
            details={"session_id": mine["session_id"], "until": mine["expires_at"]},
            answer=answer,
        )

    acted = _act(item, actor_id, reason, work)
    if not isinstance(acted, Acted):
        return acted
    answer = acted.done.answer
    return {
        "launch_url": str(answer.get("launch_url") or ""),
        "launch_token": str(answer.get("launch_token") or ""),
        "expires_at": str(answer.get("launch_expires_at") or ""),
        "session_id": str(answer.get("session_id") or ""),
        "until": _local(answer.get("expires_at"), item.timezone),
        "authorize_access": True,
        "workspace": acted.row,
    }


def end_staff_access(
    item: Target, actor_id: Any, session_id: str, reason: str | None
) -> dict[str, Any] | ErrorResult:
    def work(client: NanoColabClient) -> Done:
        client.end_staff_session(
            item.workspace_id, session_id, item.subject, user_actor(actor_id), reason or None
        )

        def patch(row: dict[str, Any]) -> None:
            row["staff_sessions"] = [
                s
                for s in row.get("staff_sessions") or []
                if isinstance(s, dict) and s.get("session_id") != session_id
            ]

        return Done(action="staff_access_end", patch=patch, details={"session_id": session_id})

    acted = _act(item, actor_id, reason, work)
    return acted.row if isinstance(acted, Acted) else acted


def bulk_concurrency() -> int:
    """Bulk calls at once, never more than one process may make, so launches keep a share."""
    return max(1, min(Config.NANOCOLAB_BULK_CONCURRENCY, Config.NANOCOLAB_MAX_CONCURRENT_CALLS))


def bulk(
    env: Environment,
    owner: Owner,
    action: str,
    user_ids: list[Any],
    actor_id: Any,
    key: str | None,
    reason: str | None,
) -> dict[str, Any] | ErrorResult:
    """Stop or restart many workspaces, a few calls at a time; one result per student."""
    if NanoColabClient.from_config() is None:
        return err("ERR_NANOCOLAB_UNAVAILABLE", 503)
    items = targets(env, owner, user_ids)
    if isinstance(items, tuple):
        return items
    env_id, challenge_id, external_id = env.id, owner.challenge.id, owner.external_id
    end_db_transaction()
    app = current_app._get_current_object()  # type: ignore[attr-defined]

    def call(item: Target) -> Done | NanoColabError:
        # The thread needs the app only for the Redis bulkhead; it never uses the database
        with app.app_context():
            client = NanoColabClient.from_config()
            if client is None:
                return NanoColabError(503, "nanoColab is not configured")
            try:
                if action == "stop":
                    return _stop(client, item, actor_id, False, reason)
                restart_id = operation_key(actor_id, key, item.workspace_id)
                return _restart(client, item, actor_id, STAFF, restart_id, reason)
            except NanoColabError as exc:
                return exc

    ready = [item for item in items.values() if isinstance(item, Target)]
    with ThreadPoolExecutor(max_workers=bulk_concurrency()) as pool:
        outcomes = dict(zip([i.subject for i in ready], pool.map(call, ready), strict=True))
    # One read of the shared list for every row, not one per student
    live = live_workspaces(external_id, [item.subject for item in ready])
    results = []
    changed: dict[str, dict[str, Any]] = {}
    for user_id, item in items.items():
        outcome = outcomes[item.subject] if isinstance(item, Target) else item
        if isinstance(outcome, Done) and isinstance(item, Target):
            row = _live_row(item, live)
            outcome.patch(row)
            changed[item.subject] = row
            log_action(
                admin_id=actor_id,
                action_type=outcome.action,
                target_type="environment",
                target_id=env_id,
                details={**outcome.details, "bulk": True},
                target_user_id=item.user_id,
                reason=reason or None,
            )
            results.append({"key": user_id, "ok": True, "code": None, "message": None})
            continue
        error = nanocolab_error(outcome) if isinstance(outcome, NanoColabError) else outcome
        body = error[0].get_json() if isinstance(error, tuple) else {}
        results.append(
            {"key": user_id, "ok": False, "code": body.get("code"), "message": body.get("error")}
        )
    if changed:
        _remember(external_id, changed)
    db.session.commit()
    if changed:
        publish_environment_update(challenge_id)
    return {"results": results}


# ── The student's card ──


def student_workspace(env: Environment, owner: Owner, user_id: Any) -> dict[str, Any] | None:
    """The student's own live state and actions inside the window, and any open staff access."""
    if student_window(env, owner) != "open":
        return None
    opened = Workspace.query.filter_by(environment_id=env.id, user_id=user_id).first() is not None
    external_id = owner.external_id
    timezone = owner.challenge.timezone or "UTC"
    end_db_transaction()
    live = live_workspaces(external_id, [subject(user_id)])
    view = live_view(
        live.rows.get(subject(user_id)),
        opened=opened,
        ended=False,
        fresh=live.fresh_status,
        viewer=Viewer(role="competitor"),
        timezone=timezone,
    )
    return student_card(view)


def student_card(view: dict[str, Any]) -> dict[str, Any]:
    """What the student's card shows of their own workspace."""
    access = view["staff_access"]
    return {
        "state": view["state"],
        "actions": view["actions"],
        # The student is always told while staff can open their workspace
        "staff_access": {
            "since": min(a["since"] or "" for a in access) or None,
            "until": max(a["until"] or "" for a in access) or None,
        }
        if access
        else None,
    }
