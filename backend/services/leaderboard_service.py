"""Service-layer functions for leaderboard computation and caching."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, cast

from sqlalchemy import and_, or_
from sqlalchemy.orm import joinedload

from models import (
    Challenge,
    ResultSnapshot,
    Stage,
    Submission,
    Task,
    User,
    db,
    is_metric_lower_better,
)
from models.task import STAFF_ROLES
from schemas.responses import TaskResponse
from schemas.responses.leaderboard import (
    CompetitorLeaderboardEntry,
    LeaderboardHeader,
    StaffLeaderboardEntry,
)
from services.contest_rules import (
    assign_overall_ranks,
    attach_windows,
    counted_run,
    counted_run_order,
    points_editable,
    points_reason_required,
    ranked_by_points,
    ranking_key,
    submission_deadline,
    task_window,
    window_state,
)
from services.environment_service import task_environments
from services.submission_status import COMPLETED
from services.task_data import problem_codes_by_task
from services.task_locks import task_locks
from utils.cache_utils import (
    bump_leaderboard_version,
    cache_lock,
    get_cached,
    get_redis_client,
    leaderboard_cache_key,
    set_cached,
)
from utils.dates import utcnow
from utils.identity import NAMES, identity_view, is_blind, jury_sees_alias, shows_alias
from utils.json_utils import safe_json_loads
from utils.score_visibility import can_view_private_scores, private_scores_revealed
from utils.task_visibility import competitor_visible_tasks

logger = logging.getLogger(__name__)

# Single lifetime of the cached challenge leaderboard; the beat task rebuilds it on
# every change, so this only bounds how long an unchanged leaderboard is kept
LEADERBOARD_CACHE_SECONDS = 300
_REBUILD_LOCK_SECONDS = 30
_LOCK_WAIT_SECONDS = 3.0
_LOCK_POLL_SECONDS = 0.3
# The fixed name of the Baseline row; it carries no user record for any viewer
BASELINE_LABEL = "Baseline"


def build_and_cache_leaderboard(challenge_id: uuid.UUID | str) -> list[dict[str, Any]] | None:
    """Return the cached leaderboard, computing it only when no cached value exists.

    A cached value is served even while the beat task rebuilds it, so readers never
    stampede. On a cold cache one reader computes under the lock; the others wait
    briefly for that result and compute themselves only if it never appears.
    """
    cache_key = leaderboard_cache_key(challenge_id)
    cached: Any = get_cached(cache_key)
    if cached is not None:
        return cached  # type: ignore[no-any-return]

    with cache_lock(f"lock:{cache_key}", ttl=_REBUILD_LOCK_SECONDS) as got_lock:
        if not got_lock:
            cached = _wait_for_cached(cache_key)
            if cached is not None:
                return cached  # type: ignore[no-any-return]
        entries = _compute_leaderboard_entries(challenge_id)
        if entries is not None:
            set_cached(cache_key, entries, timeout=LEADERBOARD_CACHE_SECONDS)
        return entries


def rebuild_leaderboard(challenge_id: uuid.UUID | str) -> bool:
    """Recompute and cache the leaderboard (beat task).

    Returns False without computing when another process holds the rebuild lock;
    readers keep the current cached value meanwhile and the caller retries later.
    """
    cache_key = leaderboard_cache_key(challenge_id)
    with cache_lock(f"lock:{cache_key}", ttl=_REBUILD_LOCK_SECONDS) as got_lock:
        if not got_lock:
            return False
        entries = _compute_leaderboard_entries(challenge_id)
        if entries is not None:
            set_cached(cache_key, entries, timeout=LEADERBOARD_CACHE_SECONDS)
            bump_leaderboard_version(challenge_id)
        return True


def _wait_for_cached(cache_key: str) -> Any:
    """Poll for the value another process is building; None when it never appears."""
    deadline = time.monotonic() + _LOCK_WAIT_SECONDS
    while time.monotonic() < deadline:
        time.sleep(_LOCK_POLL_SECONDS)
        cached = get_cached(cache_key)
        if cached is not None:
            return cached
    return None


def _compute_leaderboard_entries(challenge_id: uuid.UUID | str) -> list[dict[str, Any]] | None:
    """Compute the full (unfiltered) leaderboard for a challenge; None if it does not exist."""
    challenge = db.session.get(Challenge, challenge_id)
    if not challenge:
        return None

    tasks = Task.query.filter_by(challenge_id=challenge_id).order_by(Task.id.asc()).all()

    challenge_finalized = challenge.scores_finalized

    from sqlalchemy import func

    test_stage_task_ids = [
        s[0]
        for s in db.session.query(Task.id)
        .join(Stage, Task.stage_id == Stage.id)
        .filter(Stage.challenge_id == challenge_id, Stage.is_test)
        .all()
    ]
    is_baseline = Submission.is_baseline.is_(True)
    eligible_clauses = []
    for task in tasks:
        deadline = submission_deadline(task, challenge)
        if deadline is None:
            eligible_clauses.append(Submission.task_id == task.id)
        else:
            # A baseline is a reference run, not an entry, so a re-run after the deadline counts
            eligible_clauses.append(
                and_(
                    Submission.task_id == task.id,
                    or_(is_baseline, Submission.created_at <= deadline),
                )
            )

    subq = (
        db.session.query(
            Submission.id.label("sub_id"),
            func.row_number()
            .over(
                # Its own partition keeps a baseline from hiding behind its runner's test runs
                partition_by=(Submission.user_id, Submission.task_id, Submission.is_baseline),
                order_by=counted_run_order(),
            )
            .label("rn"),
        )
        .filter(
            Submission.challenge_id == challenge_id,
            Submission.status == COMPLETED,
            ~Submission.task_id.in_(test_stage_task_ids) if test_stage_task_ids else True,
            or_(*eligible_clauses) if eligible_clauses else False,
        )
        .subquery()
    )

    all_completed = (
        Submission.query.join(subq, Submission.id == subq.c.sub_id)
        .filter(subq.c.rn == 1)
        .options(
            joinedload(Submission.challenge),
            joinedload(Submission.task),
        )
        .all()
    )

    # Group competitor runs by (user_id, task_id); a re-run replaces a task's baseline
    sub_by_key: dict[tuple[uuid.UUID, uuid.UUID], list[Submission]] = {}
    baseline_by_task: dict[uuid.UUID, Submission] = {}
    for s in all_completed:
        if s.is_baseline:
            existing = baseline_by_task.get(s.task_id)
            if existing is None or (s.created_at or datetime.min) > (
                existing.created_at or datetime.min
            ):
                baseline_by_task[s.task_id] = s
            continue
        key = (s.user_id, s.task_id)
        sub_by_key.setdefault(key, []).append(s)

    competitors = User.query.filter_by(role="competitor", challenge_id=challenge_id).all()
    challenge_cache = {challenge.id: challenge}
    leaderboard_entries = []

    for comp in competitors:
        task_scores = {}
        has_submitted = False

        for task in tasks:
            user_subs_for_task = sub_by_key.get((comp.id, task.id), [])
            chosen_sub = counted_run(task, user_subs_for_task, challenge)

            if chosen_sub:
                has_submitted = True
                task_scores[str(task.id)] = {
                    "public_score": chosen_sub.public_score,
                    "private_score": chosen_sub.private_score,
                    "submission_id": chosen_sub.id,
                    "execution_time_ms": chosen_sub.execution_time_ms or 0,
                    "created_at": chosen_sub.created_at,
                }
            else:
                task_scores[str(task.id)] = {
                    "public_score": None,
                    "private_score": None,
                    "submission_id": None,
                    "execution_time_ms": 0,
                    "created_at": None,
                }

        pub_scores_list = [
            v["public_score"] for v in task_scores.values() if v["public_score"] is not None
        ]
        priv_scores_list = [
            v["private_score"] for v in task_scores.values() if v["private_score"] is not None
        ]

        if pub_scores_list:
            tot_pub = 0.0
            for task in tasks:
                sc = task_scores[str(task.id)]["public_score"]
                if sc is not None:
                    tot_pub += sc
                else:
                    tot_pub += 0.0
            aggregated_public = tot_pub
        else:
            aggregated_public = None

        if priv_scores_list:
            tot_priv = 0.0
            for task in tasks:
                sc = task_scores[str(task.id)]["private_score"]
                if sc is not None:
                    tot_priv += sc
                else:
                    tot_priv += 0.0
            aggregated_private = tot_priv
        else:
            aggregated_private = None

        manual_points_dict = {}
        if comp.manual_points:
            if isinstance(comp.manual_points, dict):
                manual_points_dict = comp.manual_points
            elif isinstance(comp.manual_points, str):
                try:
                    manual_points_dict = json.loads(comp.manual_points)
                except Exception as e:
                    logger.exception("Failed to parse manual_points for user %s: %s", comp.id, e)
                    manual_points_dict = {}

        # Points may have 2 decimals; rounding keeps float noise out of rank ties
        total_points = round(sum(manual_points_dict.get(str(t.id), 0) for t in tasks), 2)

        total_exec_time = 0
        sub_dates: list[Any] = []
        for v in task_scores.values():
            if v.get("submission_id") is not None:
                total_exec_time += v.get("execution_time_ms") or 0
                if v.get("created_at"):
                    sub_dates.append(v.get("created_at"))

        earliest_sub_date = min(sub_dates) if sub_dates else datetime.max

        entry_dict = {
            "user": comp.to_dict(
                view_role="admin",
                current_user_id=None,
                challenge_cache=challenge_cache,
            ),
            "task_scores": task_scores,
            "public_score": aggregated_public,
            "private_score": aggregated_private,
            "total_points": total_points,
            "has_submitted": has_submitted,
            "total_execution_time_ms": total_exec_time,
            "earliest_submission_time": earliest_sub_date,
        }
        leaderboard_entries.append(entry_dict)

    # One Baseline row per task, with no user record: every viewer sees the label and scores
    for task_id, baseline_sub in baseline_by_task.items():
        bt_scores = {}
        for t in tasks:
            if t.id == task_id:
                bt_scores[str(t.id)] = {
                    "public_score": baseline_sub.public_score,
                    "private_score": baseline_sub.private_score,
                    "submission_id": baseline_sub.id,
                    "execution_time_ms": baseline_sub.execution_time_ms or 0,
                    "created_at": baseline_sub.created_at,
                }
            else:
                bt_scores[str(t.id)] = {
                    "public_score": None,
                    "private_score": None,
                    "submission_id": None,
                    "execution_time_ms": 0,
                    "created_at": None,
                }
        baseline_entry = {
            "user": None,
            "label": BASELINE_LABEL,
            "task_scores": bt_scores,
            "public_score": baseline_sub.public_score,
            "private_score": baseline_sub.private_score,
            "total_points": 0,
            "has_submitted": True,
            "total_execution_time_ms": baseline_sub.execution_time_ms or 0,
            "earliest_submission_time": baseline_sub.created_at,
            "is_baseline_entry": True,
        }
        leaderboard_entries.append(baseline_entry)

    cached_entries = sorted(
        leaderboard_entries,
        key=lambda e: ranking_key(e, challenge_finalized, _shown_name(e)),
    )
    assign_overall_ranks(cached_entries, by_points=challenge_finalized)

    # Convert datetime objects to string for JSON serialization
    for entry in cached_entries:
        if isinstance(entry.get("earliest_submission_time"), datetime):
            entry["earliest_submission_time"] = (
                entry["earliest_submission_time"].isoformat() + "Z"
                if entry["earliest_submission_time"] != datetime.max
                else None
            )
        for ts_score in entry["task_scores"].values():
            if isinstance(ts_score.get("created_at"), datetime):
                ts_score["created_at"] = ts_score["created_at"].isoformat() + "Z"

    return cached_entries


def _shown_name(entry: dict[str, Any]) -> str:
    """The name a row shows its viewer: the full name, else the alias; the Baseline's label."""
    user = entry.get("user") or {}
    full_name = f"{user.get('name') or ''} {user.get('surname') or ''}".strip()
    return str(full_name or user.get("alias_id") or entry.get("label") or "")


# ── Per-audience boards ──
# Viewers with equal visibility inputs share one board, so no board holds one student's data:
# one Redis hash with the header, every row once and each view's order of rows

BOARD_SECONDS = 300
_BOARD_WAIT_SECONDS = 2.0
_BOARD_POLL_SECONDS = 0.1
LEADERBOARD_PER_PAGE = 100
LEADERBOARD_MAX_PER_PAGE = 200
# The view of the general tab; a stage or task view is named by its id
OVERALL_VIEW = ""


@dataclass(frozen=True)
class Audience:
    """Everything a leaderboard board depends on besides the leaderboard data itself."""

    role: str
    task_ids: tuple[str, ...]
    stage_ids: tuple[str, ...]
    private_task_ids: tuple[str, ...]
    points_task_ids: tuple[str, ...]
    by_points: bool
    # A stage can be final, and revealed, before its competition
    points_stage_ids: tuple[str, ...]
    blind: bool
    jury_alias: bool
    show_alias: bool
    windows: str
    # Staff only: the tasks whose points may still change, and whether a change needs a reason
    editable_task_ids: tuple[str, ...]
    points_reason_required: bool

    @property
    def key(self) -> str:
        digest = hashlib.sha256(repr(self).encode()).hexdigest()[:16]
        return f"{self.role}-{digest}"

    def has_view(self, view: str) -> bool:
        """Whether this audience has the view: overall, one of its stages or its tasks."""
        return view == OVERALL_VIEW or view in self.stage_ids or view in self.task_ids


@dataclass(frozen=True)
class PageRequest:
    """One page of one view; ``viewer_id`` names the competitor whose own row it carries."""

    view: str
    page: int
    per_page: int
    viewer_id: str | None

    def etag(self, version: int, audience: Audience) -> str:
        parts = (version, audience.key, self.view, self.page, self.per_page, self.viewer_id or "")
        return "-".join(str(part) for part in parts)


def _role_class(role: str) -> str:
    return role if role in ("admin", "jury") else "competitor"


def leaderboard_audience(
    viewer_role: str, challenge: Challenge, now: datetime | None = None
) -> Audience:
    """The audience of one viewer, built only from the visibility rules."""
    now = now or utcnow()
    role = _role_class(viewer_role)
    tasks = Task.query.filter_by(challenge_id=challenge.id).order_by(Task.id.asc()).all()
    stage_list: list[Stage] = list(challenge.stages)
    stages = {s.id: s for s in stage_list}
    if role == "competitor":
        visible = {t.id for t in competitor_visible_tasks(challenge, now)}
        tasks = [t for t in tasks if t.id in visible]

    def stage_of(task: Task) -> Stage | None:
        return stages.get(task.stage_id) if task.stage_id else None

    windows = {"": window_state(challenge, None, now).to_dict(role)}
    windows.update({str(t.id): task_window(t, challenge, now).to_dict(role) for t in tasks})
    staff = role != "competitor"
    if staff:
        points = tuple(str(t.id) for t in tasks)
    else:
        windows[""] = attach_windows({}, challenge, role, now)["window"]
        points = tuple(str(t.id) for t in tasks if private_scores_revealed(challenge, stage_of(t)))
    return Audience(
        role=role,
        task_ids=tuple(str(t.id) for t in tasks),
        stage_ids=tuple(str(s.id) for s in stage_list),
        private_task_ids=tuple(
            str(t.id) for t in tasks if can_view_private_scores(role, challenge, stage_of(t))
        ),
        points_task_ids=points,
        by_points=ranked_by_points(role, challenge),
        points_stage_ids=tuple(
            str(s.id) for s in stage_list if ranked_by_points(role, challenge, s)
        ),
        blind=is_blind(challenge),
        jury_alias=role == "jury" and jury_sees_alias(challenge, now),
        show_alias=shows_alias(role, challenge, now),
        windows=json.dumps(windows, sort_keys=True),
        editable_task_ids=tuple(
            str(t.id) for t in tasks if staff and points_editable(challenge, stage_of(t))
        ),
        points_reason_required=staff and points_reason_required(challenge),
    )


def _board_key(challenge_id: Any, version: int, audience: Audience) -> str:
    return f"leaderboard:{challenge_id}:{version}:{audience.key}"


Fetch = Callable[[list[str]], list[bytes | None]]


def _redis_fetch(key: str) -> Fetch:
    """Read fields of a stored board; every field reads as missing while Redis is down."""

    def fetch(fields: list[str]) -> list[bytes | None]:
        r = get_redis_client()
        if r is None or not fields:
            return [None] * len(fields)
        try:
            return list(r.hmget(key, fields))
        except Exception:
            logger.exception("Cache get error for %s", key)
            return [None] * len(fields)

    return fetch


def _store_board(key: str, board: dict[str, bytes]) -> None:
    """Store a board in one transaction, so a reader finds all of it or none of it."""
    r = get_redis_client()
    if r is None:
        return
    try:
        with r.pipeline(transaction=True) as pipe:
            pipe.hset(key, mapping=board)  # type: ignore[arg-type]
            pipe.expire(key, BOARD_SECONDS)
            pipe.execute()
    except Exception:
        logger.exception("Cache set error for %s", key)


def _view_rank(entry: dict[str, Any], view: str) -> int | None:
    """A row's rank in a view; stage and task ids never collide."""
    if view == OVERALL_VIEW:
        return entry.get("rank")
    stage_rank = (entry.get("stage_ranks") or {}).get(view)
    return (entry.get("task_ranks") or {}).get(view, stage_rank)


def _cut_page(fetch: Fetch, request: PageRequest) -> bytes | None:
    """One page of a board as JSON, joined from stored bytes; None when it is not stored."""
    names = ["head", f"v:{request.view}"]
    if request.viewer_id:
        names.append(f"u:{request.viewer_id}")
    head, view, *own = fetch(names)
    if head is None or view is None:
        return None
    meta = json.loads(view)
    order: list[int] = meta.pop("order")
    start = (request.page - 1) * request.per_page
    indices = order[start : start + request.per_page]
    own_index = [int(own[0])] if own and own[0] is not None else []
    stored = fetch([f"r:{i}" for i in indices + own_index])
    if None in stored:
        return None
    rows = cast(list[bytes], stored)
    tail = {
        **meta,
        "total": len(order),
        "page": request.page,
        "pages": math.ceil(len(order) / request.per_page),
        "per_page": request.per_page,
    }
    body = [head[:-1], b",", json.dumps(tail)[1:-1].encode()]
    body += [b',"items":[', b",".join(rows[: len(indices)]), b"]"]
    if own_index:
        # The only per-student part, joined here and never stored in the shared board
        own_page = order.index(own_index[0]) // request.per_page + 1
        rank = _view_rank(json.loads(rows[-1]), request.view)
        body += [b',"own_row":{"entry":', rows[-1]]
        body.append(f',"rank":{json.dumps(rank)},"page":{own_page}}}'.encode())
    body.append(b"}")
    return b"".join(body)


def leaderboard_page(
    challenge: Challenge, version: int, audience: Audience, request: PageRequest
) -> bytes:
    """One page cut from the audience's board, which is built once per version (single flight)."""
    key = _board_key(challenge.id, version, audience)
    fetch = _redis_fetch(key)
    body = _cut_page(fetch, request)
    if body is not None:
        return body
    with cache_lock(f"lock:{key}", ttl=_REBUILD_LOCK_SECONDS) as got_lock:
        if not got_lock:
            # Another process builds it; past the wait this one builds too (fail open)
            deadline = time.monotonic() + _BOARD_WAIT_SECONDS
            while time.monotonic() < deadline:
                time.sleep(_BOARD_POLL_SECONDS)
                body = _cut_page(fetch, request)
                if body is not None:
                    return body
        else:
            # The previous holder may have stored it between the miss and the lock
            body = _cut_page(fetch, request)
            if body is not None:
                return body
        board = build_board(challenge, version, audience)
        _store_board(key, board)
    body = _cut_page(lambda names: [board.get(name) for name in names], request)
    if body is None:
        raise RuntimeError(f"The built leaderboard board {key} lacks the view {request.view!r}")
    return body


def _task_score(entry: dict[str, Any], tid: str) -> float | None:
    """A row's public score on one task; None without a scored run."""
    score = entry.get("task_scores", {}).get(tid, {}).get("public_score")
    return None if score is None else float(score)


def _task_points(entry: dict[str, Any], tid: str) -> float:
    """The manual points a row's user holds on one task."""
    manual_points = (entry.get("user") or {}).get("manual_points") or {}
    return float(manual_points.get(tid) or 0)


def _view_sums(entry: dict[str, Any], tids: list[str]) -> dict[str, Any]:
    """A row's summed public and private scores and points over a view's tasks."""
    task_scores = entry.get("task_scores", {})
    private = [
        float(score)
        for score in ((task_scores.get(tid) or {}).get("private_score") for tid in tids)
        if score is not None
    ]
    public = [s for s in (_task_score(entry, tid) for tid in tids) if s is not None]
    return {
        "public_score": sum(public) if public else None,
        "private_score": sum(private) if private else None,
        "total_points": round(sum(_task_points(entry, tid) for tid in tids), 2),
    }


def _view_ranking(
    entries: list[dict[str, Any]], tids: list[str], by_points: bool
) -> list[dict[str, Any]]:
    """The competitor rows of a stage or task view in ranking order, with their ranks and sums:
    the one ranking key on the view's summed public scores, else its points."""
    rows: list[dict[str, Any]] = []
    for index, entry in enumerate(entries):
        if entry.get("is_baseline_entry"):
            continue
        sums = _view_sums(entry, tids)
        rows.append(
            {
                **sums,
                "index": index,
                "user": entry.get("user"),
                "has_submitted": sums["public_score"] is not None,
            }
        )
    rows.sort(key=lambda row: ranking_key(row, by_points, _shown_name(entries[row["index"]])))
    assign_overall_ranks(rows, by_points)
    return rows


def _compute_task_ranks(
    entries: list[dict[str, Any]], task_ids: list[str], by_points: bool
) -> dict[str, list[int]]:
    """Rank each task tab and return its row order, with the Baseline row where its score
    falls. Stored scores are higher-is-better."""
    baselines = [(i, e) for i, e in enumerate(entries) if e.get("is_baseline_entry")]
    orders: dict[str, list[int]] = {}
    for tid in task_ids:
        ranking = _view_ranking(entries, [tid], by_points)
        for row in ranking:
            entries[row["index"]].setdefault("task_ranks", {})[tid] = row["rank"]
        order = [row["index"] for row in ranking]
        for index, baseline in baselines:
            baseline["task_ranks"] = {**baseline.get("task_ranks", {}), tid: None}
            baseline_score = _task_score(baseline, tid)
            # Points and scores do not compare, so a tab ranked by points has no Baseline row
            if by_points or baseline_score is None:
                continue
            # A competitor tied with the baseline is listed before it
            rows_before = sum(
                1
                for row in ranking
                if row["public_score"] is not None and row["public_score"] >= baseline_score
            )
            order.insert(rows_before, index)
        orders[tid] = order
    return orders


def _compute_stage_ranks(
    entries: list[dict[str, Any]],
    tasks: list[Task],
    stage_ids: tuple[str, ...],
    points_stage_ids: tuple[str, ...],
) -> dict[str, list[int]]:
    """Rank each stage tab on its own points, else its summed public scores, and return its
    row order."""
    stage_tasks: dict[str, list[str]] = {}
    for t in tasks:
        if t.stage_id:
            stage_tasks.setdefault(str(t.stage_id), []).append(str(t.id))
    orders: dict[str, list[int]] = {}
    for sid in stage_ids:
        ranking = _view_ranking(entries, stage_tasks.get(sid, []), sid in points_stage_ids)
        for row in ranking:
            entry = entries[row["index"]]
            entry.setdefault("stage_ranks", {})[sid] = row["rank"]
            entry.setdefault("stage_scores", {})[sid] = {
                key: row[key] for key in ("public_score", "private_score", "total_points")
            }
        for entry in entries:
            if entry.get("is_baseline_entry"):
                entry.setdefault("stage_ranks", {})[sid] = None
        orders[sid] = [row["index"] for row in ranking]
    return orders


_COMPETITOR_USER_FIELDS = ("id", "alias_id", "is_anonymous")
_NAME_FIELDS = ("name", "surname")


def _project_user(
    user: dict[str, Any], audience: Audience, challenge: Challenge, points: dict[str, Any]
) -> dict[str, Any]:
    """The part of a competitor's record this audience may see; never one student's own view."""
    if audience.role == "admin":
        return {**user, "manual_points": points}
    if audience.role == "jury":
        if audience.jury_alias:
            return {
                "alias_id": user.get("alias_id"),
                "is_anonymous": bool(user.get("is_anonymous")),
                "role": user.get("role"),
                "challenge_id": user.get("challenge_id"),
                "manual_points": points,
            }
        projected = {**user, "manual_points": points}
        if not audience.show_alias:
            projected["alias_id"] = None
        return projected
    view = {field: user.get(field) for field in _COMPETITOR_USER_FIELDS}
    view["is_anonymous"] = bool(view["is_anonymous"])
    if identity_view("competitor", None, view, challenge) == NAMES:
        view.update({field: user.get(field) for field in _NAME_FIELDS})
    view["manual_points"] = points
    return view


def _audience_rows(
    raw: list[dict[str, Any]], audience: Audience, challenge: Challenge
) -> list[dict[str, Any]]:
    """The raw rows re-summed over the audience's tasks, with what it may not see removed."""
    task_ids = list(audience.task_ids)
    private = set(audience.private_task_ids)
    shown_points = set(audience.points_task_ids)
    rows = []
    for entry in raw:
        is_baseline = bool(entry.get("is_baseline_entry"))
        user = entry.get("user") or {}
        manual_points = safe_json_loads(user.get("manual_points"), {}) or {}
        scores: dict[str, Any] = {}
        public: list[float] = []
        hidden: list[float] = []
        for tid in task_ids:
            score = dict(entry.get("task_scores", {}).get(tid) or {})
            if tid not in private:
                score["private_score"] = None
            if score.get("public_score") is not None:
                public.append(score["public_score"])
            if score.get("private_score") is not None:
                hidden.append(score["private_score"])
            scores[tid] = score
        if is_baseline and not public:
            # A baseline for a task this audience cannot see has nothing to show
            continue
        points = {
            tid: manual_points[tid]
            for tid in task_ids
            if tid in shown_points and tid in manual_points
        }
        row = {
            **entry,
            "task_scores": scores,
            "public_score": sum(public) if public else None,
            "private_score": sum(hidden) if hidden else None,
            "total_points": round(sum(points.values()), 2),
            "has_submitted": bool(public),
            "user": None if is_baseline else _project_user(user, audience, challenge, points),
        }
        rows.append(row)
    return rows


def _metric(tasks: list[Task]) -> tuple[str, bool]:
    """The first task's metric name and whether it is normalised (lower is better)."""
    for task in tasks:
        cfg = safe_json_loads(task.metrics_config, {}) if task.metrics_config else {}
        keys = [k for k in cfg or {} if not k.startswith("_")]
        if keys:
            return keys[0].replace("_", " ").title(), is_metric_lower_better(keys[0])
    return "Score", False


def _ranked_rows(
    raw: list[dict[str, Any]], audience: Audience, challenge: Challenge
) -> list[dict[str, Any]]:
    """The audience's rows in ranking order, with their overall ranks."""
    rows = _audience_rows(raw, audience, challenge)
    rows.sort(key=lambda e: ranking_key(e, audience.by_points, _shown_name(e)))
    assign_overall_ranks(rows, by_points=audience.by_points)
    return rows


def _view_columns(rows: list[dict[str, Any]], view: str, audience: Audience) -> dict[str, bool]:
    """Whether a view shows private scores and points, across all its pages: a task view shows
    the points its audience may see, a summed view the points someone holds."""
    if view in audience.task_ids:
        scores = [row.get("task_scores", {}).get(view) or {} for row in rows]
        return {
            "has_private_scores": any(s.get("private_score") is not None for s in scores),
            "has_points": view in audience.points_task_ids,
        }
    sums = rows
    if view != OVERALL_VIEW:
        sums = [(row.get("stage_scores") or {}).get(view) or {} for row in rows]
    return {
        "has_private_scores": any(s.get("private_score") is not None for s in sums),
        "has_points": any((s.get("total_points") or 0) > 0 for s in sums),
    }


def build_board(challenge: Challenge, version: int, audience: Audience) -> dict[str, bytes]:
    """One audience's leaderboard as the fields of its Redis hash, each serialised once:
    ``head``, a row per ``r:<index>``, each view's order as ``v:<view>``, and for
    competitors the row index of each user as ``u:<user id>``."""
    raw = build_and_cache_leaderboard(challenge.id) or []
    all_tasks = Task.query.filter_by(challenge_id=challenge.id).order_by(Task.id.asc()).all()
    by_id = {str(t.id): t for t in all_tasks}
    tasks = [by_id[tid] for tid in audience.task_ids if tid in by_id]
    rows = _ranked_rows(raw, audience, challenge)
    competitors = [i for i, row in enumerate(rows) if not row.get("is_baseline_entry")]
    # Task tabs rank by points only once the points are shown to everyone
    task_orders = _compute_task_ranks(
        rows,
        list(audience.task_ids),
        bool(challenge.scores_finalized and challenge.reveal_results),
    )
    stage_orders = _compute_stage_ranks(rows, tasks, audience.stage_ids, audience.points_stage_ids)
    orders = {OVERALL_VIEW: competitors, **stage_orders, **task_orders}
    locks = task_locks(tasks, audience.role)
    environments = task_environments(tasks)
    staff = audience.role in STAFF_ROLES
    problems = problem_codes_by_task(tasks, environments) if staff else {}
    entry_model = (
        CompetitorLeaderboardEntry if audience.role == "competitor" else StaffLeaderboardEntry
    )
    metric_name, is_normalized = _metric(all_tasks)
    windows = json.loads(audience.windows)
    staff_fields: dict[str, Any] = {}
    if audience.role != "competitor":
        staff_fields = {
            "editable_task_ids": list(audience.editable_task_ids),
            "points_reason_required": audience.points_reason_required,
        }
    header = LeaderboardHeader(
        challenge_id=challenge.id,
        challenge_title=challenge.title,
        metric_name=metric_name,
        is_normalized=is_normalized,
        is_finalized=bool(challenge.scores_finalized),
        reveal_results=bool(challenge.reveal_results),
        version=version,
        window=windows[""],
        tasks=[
            TaskResponse.model_validate(
                {
                    **t.to_dict(
                        view_role=audience.role,
                        locks=locks[str(t.id)],
                        problems=problems.get(str(t.id)),
                        environments=environments,
                    ),
                    "window": windows[str(t.id)],
                }
            )
            for t in tasks
        ],
        participants=sum(1 for row in rows if not row.get("is_baseline_entry")),
        **staff_fields,
    )
    # Unset fields stay out, so a row carries only what its audience may see
    board = {"head": header.model_dump_json(exclude_unset=True).encode()}
    for i, row in enumerate(rows):
        entry = entry_model.model_validate(row)
        board[f"r:{i}"] = entry.model_dump_json(exclude_unset=True).encode()
    for view, order in orders.items():
        meta = {"order": order, **_view_columns(rows, view, audience)}
        board[f"v:{view}"] = json.dumps(meta, separators=(",", ":")).encode()
    if audience.role == "competitor":
        for i, row in enumerate(rows):
            user_id = (row.get("user") or {}).get("id")
            if user_id is not None and not row.get("is_baseline_entry"):
                board[f"u:{user_id}"] = str(i).encode()
    return board


# ── Official results ──


def build_official_ranking(
    challenge: Challenge, stage: Stage | None = None
) -> list[dict[str, Any]]:
    """The ranking by points, from the database rather than the cache, without names."""
    audience = leaderboard_audience("admin", challenge)
    task_ids = audience.task_ids
    if stage is not None:
        in_stage = {str(t.id) for t in Task.query.filter_by(stage_id=stage.id)}
        task_ids = tuple(tid for tid in task_ids if tid in in_stage)
    audience = replace(
        audience,
        task_ids=task_ids,
        private_task_ids=task_ids,
        points_task_ids=task_ids,
        by_points=True,
    )
    raw = _compute_leaderboard_entries(challenge.id) or []
    return [
        {
            "user_id": str(row["user"]["id"]),
            "rank": row["rank"],
            "total_points": row["total_points"],
            "public_score": row["public_score"],
            "private_score": row["private_score"],
            "tasks": {
                tid: {
                    "points": row["user"]["manual_points"].get(tid),
                    "public_score": row["task_scores"][tid].get("public_score"),
                    "private_score": row["task_scores"][tid].get("private_score"),
                }
                for tid in task_ids
            },
        }
        for row in _ranked_rows(raw, audience, challenge)
        if row.get("user") and not row.get("is_baseline_entry")
    ]


def record_result_snapshot(challenge: Challenge, stage: Stage | None, created_by: Any) -> None:
    """Append the official ranking to the session; the caller commits it with its change."""
    db.session.add(
        ResultSnapshot(
            challenge_id=challenge.id,
            stage_id=stage.id if stage is not None else None,
            created_by=created_by,
            ranked_by="points",
            payload=build_official_ranking(challenge, stage),
        )
    )


def latest_result_snapshot(challenge: Challenge) -> ResultSnapshot | None:
    """The competition's newest official ranking."""
    snapshot: ResultSnapshot | None = (
        ResultSnapshot.query.filter_by(challenge_id=challenge.id, stage_id=None)
        .order_by(ResultSnapshot.created_at.desc())
        .first()
    )
    return snapshot
