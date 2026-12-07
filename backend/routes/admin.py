"""Route handlers for the admin blueprint."""

from __future__ import annotations

import contextlib
import csv
import io
import json
import logging
import os
import re
import secrets
import stat
import string
import tempfile
import uuid
import zipfile
from collections.abc import Callable, Generator
from datetime import UTC, datetime
from functools import partial
from typing import Any, Literal, cast

from flask import Blueprint, request
from flask import Response as FlaskResponse
from spectree import Response
from sqlalchemy import case, or_
from sqlalchemy.orm import contains_eager
from werkzeug.security import generate_password_hash

from config import Config
from models import (
    AuditLog,
    Challenge,
    Submission,
    Task,
    User,
    db,
    decrypt_field,
    generate_pseudonym,
    random_suffix,
)
from schemas.admin import (
    CreateUserSchema,
    ImportCompetitorsForm,
    RegisterCompetitorSchema,
    UpdateUserSchema,
)
from schemas.responses import (
    AuditLinkListResponse,
    AvailableMetricsResponse,
    BackupListResponse,
    BackupStartResponse,
    BulkResetPasswordResponse,
    DeadLetterListResponse,
    ErrorResponse,
    ImportCompetitorsResponse,
    MessageResponse,
    PaginatedResponse,
    QueueItemResponse,
    RegisterUserResponse,
    ResetAccountItem,
    ResetPasswordResponse,
    UpdateUserResponse,
    UserResponse,
)
from services.audit_service import challenge_audit_conditions
from services.baseline_service import apply_baseline_outcome
from services.challenge_service import generate_scores_csv
from services.file_validation import validate_csv_content, validate_extension
from services.submission_status import (
    ACTIVE_STATUSES,
    COMPLETED,
    FAILED,
    INFRA_FAILURE,
    KILLED,
    RECEIVED,
    transition,
)
from utils.access import password_reset_refusal
from utils.audit import log_audit
from utils.auth_utils import (
    jury_access_required,
    jury_challenge_ids,
    jury_has_challenge_access,
    rate_limit,
    role_required,
)
from utils.cache_utils import get_coordination_client, invalidate_leaderboard_cache
from utils.competitor import check_duplicate_demographics, demographics_tuple
from utils.dates import to_tz_iso, utcnow
from utils.error_utils import err, format_size
from utils.files import path_under
from utils.identity import ALIAS, identity_view, jury_sees_alias, shows_alias
from utils.ipynb import cells_to_ipynb_json, wrap_raw_code_cells
from utils.pagination import extract_pagination, paginated_response
from utils.request_helpers import release_db_before_body
from utils.spec import api
from utils.sse import signal_stream, sse_response
from utils.sse_utils import (
    CHANNEL_BACKUPS,
    CHANNEL_QUEUE,
    clear_submission_logs,
    publish_queue_update,
    publish_submission_status,
)
from utils.streaming import attachment, stream_file_response, stream_open_handle_response
from utils.text import sanitize_filename_part, transliterate_bulgarian

logger = logging.getLogger(__name__)
# Competitor CSV imports are plain text; anything bigger is a mistake or an attack
MAX_COMPETITOR_CSV_BYTES = 50 * 1024 * 1024

admin_bp = Blueprint("admin", __name__)


@admin_bp.route("/metrics", methods=["GET"])
@role_required(["admin", "jury"])
@api.validate(
    tags=["Admin"], security=[{"cookieAuth": []}], resp=Response(HTTP_200=AvailableMetricsResponse)
)
def get_available_metrics() -> AvailableMetricsResponse:
    # Imported here so web workers never load pandas, numpy and sklearn at startup
    from services.evaluation import AVAILABLE_METRICS

    return AvailableMetricsResponse(root=AVAILABLE_METRICS)


def generate_unique_username(name: str, surname: str, role: str = "competitor") -> str:
    trans_name = transliterate_bulgarian(name)
    trans_surname = transliterate_bulgarian(surname)
    norm_name = re.sub(r"[^a-zA-Z0-9]", "", trans_name)
    norm_surname = re.sub(r"[^a-zA-Z0-9]", "", trans_surname)

    prefix = "jury" if role == "jury" else "comp"
    base = f"{prefix}_{norm_name[:3]}_{norm_surname[:3]}"
    if len(base) < len(prefix) + 4:
        base = f"{prefix}_user"

    return f"{base}_{random_suffix()}"


# Four random characters rarely collide, so a few rounds always find free values
NAME_ATTEMPTS = 5


def _unused_values(column: Any, generators: list[Callable[[], str]]) -> list[str]:
    """One value per generator that neither a row's *column* nor another value holds.

    One query per round, so a bulk import checks all its names at once.
    """
    values = [make() for make in generators]
    for _ in range(NAME_ATTEMPTS):
        taken = {v for (v,) in db.session.query(column).filter(column.in_(set(values)))}
        seen: set[str] = set()
        clashes = []
        for i, value in enumerate(values):
            if value in taken or value in seen:
                clashes.append(i)
            seen.add(value)
        if not clashes:
            return values
        for i in clashes:
            values[i] = generators[i]()
    raise RuntimeError(f"No unused {column.key} after {NAME_ATTEMPTS} attempts")


def generate_random_password(length: int = 12) -> str:
    chars = string.ascii_letters + string.digits + "!@#$%^&*"
    return "".join(secrets.choice(chars) for _ in range(length))


# ── ENDPOINTS ──
@admin_bp.route("/register-competitor", methods=["POST"])
@role_required(["admin", "jury"])
@jury_access_required
@rate_limit(max_requests=20, window_seconds=60)
@api.validate(
    json=RegisterCompetitorSchema,
    tags=["Admin"],
    security=[{"cookieAuth": []}],
    resp=Response(HTTP_201=RegisterUserResponse, HTTP_422=ErrorResponse),
)
def register_competitor(
    json: RegisterCompetitorSchema,
) -> tuple[RegisterUserResponse, int] | tuple[FlaskResponse, int]:
    name, surname, middle_name = json.name, json.surname, json.middle_name
    birth_date, grade, school, city = json.birth_date, json.grade, json.school, json.city
    challenge_id = json.challenge_id

    challenge = db.session.get(Challenge, challenge_id)
    if not challenge:
        return err("ERR_INVALID_CHALLENGE_ID", 400)

    if request.user["role"] == "jury" and not jury_has_challenge_access(
        request.user["user_id"], challenge_id
    ):
        return err("ERR_ACCESS_DENIED", 403)

    if challenge.is_started and request.user["role"] != "admin":
        return err("ERR_JURY_REGISTRATION_STARTED", 403)

    existing = User.query.filter_by(role="competitor", challenge_id=challenge_id).all()

    if check_duplicate_demographics(
        existing, name, middle_name, surname, birth_date, grade, school, city, decrypt_field
    ):
        return err("ERR_COMPETITOR_ALREADY_REGISTERED", 400)

    (username,) = _unused_values(User.username, [lambda: generate_unique_username(name, surname)])
    password = generate_random_password(12)

    user = User(
        username=username,
        password_hash=generate_password_hash(password, method="pbkdf2:sha256"),
        role="competitor",
        alias_id=_unused_values(User.alias_id, [generate_pseudonym])[0],
        challenge_id=challenge_id,
        email=json.email,
    )
    user.set_demographics(
        name,
        surname,
        grade,
        school,
        city,
        middle_name=middle_name,
        birth_date=birth_date,
    )
    db.session.add(user)
    db.session.commit()

    log_audit(
        request.user["user_id"],
        "create",
        "user",
        target_id=user.id,
        details={
            "username": username,
            "role": "competitor",
            "challenge_id": challenge_id,
        },
    )
    db.session.commit()

    invalidate_leaderboard_cache(challenge_id, roster_changed=True)

    return RegisterUserResponse(
        message="Competitor registered successfully.",
        generated_username=username,
        generated_password=password,
        user=user.to_dict(view_role=request.user["role"]),
    ), 201


@admin_bp.route("/users", methods=["GET"])
@role_required(["admin", "jury"])
@api.validate(
    resp=Response(
        HTTP_200=PaginatedResponse[UserResponse], HTTP_403=ErrorResponse, HTTP_422=ErrorResponse
    ),
    tags=["Admin"],
    security=[{"cookieAuth": []}],
)
def get_users() -> dict[str, Any] | tuple[FlaskResponse, int]:
    page, per_page = extract_pagination(request, default_per_page=10, max_per_page=100)
    role_filter = request.args.get("role")
    challenge_id_filter = request.args.get("challenge_id")
    search_term = request.args.get("search")

    query = User.query
    requester_role = request.user["role"]
    requester_id = request.user["user_id"]

    # Preload all challenges once so to_dict() never issues a per-row
    # challenge lookup (avoids N+1 queries on the user listing)
    challenge_cache: dict[Any, Any] = {c.id: c for c in Challenge.query.all()}
    assigned_ids: list[Any] = []

    def _row(u: User) -> dict[str, Any]:
        row = u.to_dict(view_role=requester_role, challenge_cache=challenge_cache)
        # The list tells the UI which reset buttons to offer, by the route's own rule
        row["can_reset_password"] = (
            password_reset_refusal(
                request.user, u, challenge_cache.get(u.challenge_id), assigned_ids
            )
            is None
        )
        return row

    if requester_role == "jury":
        if challenge_id_filter is not None and not jury_has_challenge_access(
            requester_id, challenge_id_filter
        ):
            return err("ERR_ACCESS_DENIED", 403)
        assigned_ids = list(jury_challenge_ids(requester_id))
        query = query.filter(User.role == "competitor", User.challenge_id.in_(assigned_ids))
        if challenge_id_filter is not None:
            query = query.filter(User.challenge_id == challenge_id_filter)
    else:
        if role_filter:
            query = query.filter_by(role=role_filter)
        if challenge_id_filter is not None:
            query = query.filter_by(challenge_id=challenge_id_filter)

    # One fixed order by what the viewer is shown: the alias where the jury judges by alias,
    # else the username; an unordered page could pair a row before and after the start
    alias_ids = [
        cid
        for cid, challenge in challenge_cache.items()
        if requester_role == "jury" and jury_sees_alias(challenge)
    ]
    shown = User.username
    if alias_ids:
        shown = case((User.challenge_id.in_(alias_ids), User.alias_id), else_=User.username)
    query = query.order_by(shown)

    if not search_term:
        pagination = query.paginate(page=page, per_page=per_page, error_out=False)
        return paginated_response(
            [_row(u) for u in pagination.items],
            pagination.total,
            pagination.page,
            pagination.pages,
        )

    # Reduce result set via DB query before decrypting
    term = search_term.lower()
    user_role = request.user["role"]
    # Filter by searchable non-encrypted fields first
    filtered_query = query.filter(
        (User.username.ilike(f"%{search_term}%"))
        | (User.alias_id.ilike(f"%{search_term}%"))
        | (User.email.ilike(f"%{search_term}%"))
    )
    candidates = filtered_query.limit(Config.USER_SEARCH_LIMIT).all()
    # If no matches in searchable fields, fall back to full scan for encrypted field matches
    if not candidates:
        candidates = query.limit(Config.USER_SEARCH_LIMIT).all()

    filtered_items = []
    for u in candidates:
        challenge = challenge_cache.get(u.challenge_id) if u.challenge_id else None
        # Search only by what this viewer is shown, so a hit never links alias and name
        alias_match = shows_alias(user_role, challenge) and term in (u.alias_id or "").lower()
        if identity_view(user_role, requester_id, u, challenge) == ALIAS:
            match = alias_match
        else:
            dec_name = decrypt_field(u.name) or ""
            dec_surname = decrypt_field(u.surname) or ""
            full_name = f"{dec_name} {dec_surname}".lower()
            dec_school = decrypt_field(u.school) or ""
            dec_city = decrypt_field(u.city) or ""

            match = (
                alias_match
                or term in (u.username or "").lower()
                or term in (u.email or "").lower()
                or term in dec_name.lower()
                or term in dec_surname.lower()
                or term in full_name
                or term in dec_school.lower()
                or term in dec_city.lower()
            )

        if match:
            filtered_items.append(u)

    total = len(filtered_items)
    start = (page - 1) * per_page
    end = start + per_page
    paginated_items = filtered_items[start:end]

    return paginated_response(
        [_row(u) for u in paginated_items],
        total,
        page,
        (total + per_page - 1) // per_page if total > 0 else 1,
    )


@admin_bp.route("/users/<uuid:user_id>", methods=["DELETE"])
@role_required(["admin"])
@api.validate(
    tags=["Admin"],
    security=[{"cookieAuth": []}],
    resp=Response(HTTP_200=MessageResponse, HTTP_422=ErrorResponse),
)
def delete_user(user_id: Any) -> MessageResponse | tuple[FlaskResponse, int]:
    if str(request.user["user_id"]) == str(user_id):
        return err("ERR_CANNOT_DELETE_SELF", 400)

    user = db.session.get(User, user_id)
    if not user:
        return err("ERR_USER_NOT_FOUND", 404)
    # The only admin account is never deleted, so the platform always keeps one
    if user.role == "admin":
        return err("ERR_CANNOT_DELETE_SELF", 400)

    log_audit(
        request.user["user_id"],
        "delete",
        "user",
        target_id=user.id,
        details={"username": user.username, "role": user.role},
    )

    # ORM delete per submission — triggers after_delete event for file cleanup
    subs = Submission.query.filter_by(user_id=user_id).all()
    for s in subs:
        db.session.delete(s)
    db.session.delete(user)
    db.session.commit()

    if user.challenge_id:
        from utils.cache_utils import invalidate_leaderboard_cache

        invalidate_leaderboard_cache(user.challenge_id, roster_changed=True)

    return MessageResponse(message=f"User {user.username} has been deleted successfully.")


def _known_challenge_ids(raw: list[str] | None) -> tuple[list[str], bool]:
    """A jury's distinct competition ids, and whether any of them names no competition."""
    wanted: dict[str, uuid.UUID] = {}
    for value in raw or []:
        if not value:
            continue
        try:
            parsed = uuid.UUID(str(value))
        except ValueError:
            return [], True
        wanted.setdefault(str(parsed), parsed)
    if not wanted:
        return [], False
    rows = db.session.query(Challenge.id).filter(Challenge.id.in_(list(wanted.values()))).all()
    found = {str(row[0]) for row in rows}
    return [cid for cid in wanted if cid in found], len(found) < len(wanted)


def _jury_left_without_competition(
    user: User, json: UpdateUserSchema, jury_ids: list[str] | None
) -> bool:
    """Whether the update leaves a jury account with no competition to judge."""
    from models import JuryChallenge

    role = json.role if json.role is not None else user.role
    if role != "jury":
        return False
    if jury_ids is not None:
        return not jury_ids
    return JuryChallenge.query.filter_by(jury_id=user.id).first() is None


@admin_bp.route("/register-user", methods=["POST"])
@role_required(["admin", "jury"])
@jury_access_required
@rate_limit(max_requests=20, window_seconds=60)
@api.validate(
    json=CreateUserSchema,
    tags=["Admin"],
    security=[{"cookieAuth": []}],
    resp=Response(HTTP_201=RegisterUserResponse, HTTP_422=ErrorResponse),
)
def register_user(
    json: CreateUserSchema,
) -> tuple[RegisterUserResponse, int] | tuple[FlaskResponse, int]:
    username, email, password = json.username, json.email, json.password
    name, surname, middle_name = json.name, json.surname, json.middle_name
    birth_date, grade, school, city = json.birth_date, json.grade, json.school, json.city
    role, challenge_id = json.role, json.challenge_id

    if request.user["role"] == "jury":
        if role != "competitor":
            return err("ERR_JURY_ONLY_COMPETITOR", 403)
        if not challenge_id or not jury_has_challenge_access(request.user["user_id"], challenge_id):
            return err("ERR_ACCESS_DENIED", 403)

    if role == "admin":
        return err("ERR_ADMIN_CLI_ONLY", 403)

    jury_ids: list[str] = []
    if role == "jury":
        jury_ids, unknown = _known_challenge_ids(json.jury_challenges)
        if unknown:
            return err("ERR_INVALID_CHALLENGE_ID", 400, field="jury_challenges")
        if not jury_ids:
            return err("ERR_JURY_COMPETITION_REQUIRED", 422, field="jury_challenges")

    if role == "competitor":
        if not middle_name or not birth_date or not grade or not school or not city:
            return err("ERR_MISSING_DEMOGRAPHICS", 400)
        if not challenge_id:
            return err("ERR_CHALLENGE_ID_REQUIRED", 400)
        challenge = db.session.get(Challenge, challenge_id)
        if not challenge:
            return err("ERR_INVALID_CHALLENGE_ID", 400)

        existing = User.query.filter_by(role="competitor", challenge_id=challenge_id).all()

        if check_duplicate_demographics(
            existing, name, middle_name, surname, birth_date, grade, school, city, decrypt_field
        ):
            return err("ERR_COMPETITOR_ALREADY_REGISTERED", 400)
        if challenge.is_started and request.user["role"] != "admin":
            return err("ERR_JURY_REGISTRATION_STARTED", 403)

    if not password:
        password = generate_random_password(12)

    if role in ["competitor", "jury"] and not username:
        (username,) = _unused_values(
            User.username, [lambda: generate_unique_username(name, surname, role=role)]
        )

    if not username:
        return err("ERR_USERNAME_REQUIRED", 400)

    if User.query.filter_by(username=username).first():
        return err("ERR_USERNAME_TAKEN", 400)

    is_anon = json.is_anonymous

    user = User(
        username=username,
        email=email,
        password_hash=generate_password_hash(password, method="pbkdf2:sha256"),
        role=role,
        alias_id=_unused_values(User.alias_id, [generate_pseudonym])[0],
        challenge_id=challenge_id if role == "competitor" else None,
        is_anonymous=is_anon,
    )
    user.set_demographics(
        name,
        surname,
        grade,
        school,
        city,
        middle_name=middle_name,
        birth_date=birth_date,
    )
    db.session.add(user)
    db.session.commit()

    if role == "jury" and jury_ids:
        from models import JuryChallenge

        # An id already assigned must not break the unique pair
        for ch_id in jury_ids:
            if db.session.get(JuryChallenge, (user.id, ch_id)) is None:
                db.session.add(JuryChallenge(jury_id=user.id, challenge_id=ch_id))
        db.session.commit()

    log_audit(
        request.user["user_id"],
        "create",
        "user",
        target_id=user.id,
        details={
            "username": username,
            "role": role,
            "challenge_id": challenge_id if role == "competitor" else None,
        },
    )
    db.session.commit()

    if role == "competitor":
        invalidate_leaderboard_cache(challenge_id, roster_changed=True)

    return RegisterUserResponse(
        message=f"{role.capitalize()} registered successfully.",
        generated_username=username,
        generated_password=password,
        user=user.to_dict(view_role=request.user["role"]),
    ), 201


@admin_bp.route("/import-competitors-csv", methods=["POST"])
@role_required(["admin", "jury"])
@rate_limit(max_requests=10, window_seconds=60)
@release_db_before_body
@api.validate(
    form=ImportCompetitorsForm,
    tags=["Admin"],
    security=[{"cookieAuth": []}],
    resp=Response(HTTP_201=ImportCompetitorsResponse, HTTP_422=ErrorResponse),
)
def import_competitors_csv(
    form: ImportCompetitorsForm,
) -> tuple[ImportCompetitorsResponse, int] | tuple[FlaskResponse, int]:
    """Bulk import competitors from a CSV file.

    Multipart form fields: ``file`` (CSV, required — validated manually for
    extension, size, and content) and ``challenge_id`` (optional — also
    accepted as a query parameter). spectree passes ``form=None`` for
    bodiless requests while the annotation still has to be the model (it
    drives the OpenAPI schema), hence the runtime guard below.
    """
    form_opt = cast(ImportCompetitorsForm | None, form)
    challenge_id = (form_opt.challenge_id if form_opt is not None else None) or request.args.get(
        "challenge_id"
    )
    if not challenge_id:
        return err("ERR_CHALLENGE_ID_REQUIRED", 400)

    challenge = db.session.get(Challenge, challenge_id)
    if not challenge:
        return err("ERR_INVALID_CHALLENGE_ID", 400)

    if request.user["role"] == "jury" and not jury_has_challenge_access(
        request.user["user_id"], challenge_id
    ):
        return err("ERR_ACCESS_DENIED", 403)

    # Check if the competition has started
    if challenge.is_started and request.user["role"] != "admin":
        return err("ERR_JURY_REGISTRATION_STARTED", 403)

    if "file" not in request.files:
        return err("ERR_FILE_REQUIRED", 400)
    file = request.files["file"]

    valid_ext, ext_err = validate_extension(file.filename, {".csv"})
    if not valid_ext:
        return err("ERR_FILE_INVALID", 400, message=ext_err)

    csv_limit = MAX_COMPETITOR_CSV_BYTES
    csv_too_large = f"The CSV file exceeds the {format_size(csv_limit)} limit."
    if file.content_length and file.content_length > csv_limit:
        return err("ERR_FILE_TOO_LARGE", 413, message=csv_too_large, limit=format_size(csv_limit))

    raw = file.read(csv_limit + 1)
    if len(raw) > csv_limit:
        return err("ERR_FILE_TOO_LARGE", 413, message=csv_too_large, limit=format_size(csv_limit))
    valid_content, content_err, _ = validate_csv_content(raw)
    if not valid_content:
        return err("ERR_CSV_PARSE_FAILED", 400, message=content_err)

    try:
        stream = io.StringIO(raw.decode("UTF8"), newline=None)
        csv_reader = csv.DictReader(stream)

        # Standardize headers to handle synonyms and casing
        normalized_headers = []
        header_mapping = {}
        for f in csv_reader.fieldnames:
            normalized = f.strip().lower().replace(" ", "_")
            if normalized in ("middle_name", "middle name", "patronymic"):
                normalized = "middle_name"
            elif normalized in (
                "birth_date",
                "birth date",
                "date_of_birth",
                "date of birth",
                "birthday",
                "birth_day",
            ):
                normalized = "birth_date"
            header_mapping[f] = normalized
            normalized_headers.append(normalized)

        required = [
            "name",
            "surname",
            "middle_name",
            "birth_date",
            "grade",
            "school",
            "city",
        ]
        for r in required:
            if r not in normalized_headers:
                readable_name = r.replace("_", " ")
                return err(
                    "ERR_CSV_MISSING_COLUMN",
                    400,
                    message=f"CSV missing required column: '{readable_name}'",
                )

        # Fetch existing competitors in this challenge to prevent duplicate rows
        existing_competitors = User.query.filter_by(
            role="competitor", challenge_id=challenge_id
        ).all()

        seen_demographics = set()
        for c in existing_competitors:
            seen_demographics.add(demographics_tuple(c, decrypt_field=decrypt_field))

        rows: list[dict[str, Any]] = []
        for row in csv_reader:
            # Map row keys to normalized keys
            mapped_row = {header_mapping[k]: v for k, v in row.items() if k in header_mapping}
            name = mapped_row.get("name", "").strip()
            surname = mapped_row.get("surname", "").strip()
            middle_name = mapped_row.get("middle_name", "").strip()
            birth_date = mapped_row.get("birth_date", "").strip()
            email = mapped_row.get("email", "").strip() or None
            grade = mapped_row.get("grade", "").strip()
            school = mapped_row.get("school", "").strip()
            city = mapped_row.get("city", "").strip()

            if (
                not name
                or not surname
                or not middle_name
                or not birth_date
                or not grade
                or not school
                or not city
            ):
                continue

            # Check duplicate demographics
            demo_tuple = demographics_tuple(
                {
                    "name": name,
                    "middle_name": middle_name,
                    "surname": surname,
                    "birth_date": birth_date,
                    "grade": grade,
                    "school": school,
                    "city": city,
                }
            )
            if demo_tuple in seen_demographics:
                continue
            seen_demographics.add(demo_tuple)

            # Anonymity preference: accepts column names
            # 'anonymous' or 'is_anonymous'. Can be 1 or 0, default is 0.

            is_anon_val = mapped_row.get("anonymous")
            if is_anon_val is None:
                is_anon_val = mapped_row.get("is_anonymous")

            is_anon = False
            if is_anon_val is not None:
                is_anon_clean = is_anon_val.strip().lower()
                if is_anon_clean in ("1", "true", "yes"):
                    is_anon = True

            rows.append(
                {
                    "name": name,
                    "middle_name": middle_name,
                    "surname": surname,
                    "birth_date": birth_date,
                    "email": email,
                    "grade": grade,
                    "school": school,
                    "city": city,
                    "is_anonymous": is_anon,
                }
            )

        usernames = _unused_values(
            User.username,
            [partial(generate_unique_username, row["name"], row["surname"]) for row in rows],
        )
        aliases = _unused_values(User.alias_id, [generate_pseudonym] * len(rows))
        imported = []
        for row, username, alias_id in zip(rows, usernames, aliases, strict=True):
            password = generate_random_password(12)
            user = User(
                username=username,
                password_hash=generate_password_hash(password, method="pbkdf2:sha256"),
                role="competitor",
                alias_id=alias_id,
                challenge_id=challenge_id,
                is_anonymous=row["is_anonymous"],
                email=row["email"],
            )
            user.set_demographics(
                row["name"],
                row["surname"],
                row["grade"],
                row["school"],
                row["city"],
                middle_name=row["middle_name"],
                birth_date=row["birth_date"],
            )
            db.session.add(user)
            db.session.flush()
            imported.append(
                {
                    **row,
                    "id": str(user.id),
                    "role": "competitor",
                    "generated_username": username,
                    "generated_password": password,
                    "alias_id": alias_id,
                }
            )

        db.session.commit()

        log_audit(
            request.user["user_id"],
            "import_competitors",
            "user",
            details={"challenge_id": challenge_id, "count": len(imported)},
        )
        db.session.commit()

        invalidate_leaderboard_cache(challenge_id, roster_changed=True)
        return ImportCompetitorsResponse(
            message=f"Successfully imported {len(imported)} competitors.",
            competitors=imported,
        ), 201

    except Exception:
        db.session.rollback()
        logger.exception("Competitor CSV import failed for challenge %s", challenge_id)
        return err("ERR_CSV_PARSE_FAILED", 400)


BACKUPS_DIR = Config.BACKUPS_DIR


def _resolve_backup(filename: str) -> tuple[str, str] | None | Literal[False]:
    """The listed name and path of the backup *filename*; None if refused, False if missing.

    The name comes from the folder's listing, so no request text reaches the path or headers.
    """
    if os.path.basename(filename) != filename or not filename.endswith(".tar.gz"):
        return None
    listed = os.listdir(BACKUPS_DIR) if os.path.isdir(BACKUPS_DIR) else []
    name = next((entry for entry in listed if entry == filename), None)
    if name is None:
        return False
    path = path_under(BACKUPS_DIR, name)
    if os.path.islink(path):
        return None
    return (name, path) if os.path.isfile(path) else False


def _list_backup_files(directory: str) -> list[dict[str, Any]]:
    """List the backups newest first by modification time, filename breaking ties.

    Sorting by name alone put every ``auto_db_*`` above every ``auto_2026...`` backup.
    """
    if not os.path.isdir(directory):
        return []
    entries: list[tuple[float, str, os.stat_result]] = []
    for f in os.listdir(directory):
        if not f.endswith(".tar.gz"):
            continue
        try:
            st = os.stat(os.path.join(directory, f))
        except FileNotFoundError:
            # Rotated away between the listing and the stat
            continue
        entries.append((st.st_mtime, f, st))
    entries.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)

    files = []
    for _mtime, f, st in entries:
        ftype = "manual"
        if f.startswith("auto_"):
            ftype = "auto"
        files.append(
            {
                "filename": f,
                "size_mb": (
                    round(st.st_size / (1024 * 1024), 2) if stat.S_ISREG(st.st_mode) else 0
                ),
                "created_at": datetime.fromtimestamp(st.st_ctime, UTC).isoformat(),
                "type": ftype,
            }
        )
    return files


@admin_bp.route("/backups", methods=["GET"])
@role_required(["admin"])
@api.validate(
    tags=["Admin"], security=[{"cookieAuth": []}], resp=Response(HTTP_200=BackupListResponse)
)
def list_backups() -> BackupListResponse:
    return BackupListResponse(backups=_list_backup_files(BACKUPS_DIR))


@admin_bp.route("/backups/force", methods=["POST"])
@role_required(["admin"])
@rate_limit(max_requests=5, window_seconds=60)
@api.validate(
    tags=["Admin"], security=[{"cookieAuth": []}], resp=Response(HTTP_202=BackupStartResponse)
)
def force_backup() -> BackupStartResponse | tuple[BackupStartResponse, int]:
    log_audit(request.user["user_id"], "create", "backup", details={"auto": False})
    db.session.commit()
    from tasks import run_backup

    task = run_backup.delay(auto=False)
    return BackupStartResponse(task_id=task.id, status="started"), 202


@admin_bp.route("/backups/live", methods=["GET"])
@role_required(["admin"])
@api.validate(resp=Response(HTTP_200=None), tags=["SSE Streaming"], security=[{"cookieAuth": []}])
def stream_backup_status() -> tuple[FlaskResponse, int, dict[str, str]]:
    """SSE endpoint: signal ``{"event": "update"}`` when a backup finishes."""
    return sse_response(signal_stream(CHANNEL_BACKUPS, request.user["user_id"]))


@admin_bp.route("/backups/<path:filename>/download", methods=["GET"])
@role_required(["admin"])
@rate_limit(max_requests=10, window_seconds=60)
@api.validate(
    resp=Response(HTTP_200=None, HTTP_403=ErrorResponse, HTTP_404=ErrorResponse),
    tags=["Admin"],
    security=[{"cookieAuth": []}],
)
def download_backup_file(
    filename: str,
) -> tuple[Generator[bytes, None, None], int, dict[str, str]] | tuple[FlaskResponse, int]:
    backup = _resolve_backup(filename)
    if backup is None:
        return err("ERR_INVALID_PATH", 403)
    if backup is False:
        return err("ERR_NOT_FOUND", 404)
    name, path = backup
    # Stream from disk — backups can be multi-GB and must not be buffered in RAM
    return stream_file_response(path, "application/gzip", name)


@admin_bp.route("/backups/<path:filename>", methods=["DELETE"])
@role_required(["admin"])
@api.validate(
    tags=["Admin"],
    security=[{"cookieAuth": []}],
    resp=Response(HTTP_200=MessageResponse, HTTP_422=ErrorResponse),
)
def delete_backup_file(filename: str) -> MessageResponse | tuple[FlaskResponse, int]:
    if filename.startswith("auto_"):
        return err("ERR_NO_AUTO_BACKUP_DELETE", 403)
    backup = _resolve_backup(filename)
    if backup is None:
        return err("ERR_INVALID_PATH", 403)
    if backup is False:
        return err("ERR_NOT_FOUND", 404)
    name, path = backup
    os.remove(path)
    log_audit(request.user["user_id"], "delete", "backup", details={"filename": name})
    db.session.commit()
    return MessageResponse(message="Deleted.")


@admin_bp.route("/audit-logs", methods=["GET"])
@role_required(["admin"])
@api.validate(
    tags=["Admin"],
    security=[{"cookieAuth": []}],
    resp=Response(HTTP_200=AuditLinkListResponse, HTTP_422=ErrorResponse),
)
def get_audit_logs() -> AuditLinkListResponse | tuple[FlaskResponse, int]:
    page, per_page = extract_pagination(request, default_per_page=15, max_per_page=100)
    challenge_id = request.args.get("challenge_id")
    action_type = request.args.get("action_type")
    query = AuditLog.query

    if challenge_id:
        challenge = db.get_or_404(Challenge, challenge_id)
        conditions = challenge_audit_conditions(challenge)
        query = query.filter(or_(*conditions))

    if action_type:
        query = query.filter(AuditLog.action_type == action_type)

    paginated = query.order_by(AuditLog.timestamp.desc()).paginate(
        page=page, per_page=per_page, error_out=False
    )

    return AuditLinkListResponse(
        logs=[log.to_dict() for log in paginated.items],
        total=paginated.total,
        pages=paginated.pages,
        page=paginated.page,
        per_page=paginated.per_page,
    )


@admin_bp.route("/users/<uuid:user_id>", methods=["PUT"])
@role_required(["admin", "jury"])
@jury_access_required
@api.validate(
    json=UpdateUserSchema,
    tags=["Admin"],
    security=[{"cookieAuth": []}],
    resp=Response(HTTP_200=UpdateUserResponse, HTTP_422=ErrorResponse),
)
def update_user(
    user_id: Any, json: UpdateUserSchema
) -> UpdateUserResponse | tuple[FlaskResponse, int]:
    user = db.get_or_404(User, user_id)
    current_role = request.user["role"]
    old_challenge_id = user.challenge_id

    if current_role == "jury":
        if user.role in ("admin", "jury"):
            return err("ERR_JURY_CANNOT_EDIT_ADMIN", 403)

        # Jury must not be able to escalate itself (or others) to admin
        if json.role is not None or json.password or json.jury_challenges is not None:
            return err("ERR_JURY_CANNOT_CHANGE_ROLE_PASSWORD", 403)

        if user.challenge_id:
            challenge = db.session.get(Challenge, user.challenge_id)
            if challenge and challenge.is_started:
                return err("ERR_CANNOT_EDIT_STARTED", 403)

    jury_ids: list[str] | None = None
    if json.jury_challenges is not None:
        jury_ids, unknown = _known_challenge_ids(json.jury_challenges)
        if unknown:
            return err("ERR_INVALID_CHALLENGE_ID", 400, field="jury_challenges")
    if _jury_left_without_competition(user, json, jury_ids):
        return err("ERR_JURY_COMPETITION_REQUIRED", 422, field="jury_challenges")

    name = json.name
    surname = json.surname
    middle_name = json.middle_name
    birth_date = json.birth_date
    grade = json.grade
    school = json.school
    city = json.city
    email = json.email
    username = json.username
    challenge_id = json.challenge_id
    password = json.password
    is_anonymous = json.is_anonymous
    role = json.role

    if is_anonymous is not None:
        user.is_anonymous = is_anonymous

    if role is not None:
        # Exactly one admin account exists: the role is never given or taken through the API
        if (role == "admin") != (user.role == "admin"):
            return err("ERR_CANNOT_CHANGE_ROLE_ADMIN", 403)
        user.role = role

    if jury_ids is not None:
        from models import JuryChallenge

        JuryChallenge.query.filter_by(jury_id=user.id).delete()
        for ch_id in jury_ids:
            db.session.add(JuryChallenge(jury_id=user.id, challenge_id=ch_id))

    if challenge_id is not None and challenge_id != "" and challenge_id != user.challenge_id:
        target_challenge_id = str(challenge_id)
        if current_role == "jury":
            from models import JuryChallenge

            assigned = JuryChallenge.query.filter_by(
                jury_id=request.user["user_id"], challenge_id=target_challenge_id
            ).first()
            if not assigned:
                return err("ERR_ACCESS_DENIED", 403)
            challenge = db.session.get(Challenge, target_challenge_id)
            if challenge and challenge.is_started:
                return err("ERR_CANNOT_ASSIGN_STARTED", 403)
        user.challenge_id = target_challenge_id
    elif challenge_id == "":
        user.challenge_id = None

    dec_name = decrypt_field(user.name)
    dec_surname = decrypt_field(user.surname)
    dec_middle_name = decrypt_field(user.middle_name) if getattr(user, "middle_name", None) else ""
    dec_birth_date = decrypt_field(user.birth_date) if getattr(user, "birth_date", None) else ""
    dec_grade = decrypt_field(user.grade)
    dec_school = decrypt_field(user.school)
    dec_city = decrypt_field(user.city)

    new_name = name if name is not None else dec_name
    new_surname = surname if surname is not None else dec_surname
    new_middle_name = middle_name if middle_name is not None else dec_middle_name
    new_birth_date = birth_date if birth_date is not None else dec_birth_date
    new_grade = grade if grade is not None else dec_grade
    new_school = school if school is not None else dec_school
    new_city = city if city is not None else dec_city

    demo_fields = {"name", "surname", "middle_name", "birth_date", "grade", "school", "city"}
    changed_demographics = json.model_fields_set & demo_fields
    if user.role == "competitor" and (changed_demographics or role == "competitor"):
        if (
            not new_name
            or not new_surname
            or not new_middle_name
            or not new_birth_date
            or not new_grade
            or not new_school
            or not new_city
        ):
            return err("ERR_MISSING_DEMOGRAPHICS", 400)

        existing = User.query.filter_by(role="competitor", challenge_id=user.challenge_id).all()

        if check_duplicate_demographics(
            existing,
            new_name,
            new_middle_name,
            new_surname,
            new_birth_date,
            new_grade,
            new_school,
            new_city,
            decrypt_field,
            exclude_id=user.id,
        ):
            return err("ERR_COMPETITOR_ALREADY_REGISTERED", 400)

    user.set_demographics(
        new_name,
        new_surname,
        new_grade,
        new_school,
        new_city,
        middle_name=new_middle_name,
        birth_date=new_birth_date,
    )

    if email is not None:
        user.email = email

    if username is not None and username != user.username:
        existing = User.query.filter_by(username=username).first()
        if existing:
            return err("ERR_USERNAME_TAKEN", 400)
        user.username = username

    if password:
        user.password_hash = generate_password_hash(password, method="pbkdf2:sha256")

    db.session.commit()

    if old_challenge_id:
        invalidate_leaderboard_cache(old_challenge_id, roster_changed=True)
    if user.challenge_id and user.challenge_id != old_challenge_id:
        invalidate_leaderboard_cache(user.challenge_id, roster_changed=True)

    log_audit(
        request.user["user_id"],
        "update",
        "user",
        target_id=user.id,
        details={"username": user.username},
    )
    db.session.commit()
    return UpdateUserResponse(
        message="User updated successfully.",
        user=user.to_dict(view_role=request.user["role"]),
    )


@admin_bp.route("/users/<uuid:user_id>/reset-password", methods=["POST"])
@role_required(["admin", "jury"])
@jury_access_required
@rate_limit(max_requests=10, window_seconds=60)
@api.validate(
    tags=["Admin"],
    security=[{"cookieAuth": []}],
    resp=Response(HTTP_200=ResetPasswordResponse, HTTP_422=ErrorResponse),
)
def reset_user_password(user_id: Any) -> ResetPasswordResponse | tuple[FlaskResponse, int]:
    user = db.get_or_404(User, user_id)
    challenge = db.session.get(Challenge, user.challenge_id) if user.challenge_id else None
    refusal = password_reset_refusal(request.user, user, challenge)
    if refusal == "ERR_JURY_CANNOT_EDIT_ADMIN":
        return err("ERR_JURY_CANNOT_EDIT_ADMIN", 403)
    if refusal == "ERR_CANNOT_RESET_STARTED":
        return err("ERR_CANNOT_RESET_STARTED", 403)
    if refusal == "ERR_CANNOT_RESET_OWN_PASSWORD":
        return err("ERR_CANNOT_RESET_OWN_PASSWORD", 403)
    if refusal is not None:
        return err("ERR_ACCESS_DENIED", 403)

    new_password = generate_random_password(12)
    user.password_hash = generate_password_hash(new_password, method="pbkdf2:sha256")
    db.session.commit()

    log_audit(
        request.user["user_id"],
        "reset_password",
        "user",
        target_id=user.id,
        details={"username": user.username},
    )
    db.session.commit()

    return ResetPasswordResponse(
        message=f"Password reset successfully for {user.username}.",
        username=user.username,
        password=new_password,
    )


@admin_bp.route("/challenges/<uuid:challenge_id>/reset-all-passwords", methods=["POST"])
# Admin only: the response carries every competitor's new password, and the jury must
# never hold working credentials for competitors
@role_required(["admin"])
@rate_limit(max_requests=3, window_seconds=300)
@api.validate(
    tags=["Admin"],
    security=[{"cookieAuth": []}],
    resp=Response(HTTP_200=BulkResetPasswordResponse, HTTP_422=ErrorResponse),
)
def reset_all_challenge_passwords(
    challenge_id: Any,
) -> BulkResetPasswordResponse | tuple[FlaskResponse, int]:
    db.get_or_404(Challenge, challenge_id)
    competitors = User.query.filter_by(role="competitor", challenge_id=challenge_id).all()

    accounts: list[ResetAccountItem] = []
    for user in competitors:
        new_password = generate_random_password(12)
        user.password_hash = generate_password_hash(new_password, method="pbkdf2:sha256")
        item = ResetAccountItem(
            id=user.id,
            username=user.username,
            password=new_password,
            alias_id=user.alias_id,
        )
        # The admin prints named login slips from these
        item.name = decrypt_field(user.name) or ""
        item.middle_name = decrypt_field(user.middle_name) if user.middle_name else ""
        item.surname = decrypt_field(user.surname) or ""
        item.birth_date = decrypt_field(user.birth_date) if user.birth_date else ""
        accounts.append(item)

    db.session.commit()
    log_audit(
        request.user["user_id"],
        "reset_passwords",
        "user",
        details={"challenge_id": challenge_id, "count": len(competitors)},
    )
    db.session.commit()

    # One-time delivery: the passwords exist only in this response, never on disk
    return BulkResetPasswordResponse(
        message=f"Reset passwords for {len(competitors)} competitors.",
        reset_accounts=accounts,
    )


@admin_bp.route("/challenges/<uuid:challenge_id>/download-scores-csv", methods=["GET"])
@role_required(["admin", "jury"])
@jury_access_required
@rate_limit(max_requests=10, window_seconds=60)
@api.validate(
    resp=Response(HTTP_200=None, HTTP_400=ErrorResponse),
    tags=["Admin"],
    security=[{"cookieAuth": []}],
)
def download_scores_csv(challenge_id: Any) -> FlaskResponse | tuple[FlaskResponse, int]:
    challenge = db.get_or_404(Challenge, challenge_id)
    if not challenge.scores_finalized:
        return err("ERR_SCORES_NOT_FINALIZED", 400)

    csv_data = generate_scores_csv(challenge)

    return FlaskResponse(
        csv_data,
        mimetype="text/csv",
        headers={"Content-Disposition": attachment(f"scores_challenge_{challenge.id}.csv")},
    )


@admin_bp.route("/challenges/<uuid:challenge_id>/download-submissions-zip", methods=["GET"])
@role_required(["admin", "jury"])
@jury_access_required
@rate_limit(max_requests=5, window_seconds=120)
@api.validate(
    resp=Response(HTTP_200=None, HTTP_400=ErrorResponse),
    tags=["Admin"],
    security=[{"cookieAuth": []}],
)
def download_submissions_zip(
    challenge_id: Any,
) -> tuple[Generator[bytes, None, None], int, dict[str, str]] | tuple[FlaskResponse, int]:
    """
    Download completed competitor submissions as a ZIP archive.
    Allows anonymized downloads when a stage or the competition has ended,
    and non-anonymized downloads once finalized.
    """
    challenge = db.get_or_404(Challenge, challenge_id)
    stage_id = request.args.get("stage_id")

    now = utcnow()

    # 1. Determine target stage and tasks
    stage = None
    if stage_id:
        from models import Stage

        stage = db.get_or_404(Stage, stage_id)
        if str(stage.challenge_id) != str(challenge.id):
            return err("ERR_STAGE_MISMATCH", 400)
        tasks = [t for t in challenge.tasks if t.stage_id == stage.id]
    else:
        tasks = list(challenge.tasks)

    # 2. Check if download is allowed
    # Allowed if finalized OR (if stage_id provided,
    # stage has ended) OR (if no stage_id, challenge has ended)

    is_allowed = False
    if (
        challenge.scores_finalized
        or (stage and (stage.is_finalized or stage.end_time < now))
        or (not stage and (challenge.end_time and challenge.end_time < now))
    ):
        is_allowed = True

    if not is_allowed:
        if stage:
            return err("ERR_STAGE_NOT_FINISHED", 400)
        else:
            return err("ERR_COMPETITION_NOT_FINISHED", 400)

    # 3. Determine if anonymized
    is_anonymized = not challenge.scores_finalized

    competitors = User.query.filter_by(role="competitor", challenge_id=challenge_id).all()

    # Batch-load all completed submissions for the challenge to avoid N+1 queries
    comp_ids = [c.id for c in competitors]
    task_ids = [t.id for t in tasks]
    all_subs = Submission.query.filter(
        Submission.task_id.in_(task_ids),
        Submission.user_id.in_(comp_ids),
        Submission.status == COMPLETED,
    ).all()
    subs_by_key: dict[tuple[int, int], list[Submission]] = {}
    for s in all_subs:
        subs_by_key.setdefault((s.user_id, s.task_id), []).append(s)

    # Preload stages for stage name lookup
    stage_ids = {t.stage_id for t in tasks if t.stage_id}
    stages = (
        {s.id: s for s in Stage.query.filter(Stage.id.in_(stage_ids)).all()} if stage_ids else {}
    )

    with (
        tempfile.NamedTemporaryFile(delete=False, suffix=".zip") as zip_tmp,
        zipfile.ZipFile(zip_tmp, "w", zipfile.ZIP_DEFLATED) as zip_file,
    ):
        for comp in competitors:
            if is_anonymized:
                comp_name = comp.alias_id
            else:
                name_part = decrypt_field(comp.name) or ""
                surname_part = decrypt_field(comp.surname) or ""
                comp_name = f"{name_part}_{surname_part}_{comp.alias_id}"

            comp_name = sanitize_filename_part(comp_name)

            for task in tasks:
                subs = subs_by_key.get((comp.id, task.id), [])
                if not subs:
                    continue

                from services.contest_rules import counted_run

                best_sub = counted_run(task, subs, challenge)

                if best_sub:
                    task_title = sanitize_filename_part(task.title)

                    if not stage_id and task.stage_id:
                        task_stage = stages.get(task.stage_id)
                        stage_title = (
                            sanitize_filename_part(task_stage.title) if task_stage else "Stage"
                        )
                        filename = f"{comp_name}/{stage_title}/{task_title}_sub_{best_sub.id}.ipynb"
                    else:
                        filename = f"{comp_name}/{task_title}_sub_{best_sub.id}.ipynb"

                    if best_sub.artifact_path:
                        # A file-task submission: its own notebook and the Parquet it scored
                        if best_sub.notebook_path and os.path.isfile(best_sub.notebook_path):
                            zip_file.write(best_sub.notebook_path, filename)
                        if os.path.isfile(best_sub.artifact_path):
                            zip_file.write(
                                best_sub.artifact_path, filename.removesuffix(".ipynb") + ".parquet"
                            )
                        continue
                    notebook_bytes = wrap_raw_code_cells(best_sub.code_storage_path)
                    if notebook_bytes is None:
                        notebook_bytes = cells_to_ipynb_json([]).encode("utf-8")
                    zip_file.writestr(filename, notebook_bytes)

        if not zip_file.namelist():
            target_desc = f"stage: {stage.title}" if stage else f"challenge: {challenge.title}"
            zip_file.writestr(
                "README.txt",
                f"No completed competitor submissions found for {target_desc}",
            )
    zip_filename = f"submissions_challenge_{challenge.id}"
    if stage:
        zip_filename += f"_stage_{stage.id}"
    if is_anonymized:
        zip_filename += "_anonymized"
    zip_filename += ".zip"

    from flask import after_this_request

    @after_this_request
    def cleanup(response):
        with contextlib.suppress(OSError):
            os.unlink(zip_tmp.name)
        return response

    # Stream the ZIP from disk instead of buffering the whole archive in RAM
    # The handle stays open until the body is streamed (unlink only removes the
    # name — the inode lives on POSIX), then closes after the stream ends
    zip_handle = open(zip_tmp.name, "rb")  # noqa: SIM115 — closed by the generator
    return stream_open_handle_response(zip_handle, "application/zip", zip_filename)


@admin_bp.route("/dead-letters", methods=["GET"])
@role_required(["admin"])
@api.validate(
    tags=["Admin"], security=[{"cookieAuth": []}], resp=Response(HTTP_200=DeadLetterListResponse)
)
def get_dead_letters() -> tuple[DeadLetterListResponse, int]:
    r = get_coordination_client()
    if not r:
        return DeadLetterListResponse(items=[]), 200
    try:
        entries = r.lrange("dead_letter_queue", 0, -1)
        items = [json.loads(e) for e in entries]
        return DeadLetterListResponse(items=items), 200
    except Exception:
        return DeadLetterListResponse(items=[]), 200


@admin_bp.route("/submissions/queue", methods=["GET"])
@role_required(["admin", "jury"])
@api.validate(
    tags=["Admin"],
    security=[{"cookieAuth": []}],
    resp=Response(HTTP_200=PaginatedResponse[QueueItemResponse], HTTP_403=ErrorResponse),
)
def get_submission_queue() -> dict[str, Any] | tuple[FlaskResponse, int]:
    """Get paginated queue of queued and running submissions in execution order."""
    page, per_page = extract_pagination(request, default_per_page=20, max_per_page=100)

    # One joined query: the task and user rows load with each submission (no N+1)
    query = (
        Submission.query.filter(Submission.status.in_(ACTIVE_STATUSES))
        .outerjoin(Task, Submission.task_id == Task.id)
        .outerjoin(User, Submission.user_id == User.id)
        .outerjoin(Challenge, Submission.challenge_id == Challenge.id)
        .options(
            contains_eager(Submission.task),
            contains_eager(Submission.user),
            contains_eager(Submission.challenge),
        )
        .order_by(Submission.created_at.asc())
    )
    if request.user["role"] == "jury":
        assigned_ids = jury_challenge_ids(request.user["user_id"])
        query = query.filter(Submission.challenge_id.in_(assigned_ids))

    pagination = query.paginate(page=page, per_page=per_page, error_out=False)

    role = request.user["role"]
    items = []
    for sub in pagination.items:
        task_title = sub.task.title if sub.task else None
        by_alias = role == "jury" and jury_sees_alias(sub.challenge)
        show_alias = sub.user is not None and shows_alias(role, sub.challenge)

        items.append(
            QueueItemResponse(
                id=sub.id,
                status=sub.status,
                detailed_status=sub.detailed_status,
                user_id=None if by_alias else sub.user_id,
                user_alias=sub.user.alias_id if show_alias else None,
                task_id=sub.task_id,
                task_title=task_title,
                challenge_id=sub.challenge_id,
                created_at=to_tz_iso(sub.created_at) if sub.created_at else None,
                celery_task_id=sub.celery_task_id,
            )
        )

    return paginated_response(items, pagination.total, pagination.page, pagination.pages)


@admin_bp.route("/submissions/queue/live", methods=["GET"])
@role_required(["admin", "jury"])
@api.validate(
    resp=Response(HTTP_200=None, HTTP_403=ErrorResponse),
    tags=["Admin"],
    security=[{"cookieAuth": []}],
)
def stream_queue() -> tuple[FlaskResponse, int, dict[str, str]]:
    """SSE endpoint: signal ``{"event": "update"}`` whenever the queue may have changed.

    Clients refetch GET /submissions/queue, which applies the jury challenge filter.
    """
    return sse_response(signal_stream(CHANNEL_QUEUE, request.user["user_id"]))


@admin_bp.route("/submissions/queue/clear", methods=["POST"])
@role_required(["admin"])
@api.validate(
    tags=["Admin"],
    security=[{"cookieAuth": []}],
    resp=Response(HTTP_200=MessageResponse, HTTP_403=ErrorResponse),
)
def clear_submission_queue() -> MessageResponse | tuple[FlaskResponse, int]:
    """Kill all queued and running submissions (admin only)."""
    from tasks import celery

    candidates = Submission.query.filter(Submission.status.in_(ACTIVE_STATUSES)).all()
    subs = []
    for sub in candidates:
        # A row whose files never arrived ends as the platform's failure, never counted
        received = sub.status == RECEIVED
        detail, from_statuses = (
            (INFRA_FAILURE, (RECEIVED,)) if received else (KILLED, ACTIVE_STATUSES)
        )
        # A run that ended since the query keeps its result
        if not transition(sub.id, FAILED, from_statuses=from_statuses, detailed_status=detail):
            continue
        log_line = f"[{utcnow().isoformat()}] Submission killed by admin queue clear"
        existing_logs = sub.logs or ""
        sub.logs = f"{existing_logs}\n{log_line}".strip()
        subs.append(sub)
    count = len(subs)

    db.session.commit()

    from utils.cache_utils import mark_attempt_ended

    for sub in subs:
        if sub.celery_task_id:
            with contextlib.suppress(Exception):
                celery.control.revoke(sub.celery_task_id, terminate=True)
        mark_attempt_ended(sub.celery_task_id)
    # A killed baseline blocks its task like any other ended baseline run
    for sub in subs:
        apply_baseline_outcome(sub)

    # Signal only after the commit so refetching clients see the new state
    for sub in subs:
        publish_submission_status(sub.id, FAILED)
        clear_submission_logs(sub.id)
    publish_queue_update()

    return MessageResponse(message=f"Cleared {count} submission(s) from the queue.")
