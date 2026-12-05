"""nanoColab's published bounds (GET /v1/limits): cached in Redis, refreshed by ETag."""

from __future__ import annotations

import copy
import logging
import time
from typing import Any

from config import Config
from services.nanocolab_client import REQUIRED_SCOPES, NanoColabClient, NanoColabError
from utils.cache_utils import cache_lock, get_cached, set_cached

logger = logging.getLogger(__name__)

LIMITS_KEY = "nanocolab:limits"
REFRESH_LOCK = "nanocolab:limits:refresh"
# Fresh for nanoColab's max-age=300; an outage keeps the last copy for a week
FRESH_SECONDS = 300
KEEP_SECONDS = 7 * 86400
GIB = 1024**3

# The defaults of nanoColab 1.1.1: used until it first answers, and served by the test fake
FALLBACK_LIMITS: dict[str, Any] = {
    "api_version": "1.1.1",
    "client": {"client_id": "", "key_id": "", "key_expires_at": None, "scopes": []},
    "compute": {
        "cpu_profiles": [
            {
                "id": "cpu-compact",
                "name": "CPU Compact",
                "cpu_cores": 2,
                "memory_gib": 8,
                "per_node": 3,
            },
            {
                "id": "cpu-standard",
                "name": "CPU Standard",
                "cpu_cores": 2,
                "memory_gib": 12,
                "per_node": 2,
            },
        ],
        "gpu_types": [],
    },
    "disk": {"work_gib_min": 10, "work_gib_max": 100, "package_overhead_note": ""},
    "events": {
        "max_attendance": 2500,
        "retention_days_max": 365,
        "retention_days_default": 1,
        "export_paths_max": 16,
        "idle_shutdown_seconds_min": 900,
        "idle_shutdown_seconds_max": 86400,
    },
    # One upload to an S3-compatible store holds 5 GiB; Cloud Storage publishes its 10 GiB
    "assets": {
        "zip_max_bytes": 5 * GIB,
        "file_max_bytes": 5 * GIB,
        "files_max": 2000,
        "notebook_max_bytes": 16 * 1024**2,
        "directory_max_bytes": 4 * 1024**2,
    },
    "images": {
        "lock_max_bytes": 512 * 1024,
        "lock_max_packages": 500,
        "lock_max_hashes": 512,
        "installed_packages_max": 2000,
        "active_builds_max": 5,
    },
    "export": {
        "paths_per_request_max": 4,
        "raw_file_max_bytes": 20 * 1024**2,
        "json_file_max_bytes": 20 * 1024**2,
        "concurrent_max": 8,
    },
    "launch": {"token_ttl_seconds": 60},
    "roster": {"users_per_request_max": 200},
    "staff_sessions": {
        "duration_seconds_default": 1800,
        "duration_seconds_max": 3600,
        "active_per_workspace_max": 2,
        "active_per_staff_max": 1,
    },
    "idempotency": {"key_ttl_seconds": 86400},
}


def _merge(base: Any, update: Any) -> Any:
    # A member missing or of another type in nanoColab's answer keeps the fallback value
    if isinstance(base, dict):
        update = update if isinstance(update, dict) else {}
        return {key: _merge(value, update.get(key, value)) for key, value in base.items()}
    if base is None:
        return update
    if isinstance(base, list):
        return copy.deepcopy(update if isinstance(update, list) else base)
    return update if type(update) is type(base) else base


def _cached() -> dict[str, Any] | None:
    cached = get_cached(LIMITS_KEY)
    return cached if isinstance(cached, dict) and isinstance(cached.get("body"), dict) else None


def current_limits() -> dict[str, Any]:
    """The last limits nanoColab sent, else the fallback; never asks nanoColab."""
    cached = _cached() if Config.NANOCOLAB_API_URL else None
    return _merge(FALLBACK_LIMITS, cached["body"] if cached else {})  # type: ignore[no-any-return]


def workspace_gib_range() -> tuple[int, int]:
    """The work space per student nanoColab accepts, in GiB; the package comes on top."""
    disk = current_limits()["disk"]
    return int(disk["work_gib_min"]), int(disk["work_gib_max"])


def cpu_profiles() -> list[dict[str, Any]]:
    """nanoColab's compute profiles with the fields LavBench shows; the fallback when none."""
    profiles = []
    for item in current_limits()["compute"]["cpu_profiles"]:
        if not isinstance(item, dict):
            continue
        profile: dict[str, Any] = {
            key: item.get(key) for key in ("id", "name", "cpu_cores", "memory_gib")
        }
        named = all(isinstance(profile[key], str) and profile[key] for key in ("id", "name"))
        sized = all(
            type(profile[key]) is int and profile[key] > 0 for key in ("cpu_cores", "memory_gib")
        )
        if named and sized:
            profiles.append(profile)
    fallback = FALLBACK_LIMITS["compute"]["cpu_profiles"]
    return profiles or [
        {key: p[key] for key in ("id", "name", "cpu_cores", "memory_gib")} for p in fallback
    ]


def gpu_types() -> list[str]:
    """The GPU types nanoColab accepts; empty when it offers none."""
    types = current_limits()["compute"]["gpu_types"]
    return [str(t) for t in types if isinstance(t, str) and t][:20]


def missing_scopes(body: dict[str, Any]) -> list[str]:
    granted = (body.get("client") or {}).get("scopes") or []
    return sorted(REQUIRED_SCOPES - {str(scope) for scope in granted})


def refresh_limits(client: NanoColabClient | None = None) -> dict[str, Any]:
    """Ask nanoColab when the cached copy is older than five minutes; one process at a time."""
    cached = _cached()
    if cached and 0 <= time.time() - float(cached.get("fetched_at") or 0) < FRESH_SECONDS:
        return current_limits()
    client = client or NanoColabClient.from_config()
    if client is None:
        return current_limits()
    with cache_lock(REFRESH_LOCK, ttl=60) as got:
        if not got:
            return current_limits()
        etag = str(cached.get("etag") or "") or None if cached else None
        try:
            body, tag = client.limits(etag)
        except NanoColabError as exc:
            logger.warning("nanoColab limits are unavailable: %s %s", exc.status, exc.code)
            return current_limits()
        if body is None and cached:
            body = cached["body"]
        if body is not None:
            missing = missing_scopes(body)
            if missing:
                logger.error("The nanoColab API key lacks scopes: %s", ", ".join(missing))
            stored = {"body": body, "etag": tag, "fetched_at": time.time()}
            set_cached(LIMITS_KEY, stored, timeout=KEEP_SECONDS)
    return current_limits()
