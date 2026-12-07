"""Environment images and locks for tests, without nanoColab or the package index."""

import copy
import hashlib
import time

from services.nanocolab_limits import LIMITS_KEY
from utils.cache_utils import set_cached

GIB = 1024**3

# The limits of nanoColab 2.1.0's defaults, as the test fake serves them
LIMITS = {
    "api_version": "2.1.0",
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
        "environment_registry": "registry.test/nanocolab",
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


def cache_limits(**sections):
    """Cache limits as if nanoColab had sent them; ``sections`` override single values,
    e.g. ``assets={"zip_max_bytes": 10}``."""
    limits = copy.deepcopy(LIMITS)
    for section, values in sections.items():
        limits[section].update(values)
    set_cached(LIMITS_KEY, {"body": limits, "etag": None, "fetched_at": time.time()})
    return limits


TEST_ENVIRONMENT_IMAGE = "registry.test/nanocolab/environments@sha256:" + "0" * 64


def fake_lock(pins, required, python_version):
    """A hashed lock shaped like the resolver's, without asking the package index."""
    lines = ["--index-url https://pypi.org/simple"]
    named = {pin.name: pin.version for pin in pins}
    for name, version in required:
        named.setdefault(name, version)
    for name, version in sorted(named.items()):
        digest = hashlib.sha256(f"{name}=={version}:{python_version}".encode()).hexdigest()
        lines.append(f"{name}=={version} \\\n    --hash=sha256:{digest}")
    return "\n".join(lines) + "\n"
