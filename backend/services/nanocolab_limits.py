"""nanoColab's published bounds (GET /v1/limits): cached in Redis, refreshed by ETag."""

from __future__ import annotations

import logging
import time
from typing import Any

from services.nanocolab_client import (
    REQUIRED_SCOPES,
    NanoColabClient,
    NanoColabError,
    NanoColabUnavailableError,
)
from utils.cache_utils import cache_lock, get_cached, set_cached

logger = logging.getLogger(__name__)

LIMITS_KEY = "nanocolab:limits"
REFRESH_LOCK = "nanocolab:limits:refresh"
# Fresh for nanoColab's max-age=300; an outage keeps the last copy for a week
FRESH_SECONDS = 300
KEEP_SECONDS = 7 * 86400
# The limits LavBench reads; an answer without any of them as a positive integer is refused
READ_LIMITS = {
    "disk": ("work_gib_min", "work_gib_max"),
    "events": (
        "max_attendance",
        "retention_days_max",
        "export_paths_max",
        "idle_shutdown_seconds_min",
        "idle_shutdown_seconds_max",
    ),
    "assets": ("zip_max_bytes", "files_max"),
    "roster": ("users_per_request_max",),
}


class LimitsUnavailableError(NanoColabUnavailableError):
    """nanoColab has not sent valid limits yet, so nothing that depends on them is checked."""

    def __init__(self) -> None:
        super().__init__(503, "nanoColab has not sent its limits yet.")


def _positive(value: Any) -> bool:
    return type(value) is int and value > 0


def _profile(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    profile = {key: item.get(key) for key in ("id", "name", "cpu_cores", "memory_gib")}
    named = all(isinstance(profile[key], str) and profile[key] for key in ("id", "name"))
    sized = _positive(profile["cpu_cores"]) and _positive(profile["memory_gib"])
    return profile if named and sized else None


def _valid(body: dict[str, Any]) -> bool:
    for section, keys in READ_LIMITS.items():
        values = body.get(section)
        if not isinstance(values, dict) or not all(_positive(values.get(key)) for key in keys):
            return False
    compute = body.get("compute")
    return (
        isinstance(compute, dict)
        and isinstance(compute.get("gpu_types"), list)
        and isinstance(compute.get("cpu_profiles"), list)
        and any(_profile(item) for item in compute["cpu_profiles"])
    )


def _cached() -> dict[str, Any] | None:
    cached = get_cached(LIMITS_KEY)
    return cached if isinstance(cached, dict) and isinstance(cached.get("body"), dict) else None


def current_limits() -> dict[str, Any]:
    """The last limits nanoColab sent; never asks nanoColab. Raises ``LimitsUnavailableError``
    until it has answered, like a call to an unreachable nanoColab."""
    cached = _cached()
    if cached is None:
        raise LimitsUnavailableError
    body: dict[str, Any] = cached["body"]
    return body


def workspace_gib_range() -> tuple[int, int]:
    """The work space per student nanoColab accepts, in GiB; the package comes on top."""
    disk = current_limits()["disk"]
    return int(disk["work_gib_min"]), int(disk["work_gib_max"])


def cpu_profiles() -> list[dict[str, Any]]:
    """nanoColab's compute profiles with the fields LavBench shows, in its order; the first
    is the default."""
    profiles = [_profile(item) for item in current_limits()["compute"]["cpu_profiles"]]
    valid = [profile for profile in profiles if profile]
    return [{**profile, "default": index == 0} for index, profile in enumerate(valid)]


def gpu_types() -> list[str]:
    """The GPU types nanoColab accepts; empty when it offers none."""
    types = current_limits()["compute"]["gpu_types"]
    return [str(t) for t in types if isinstance(t, str) and t][:20]


def missing_scopes(body: dict[str, Any]) -> list[str]:
    granted = (body.get("client") or {}).get("scopes") or []
    return sorted(REQUIRED_SCOPES - {str(scope) for scope in granted})


def refresh_limits(client: NanoColabClient | None = None) -> None:
    """Ask nanoColab when the cached copy is older than five minutes; one process at a time.

    An answer without the values LavBench reads is not stored."""
    cached = _cached()
    if cached and 0 <= time.time() - float(cached.get("fetched_at") or 0) < FRESH_SECONDS:
        return
    client = client or NanoColabClient.from_config()
    if client is None:
        return
    with cache_lock(REFRESH_LOCK, ttl=60) as got:
        if not got:
            return
        etag = str(cached.get("etag") or "") or None if cached else None
        try:
            body, tag = client.limits(etag)
        except NanoColabError as exc:
            logger.warning("nanoColab limits are unavailable: %s %s", exc.status, exc.code)
            return
        if body is None and cached:
            body = cached["body"]
        if body is None:
            return
        if not _valid(body):
            logger.error("nanoColab sent limits without the values LavBench reads")
            return
        missing = missing_scopes(body)
        if missing:
            logger.error("The nanoColab API key lacks scopes: %s", ", ".join(missing))
        stored = {"body": body, "etag": tag, "fetched_at": time.time()}
        set_cached(LIMITS_KEY, stored, timeout=KEEP_SECONDS)
