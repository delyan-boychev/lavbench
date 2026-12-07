"""Worker runtime utilities — Docker sandbox execution, status reporting."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import tarfile
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from typing import Any

import requests
from docker import DockerClient  # type: ignore[import-untyped]
from docker.types import DeviceRequest, Mount, Ulimit  # type: ignore[import-untyped]

from config import Config
from services import hf_zip
from utils.files import file_sha256, task_file_visibility
from utils.metadata import HANDOFF_SECONDS, hf_prep_seconds
from utils.text import is_valid_folder_name, keep_log_tail
from utils.worker_auth import worker_request_headers

logger = logging.getLogger(__name__)


def fetch_submission_run_content(metadata: dict[str, Any]) -> dict[str, Any] | None:
    """Fetch what a worker runs for a submission: its code cells in order and task folder.

    Messages do not embed the (potentially large) user code; the worker fetches it on
    demand with a signed token bound to the submission just before execution. None when
    the answer names no cells or no valid folder.
    """
    submission_id = metadata.get("submission_id", "unknown")
    main_url = metadata.get("main_server_url")
    if not main_url:
        logger.error("No main_server_url in metadata — cannot fetch run content")
        raise RuntimeError("Cannot fetch run content: no main_server_url")
    headers = worker_request_headers(metadata, "submission_run_content")
    if not headers["X-Worker-Token"] or not headers["X-Worker-Capability"]:
        raise RuntimeError("Cannot sign worker token for run-content fetch")

    url = f"{main_url}/api/worker/submission-run-content/{submission_id}"
    resp = requests.get(
        url,
        headers=headers,
        timeout=Config.WORKER_REPORT_TIMEOUT,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Server returned {resp.status_code} for run-content fetch")
    data = resp.json()
    cells, folder = data.get("cells"), data.get("folder")
    if not isinstance(cells, list) or not all(isinstance(cell, str) for cell in cells):
        return None
    # The folder becomes a sandbox path, so only a valid workspace folder name passes
    if not cells or not isinstance(folder, str) or not is_valid_folder_name(folder):
        return None
    return {"cells": cells, "folder": folder}


# Server answers that end the hand-off for good: the server already ended the run
_OUTPUT_FINAL_STATUSES = frozenset({400, 404, 409, 413})
# The executed notebook is only kept for staff, so it gets the short retries of a report
_NOTEBOOK_UPLOAD_SECONDS = 3
_UPLOAD_MAX_BACKOFF_SECONDS = 30


def _cut_off(res: requests.Response) -> bool:
    """The server got only part of the body, which sending it again fixes."""
    with contextlib.suppress(ValueError):
        body = res.json()
        return isinstance(body, dict) and body.get("code") == "ERR_UPLOAD_INTERRUPTED"
    return False


def _upload_run_file(
    metadata: dict[str, Any], path: str, route: str, operation: str, retry_seconds: float
) -> bool:
    """POST one file of a run to ``/api/worker/<route>/<submission id>`` with its sha256,
    retrying with capped exponential backoff for up to *retry_seconds*.

    True once the server has answered for good: it took the file, or refused it and ended
    the run or no longer owns it. False when the server could not be reached in time.
    """
    submission_id = metadata.get("submission_id", "unknown")
    url = f"{metadata.get('main_server_url')}/api/worker/{route}/{submission_id}"
    sha256 = file_sha256(path)
    size = os.path.getsize(path)
    deadline = time.monotonic() + retry_seconds
    delay = 1.0
    attempt = 0
    while True:
        attempt += 1
        try:
            headers = worker_request_headers(metadata, operation)
            headers["Content-Type"] = "application/octet-stream"
            headers["X-Content-SHA256"] = sha256
            headers["Content-Length"] = str(size)
            with open(path, "rb") as body:
                res = requests.post(
                    url,
                    data=body,
                    headers=headers,
                    timeout=(Config.WORKER_REPORT_TIMEOUT, max(60, Config.WORKER_DOWNLOAD_TIMEOUT)),
                )
            if res.status_code == 200:
                return True
            if res.status_code in _OUTPUT_FINAL_STATUSES and not _cut_off(res):
                logger.warning(
                    "Server refused the %s of submission %s (%s)",
                    route,
                    submission_id,
                    res.status_code,
                )
                return True
            logger.warning(
                "Upload of %s for %s got %s (attempt %s)",
                route,
                submission_id,
                res.status_code,
                attempt,
            )
        except (OSError, requests.RequestException) as e:
            logger.warning(
                "Upload of %s for %s failed (attempt %s): %s", route, submission_id, attempt, e
            )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(delay, remaining))
        delay = min(delay * 2, _UPLOAD_MAX_BACKOFF_SECONDS)


def upload_submission_output(metadata: dict[str, Any], path: str) -> bool:
    """Send a run's Parquet to the server, which keeps it and queues its score job.

    The upload is idempotent per attempt, so it is retried for the whole hand-off window:
    a short API outage must not throw away a finished run.
    """
    return _upload_run_file(
        metadata, path, "submission-output", "submission_output", HANDOFF_SECONDS
    )


def upload_executed_notebook(metadata: dict[str, Any], path: str) -> bool:
    """Send a run's executed notebook, kept for staff, before the run's end is reported."""
    return _upload_run_file(
        metadata, path, "executed-notebook", "executed_notebook", _NOTEBOOK_UPLOAD_SECONDS
    )


SANDBOX_UID = 65534
SANDBOX_GID = 65534
# The workspace's paths: the run's writable copy, the read-only task data and the driver
WORKSPACE_DIR = "/workspace"
COMPETITION_DIR = "/competition"
DRIVER_DIR = "/opt/lavbench"
# A kernel and its client run about 18 threads idle, and the pids controller counts threads
SANDBOX_PIDS_LIMIT = 256
# The kernel's ZeroMQ sockets come on top of the notebook's own files
SANDBOX_NOFILE = 1024


def _normalize_seed_tar_member(member: tarfile.TarInfo) -> tarfile.TarInfo:
    """Normalize seed tar metadata for a non-root sandbox user.

    The seed dir lives on the host (e.g. a 0o700 mkdtemp owned by the worker
    user). When extracted via put_archive by the root daemon, host ownership
    and modes would make the run volume unreadable/unwritable by the container's
    ``nobody`` (65534) user, so rewrite uid/gid and expose world access.
    """
    member.uid = SANDBOX_UID
    member.gid = SANDBOX_GID
    if member.isdir():
        member.mode = 0o777
    elif member.isfile():
        # Preserve exec bits (submission scripts are run directly) but ensure
        # read access for the sandbox user regardless of host file modes
        member.mode = 0o644 | (member.mode & 0o111)
    return member


_DOWNLOAD_CHUNK = 1024 * 1024
# Partial downloads; readers of a shared cache skip names with this prefix
DOWNLOAD_TEMP_PREFIX = ".download-"
# Long enough for another job to fetch a 10 GiB file at about 12 MB/s
DOWNLOAD_LOCK_MAX_WAIT = 900
_LOCK_POLL_SECONDS = 0.5
# Manifest updates are a small JSON write, so a long wait means a stuck holder
_MANIFEST_LOCK_MAX_WAIT = 30


class DownloadError(RuntimeError):
    """A worker download failed or did not match its recorded size or sha256."""


class SandboxStartError(RuntimeError):
    """Docker could not create, seed or start the sandbox, so the code never ran."""


def _file_matches(path: str, size_bytes: int | None, sha256: str | None) -> bool:
    """Whether *path* holds exactly the recorded content (needs a recorded sha256)."""
    if not sha256 or not os.path.isfile(path):
        return False
    if size_bytes is not None and os.path.getsize(path) != size_bytes:
        return False
    return file_sha256(path) == sha256


def _lock_path(dest: str) -> str:
    """``<dir>/../.locks/<dir>-<name>.lock``: outside the data dir copied into the sandbox."""
    dest_dir, name = os.path.split(dest)
    parent, dir_name = os.path.split(dest_dir)
    return os.path.join(parent, ".locks", f"{dir_name}-{name}.lock")


@contextlib.contextmanager
def _file_lock(lock_path: str | None, max_wait: float | None = None) -> Iterator[None]:
    """Exclusive flock shared by every worker process on this host's volume.

    Raises ``DownloadError`` when the lock is still held after *max_wait* seconds
    (default ``DOWNLOAD_LOCK_MAX_WAIT``).
    """
    if lock_path is None:
        yield
        return
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        deadline = time.monotonic() + (DOWNLOAD_LOCK_MAX_WAIT if max_wait is None else max_wait)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise DownloadError(
                        f"timed out waiting for {os.path.basename(lock_path)}"
                    ) from None
                time.sleep(_LOCK_POLL_SECONDS)
        yield
    finally:
        os.close(fd)


def _install_verified(
    chunks: Iterable[bytes],
    dest: str,
    size_bytes: int | None,
    sha256: str | None,
    mode: int,
) -> None:
    """Write *chunks* to a temp file next to *dest*, verify, then ``os.replace`` it."""
    fd, tmp_path = tempfile.mkstemp(
        dir=os.path.dirname(dest),
        prefix=f"{DOWNLOAD_TEMP_PREFIX}{os.path.basename(dest)}.",
        suffix=".tmp",
    )
    try:
        digest = hashlib.sha256()
        received = 0
        with os.fdopen(fd, "wb") as out:
            for chunk in chunks:
                out.write(chunk)
                digest.update(chunk)
                received += len(chunk)
        if size_bytes is not None and received != size_bytes:
            raise DownloadError(f"size mismatch: expected {size_bytes} bytes, got {received}")
        if sha256 and digest.hexdigest() != sha256:
            raise DownloadError("sha256 mismatch: the file is corrupted")
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, dest)
    finally:
        with contextlib.suppress(OSError):
            os.remove(tmp_path)


def download_file(
    url: str,
    headers: dict[str, str],
    dest: str,
    *,
    size_bytes: int | None = None,
    sha256: str | None = None,
    mode: int = 0o644,
    lock: bool = False,
    reuse: bool = True,
) -> bool:
    """Stream *url* into *dest* atomically, verifying size and sha256 when recorded.

    With *lock*, a concurrent caller for the same *dest* waits and then reuses the
    verified file, unless *reuse* is False (the caller knows *dest* is stale). Returns
    False when the file was reused, True when it was downloaded; raises
    ``DownloadError`` on an HTTP error, a size or sha256 mismatch or a lock timeout.
    """
    with _file_lock(_lock_path(dest) if lock else None):
        if lock and reuse and _file_matches(dest, size_bytes, sha256):
            return False
        if size_bytes is None and not sha256:
            logger.debug("No recorded size or sha256 for %s, skipping verification", url)
        res = requests.get(
            url, headers=headers, timeout=Config.WORKER_DOWNLOAD_TIMEOUT, stream=True
        )
        with contextlib.closing(res):
            if res.status_code != 200:
                raise DownloadError(f"HTTP {res.status_code}")
            _install_verified(
                res.iter_content(chunk_size=_DOWNLOAD_CHUNK), dest, size_bytes, sha256, mode
            )
    return True


def entry_size(entry: dict[str, Any]) -> int | None:
    """Recorded size of a ``Task.files`` entry, or None when missing or invalid."""
    size = entry.get("size_bytes")
    return size if isinstance(size, int) and not isinstance(size, bool) else None


# Labels that let a worker find sandboxes a dead worker process never removed
SANDBOX_LABEL = "lavbench.sandbox"
SANDBOX_DEADLINE_LABEL = "lavbench.deadline"
SANDBOX_ATTEMPT_LABEL = "lavbench.attempt"
SANDBOX_TIME_LIMIT_LABEL = "lavbench.time_limit"
# Covers collecting outputs after the time limit
SANDBOX_ORPHAN_GRACE_SECONDS = 600
# A container never started this long after its creation was abandoned during seeding
SANDBOX_SEED_LIMIT_SECONDS = 3600


def sandbox_labels(time_limit: int | None, attempt_id: str | None = None) -> dict[str, str]:
    """Labels of a new sandbox; the volume's deadline also covers the seed copy."""
    limit = int(time_limit or Config.CELERY_TASK_TIME_LIMIT)
    deadline = int(time.time()) + SANDBOX_SEED_LIMIT_SECONDS + limit + SANDBOX_ORPHAN_GRACE_SECONDS
    labels = {
        SANDBOX_LABEL: "1",
        SANDBOX_DEADLINE_LABEL: str(deadline),
        SANDBOX_TIME_LIMIT_LABEL: str(limit),
    }
    if attempt_id:
        labels[SANDBOX_ATTEMPT_LABEL] = str(attempt_id)
    return labels


def _docker_time(value: Any) -> float | None:
    """Epoch seconds of a Docker timestamp (nanosecond ISO); None for the zero time."""
    if not isinstance(value, str) or value.startswith("0001-"):
        return None
    match = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?", value)
    if not match:
        return None
    from datetime import UTC, datetime

    moment = datetime.fromisoformat(match.group(1)).replace(tzinfo=UTC)
    return moment.timestamp() + float(match.group(2) or 0)


def _container_deadline(container: Any) -> float | None:
    """When a sandbox's run must be over: its start plus the time limit and the grace."""
    labels = container.labels or {}
    try:
        limit = int(labels.get(SANDBOX_TIME_LIMIT_LABEL, ""))
    except ValueError:
        # Labelled by an older version: its deadline label already includes the grace
        try:
            return float(labels.get(SANDBOX_DEADLINE_LABEL, ""))
        except ValueError:
            return None
    state = (container.attrs or {}).get("State") or {}
    started = _docker_time(state.get("StartedAt"))
    if started is not None:
        return started + limit + SANDBOX_ORPHAN_GRACE_SECONDS
    created = _docker_time((container.attrs or {}).get("Created"))
    if created is None:
        return None
    return created + SANDBOX_SEED_LIMIT_SECONDS + limit + SANDBOX_ORPHAN_GRACE_SECONDS


def _ended_attempts(attempts: list[str]) -> set[str]:
    """Attempts the server already ended (killed, cleared, timed out); empty without Redis."""
    from utils.cache_utils import attempt_ended_key, get_coordination_client

    r = get_coordination_client()
    if not attempts or r is None:
        return set()
    try:
        pipe = r.pipeline(transaction=False)
        for attempt in attempts:
            pipe.exists(attempt_ended_key(attempt))
        return {a for a, hit in zip(attempts, pipe.execute(), strict=True) if hit}
    except Exception as exc:
        logger.warning("Could not read ended attempts: %s", exc)
        return set()


def reap_orphaned_sandboxes(docker_client: DockerClient) -> int:
    """Remove sandboxes past their deadline or of an ended attempt; never a live run's."""
    from utils.cache_utils import get_coordination_client, sandbox_live_key

    now = time.time()
    removed = 0
    containers = docker_client.containers.list(all=True, filters={"label": SANDBOX_LABEL})
    ended = _ended_attempts(
        [
            c.labels[SANDBOX_ATTEMPT_LABEL]
            for c in containers
            if SANDBOX_ATTEMPT_LABEL in (c.labels or {})
        ]
    )
    for container in containers:
        attempt = (container.labels or {}).get(SANDBOX_ATTEMPT_LABEL)
        deadline = _container_deadline(container)
        if attempt not in ended and (deadline is None or deadline >= now):
            continue
        try:
            container.remove(force=True)
            removed += 1
        except Exception as exc:
            logger.warning("Could not remove orphaned sandbox %s: %s", container.name, exc)
            continue
        r = get_coordination_client() if attempt else None
        if r is not None:
            with contextlib.suppress(Exception):
                r.delete(sandbox_live_key(attempt))
    for volume in docker_client.volumes.list(filters={"label": SANDBOX_LABEL}):
        labels = (volume.attrs or {}).get("Labels") or {}
        try:
            expired = int(labels.get(SANDBOX_DEADLINE_LABEL, "")) < now
        except ValueError:
            expired = False
        if not expired and labels.get(SANDBOX_ATTEMPT_LABEL) not in ended:
            continue
        try:
            volume.remove(force=True)
            removed += 1
        except Exception as exc:
            logger.warning("Could not remove orphaned sandbox volume %s: %s", volume.name, exc)
    if removed:
        logger.info("Removed %s orphaned sandbox container(s) and volume(s)", removed)
    return removed


def _mark_sandbox_live(attempt_id: str | None, time_limit: int | None) -> None:
    """While this key lives, a killed run still holds its owner's active-run slot."""
    from utils.cache_utils import get_coordination_client, sandbox_live_key

    r = get_coordination_client() if attempt_id else None
    if r is None:
        return
    limit = int(time_limit or Config.CELERY_TASK_TIME_LIMIT)
    with contextlib.suppress(Exception):
        r.set(
            sandbox_live_key(attempt_id),
            "1",
            ex=SANDBOX_SEED_LIMIT_SECONDS + limit + SANDBOX_ORPHAN_GRACE_SECONDS,
        )


def _clear_sandbox_live(attempt_id: str | None) -> None:
    from utils.cache_utils import get_coordination_client, sandbox_live_key

    r = get_coordination_client() if attempt_id else None
    if r is not None:
        with contextlib.suppress(Exception):
            r.delete(sandbox_live_key(attempt_id))


def _seed_mount(volume: str, working_dir: str) -> Mount:
    # No copy-up: the image's own directory there would hand the volume root back to root
    return Mount(target=working_dir, source=volume, type="volume", no_copy=True)


def _own_seed_volume(
    docker_client: DockerClient,
    image_tag: str,
    volume: str,
    working_dir: str,
    run_kwargs: dict[str, Any],
) -> None:
    """Give the empty seed volume to the sandbox user before the run.

    Environment images do not own the working directory, and put_archive ignores the
    archive's root entry, so a short root container with only CAP_CHOWN hands it over.
    The absolute path keeps a package's console script named chown in /usr/local/bin from
    running as root.
    """
    docker_client.containers.run(
        image=image_tag,
        entrypoint=["/bin/chown", f"{SANDBOX_UID}:{SANDBOX_GID}", working_dir],
        user="0:0",
        network_mode="none",
        cap_drop=["ALL"],
        cap_add=["CHOWN"],
        security_opt=["no-new-privileges:true"],
        read_only=True,
        pids_limit=8,
        mounts=[_seed_mount(volume, working_dir)],
        labels=run_kwargs["labels"],
        remove=True,
    )


def run_command_streaming(
    docker_client: DockerClient,
    image_tag: str,
    command: list[str],
    logs_list: list[str],
    *,
    time_limit: int | None = None,
    mem_limit: str | None = None,
    cpu_count: int = 2,
    network_mode: str = "none",
    cap_drop: list[str] | None = None,
    security_opt: list[str] | None = None,
    pids_limit: int = SANDBOX_PIDS_LIMIT,
    nofile: int = SANDBOX_NOFILE,
    tmpfs: dict[str, str] | None = None,
    working_dir: str = WORKSPACE_DIR,
    seed_target: str | None = None,
    environment: dict[str, str] | None = None,
    gpu_id: str | None = None,
    seed_dir: str,
    user: str | None = None,
    read_only: bool = False,
    collect_files: list[tuple[str, str]] | None = None,
    storage_opt: dict[str, str] | None = None,
    mounts: list[Mount] | None = None,
    attempt_id: str | None = None,
) -> tuple[int, str, str, bool]:
    """Run a Docker container seeded from a host directory and stream its
    output to *logs_list* in real-time.

    The container is created (not started) and *seed_dir* is streamed into
    *seed_target* (default *working_dir*) via ``put_archive`` before starting — no host-path bind
    mount is required, so the sandbox works regardless of where the daemon
    runs. After the run, each ``(container_path, host_path)`` pair in
    *collect_files* is pulled back with ``get_archive`` and written to
    *host_path* (used to retrieve the submission output from the run's
    volume). Use :func:`run_sandbox` for the hardened entry point.

    Returns ``(returncode, stdout_str, stderr_str, is_timeout)``; raises
    ``SandboxStartError`` when the container never started.
    """
    ulimits = [
        Ulimit(name="nofile", soft=nofile, hard=nofile),
    ]

    # Only the one device the run locked, never every GPU on the host
    device_requests = (
        [DeviceRequest(device_ids=[gpu_id], capabilities=[["gpu"]])] if gpu_id else None
    )

    run_kwargs = {
        "image": image_tag,
        "command": command,
        "detach": True,
        "network_mode": network_mode,
        "cap_drop": cap_drop or ["ALL"],
        "security_opt": security_opt or ["no-new-privileges:true"],
        "pids_limit": pids_limit,
        "nano_cpus": int(cpu_count * 1e9),
        "mem_limit": mem_limit,
        "memswap_limit": mem_limit,
        "tmpfs": tmpfs or {"/tmp": "noexec,nosuid,size=128m"},  # noqa: S108
        "working_dir": working_dir,
        "environment": environment,
        "ulimits": ulimits,
        "device_requests": device_requests,
        "user": user,
        "read_only": read_only,
        "labels": sandbox_labels(time_limit, attempt_id),
    }
    if storage_opt:
        run_kwargs["storage_opt"] = storage_opt

    seed_target = seed_target or working_dir
    container: Any | None = None
    seed_volume: Any | None = None
    try:
        # Seed the sandbox through a per-run anonymous volume: the daemon
        # can't put_archive into a tmpfs on a not-yet-started container, so
        # the seed target is a disposable volume that is removed after the run
        # Tar metadata is normalized to the sandbox user (65534) with
        # world-accessible modes — the seed dir is host-owned (e.g. 0o700
        # mkdtemp) and the container runs as non-root nobody
        seed_volume = docker_client.volumes.create(labels=run_kwargs["labels"])
        _own_seed_volume(docker_client, image_tag, seed_volume.name, seed_target, run_kwargs)
        run_kwargs["mounts"] = [_seed_mount(seed_volume.name, seed_target), *(mounts or [])]
        # A sandbox without an enforceable writable-layer quota can exhaust
        # the worker host, so unsupported storage drivers fail closed
        container = docker_client.containers.create(**run_kwargs)
        _mark_sandbox_live(attempt_id, time_limit)
        with tempfile.TemporaryDirectory(prefix="lavbench-seed-") as td:
            tar_path = os.path.join(td, "seed.tar")
            with tarfile.open(tar_path, "w") as tar:
                tar.add(seed_dir, arcname=".", filter=_normalize_seed_tar_member)
            with open(tar_path, "rb") as tf:
                container.put_archive(seed_target, tf)
        container.start()
    except Exception as exc:
        if container is not None:
            with contextlib.suppress(Exception):
                container.remove(force=True)
        if seed_volume is not None:
            with contextlib.suppress(Exception):
                seed_volume.remove()
        _clear_sandbox_live(attempt_id)
        raise SandboxStartError(str(exc)) from exc

    stdout_lines: deque[str] = deque()
    stdout_chars = 0
    sink_chars = sum(len(str(item)) for item in logs_list)
    process_timeout = False
    exit_code = -1

    def stream_logs() -> None:
        nonlocal sink_chars, stdout_chars
        try:
            for chunk in container.logs(stream=True, follow=True):
                if chunk:
                    text = chunk.decode("utf-8", errors="replace")
                    for line in text.splitlines(keepends=True):
                        clean = line.rstrip("\r\n")
                        if clean:
                            clean = clean[-Config.WORKER_MAX_STDOUT_CHARS :]
                            stdout_lines.append(clean)
                            stdout_chars += len(clean)
                            while stdout_lines and stdout_chars > Config.WORKER_MAX_STDOUT_CHARS:
                                stdout_chars -= len(stdout_lines.popleft())
                            sink_line = clean[-Config.MAX_LOG_CHARS :]
                            logs_list.append(sink_line)
                            sink_chars += len(sink_line)
                            while logs_list and sink_chars > Config.MAX_LOG_CHARS:
                                sink_chars -= len(str(logs_list.pop(0)))
                                if isinstance(logs_list, StreamingLogList):
                                    logs_list.earlier_cut = True
        except Exception:
            logger.debug("Log stream ended", exc_info=True)

    t = threading.Thread(target=stream_logs, daemon=True)
    t.start()

    try:
        start_wait = time.time()
        try:
            while True:
                container.reload()
                if container.status in ("exited", "removing", "dead"):
                    break
                if time_limit and (time.time() - start_wait > time_limit):
                    container.kill()
                    process_timeout = True
                    break
                # Poll exit status at 1Hz instead of 10Hz — detecting a
                # finished container a second late is irrelevant vs. the load
                # this loop placed on the Docker daemon
                time.sleep(1.0)
        except Exception as exc:
            logs_list.append(f"Error during container execution: {exc}")
            container.kill()
            process_timeout = True

        t.join(timeout=30.0)
        if hasattr(logs_list, "flush"):
            logs_list.flush()

        try:
            result = container.wait()
            exit_code = result.get("StatusCode", -1)
        except Exception:
            exit_code = -1

        if collect_files:
            for container_path, host_path in collect_files:
                try:
                    stream, _stat = container.get_archive(container_path)
                    # Spool the bounded archive to disk so a valid large output does
                    # not require duplicate bytearray/bytes/BytesIO copies in RAM
                    with tempfile.TemporaryFile() as archive:
                        archive_size = 0
                        for chunk in stream:
                            archive_size += len(chunk)
                            if archive_size > Config.MAX_COLLECT_BUFFER_BYTES:
                                raise ValueError(
                                    f"collected archive from {container_path} exceeded "
                                    f"{Config.MAX_COLLECT_BUFFER_BYTES}-byte buffer cap"
                                )
                            archive.write(chunk)
                        archive.seek(0)
                        with tarfile.open(fileobj=archive, mode="r:") as tar:
                            for member in tar:
                                if not member.isfile():
                                    continue
                                # Per-member cap, enforced from the tar header size
                                # before any extraction
                                if member.size > Config.MAX_EXTRACT_MEMBER_BYTES:
                                    logger.warning(
                                        "Skipping oversized member %s (%d bytes) in %s",
                                        member.name,
                                        member.size,
                                        container_path,
                                    )
                                    continue
                                extracted = tar.extractfile(member)
                                if extracted is not None:
                                    os.makedirs(os.path.dirname(host_path), exist_ok=True)
                                    written = 0
                                    with open(host_path, "wb") as f:
                                        while True:
                                            block = extracted.read(1024 * 1024)
                                            if not block:
                                                break
                                            written += len(block)
                                            if written > Config.MAX_EXTRACT_MEMBER_BYTES:
                                                raise ValueError(
                                                    f"member {member.name} in {container_path} "
                                                    "exceeded "
                                                    f"{Config.MAX_EXTRACT_MEMBER_BYTES}-byte "
                                                    "extract cap"
                                                )
                                            f.write(block)
                except Exception as exc:
                    logger.warning("Could not collect %s from container: %s", container_path, exc)
    finally:
        with contextlib.suppress(Exception):
            container.kill()
        try:
            container.remove(force=True)
        except Exception:
            logger.debug("Error removing container", exc_info=True)
        if seed_volume is not None:
            with contextlib.suppress(Exception):
                seed_volume.remove()
        _clear_sandbox_live(attempt_id)

    stdout_str = "\n".join(stdout_lines)
    stderr_str = ""
    return exit_code, stdout_str, stderr_str, process_timeout


def sandbox_fits(need: dict[str, Any], size: dict[str, int], gpu_type: str | None) -> bool:
    """A sandbox of this size, on a worker with this GPU type, gives a run its whole compute.

    The run gets exactly its stage's memory and CPUs, never less, so a smaller sandbox
    refuses it instead of running it on a machine its workspace never had.
    """
    return (
        int(need["memory_gib"]) <= size["memory_gib"]
        and int(need["cpu_cores"]) <= size["cpu_cores"]
        and (not need["gpu_type"] or need["gpu_type"] == gpu_type)
    )


def run_sandbox(
    docker_client: DockerClient,
    image_tag: str,
    command: list[str],
    *,
    seed_dir: str,
    collect_files: list[tuple[str, str]],
    logs_list: list[str],
    time_limit: int | None = None,
    mem_limit: str | None = None,
    cpu_count: int = 2,
    working_dir: str = WORKSPACE_DIR,
    seed_target: str | None = None,
    environment: dict[str, str] | None = None,
    gpu_id: str | None = None,
    storage_opt: dict[str, str] | None = None,
    mounts: list[Mount] | None = None,
    attempt_id: str | None = None,
) -> tuple[int, str, str, bool]:
    """Run a command in a hardened sandbox seeded from a host directory.

    The single sanctioned entry point for sandboxed execution: applies the
    full security policy (no network, all capabilities dropped,
    no-new-privileges, pids limit, tmpfs-backed /tmp, non-root ``nobody``
    user, read-only rootfs) on top of :func:`run_command_streaming`.
    *seed_dir* is streamed into *seed_target* (default *working_dir*) via
    ``put_archive`` and each ``(container_path, host_path)`` pair in
    *collect_files* is pulled back afterwards. The only other mounts are
    read-only (*mounts*, from :func:`worker_path_mounts`).

    Returns ``(returncode, stdout_str, stderr_str, is_timeout)``.
    """
    if storage_opt is None:
        configured_storage_size = Config.WORKER_SANDBOX_STORAGE_OPT.strip()
        storage_opt = {"size": configured_storage_size} if configured_storage_size else None

    return run_command_streaming(
        docker_client,
        image_tag,
        command,
        logs_list,
        time_limit=time_limit,
        mem_limit=mem_limit,
        cpu_count=cpu_count,
        network_mode="none",
        cap_drop=["ALL"],
        security_opt=["no-new-privileges:true"],
        pids_limit=SANDBOX_PIDS_LIMIT,
        nofile=SANDBOX_NOFILE,
        tmpfs={"/tmp": "noexec,nosuid,size=128m"},  # noqa: S108
        working_dir=working_dir,
        seed_target=seed_target,
        environment=environment,
        gpu_id=gpu_id,
        user=f"{SANDBOX_UID}:{SANDBOX_GID}",
        read_only=True,
        seed_dir=seed_dir,
        collect_files=collect_files,
        storage_opt=storage_opt,
        mounts=mounts,
        attempt_id=attempt_id,
    )


MAX_LOG_LINES = Config.WORKER_MAX_LOG_LINES


class StreamingLogList(list[str]):
    """A list subclass that batches appended log lines and publishes them via SSE.

    Lines are buffered and flushed as a single pipelined batch (>=50 lines or
    100ms since the last flush) instead of one Redis round trip per line.
    """

    _BATCH_LINES = 50
    _FLUSH_INTERVAL_SECONDS = 0.1

    def __init__(self, submission_id: Any) -> None:
        super().__init__()
        self.submission_id = submission_id
        self._pending: list[str] = []
        self._last_flush: float = 0.0
        # Set once the oldest lines are dropped, so the stored log says so
        self.earlier_cut = False

    def append(self, item: str) -> None:
        super().append(item)
        if len(self) > MAX_LOG_LINES:
            self.pop(0)
            self.earlier_cut = True
        self._pending.append(str(item))
        if len(self._pending) >= self._BATCH_LINES or (
            self._pending and time.time() - self._last_flush >= self._FLUSH_INTERVAL_SECONDS
        ):
            self.flush()

    def flush(self) -> None:
        if not self._pending:
            return
        pending = self._pending
        self._pending = []
        try:
            from utils.sse_utils import publish_submission_log_batch

            publish_submission_log_batch(self.submission_id, pending)
        except Exception:
            logger.exception("[StreamingLogList Error] Failed to publish log batch to Redis")
        finally:
            self._last_flush = time.time()


def joined_log(lines: list[str]) -> str:
    """The stored text of collected log lines: the end within MAX_LOG_CHARS."""
    text = "\n".join(str(line) for line in lines if line is not None)
    return keep_log_tail(text, Config.MAX_LOG_CHARS, cut=getattr(lines, "earlier_cut", False))


class MockModel:
    """A simple dict-like object for passing metadata without a real ORM model."""

    def __init__(self, **kwargs: Any) -> None:
        for k, v in kwargs.items():
            setattr(self, k, v)


def use_worker_server_url(metadata: dict[str, Any]) -> None:
    """Prefer the worker's own MAIN_SERVER_URL: the server bakes in an address of its network."""
    worker_url = os.environ.get("MAIN_SERVER_URL", "").strip()
    if worker_url:
        metadata["main_server_url"] = worker_url


def report_task_problem(
    task_id: str, worker_metadata: dict[str, Any], problem_codes: list[str]
) -> None:
    """Record problem codes on a task, so its submissions are refused until it is fixed."""
    main_server_url = str(worker_metadata.get("main_server_url") or "")
    if not task_id or not main_server_url or not problem_codes:
        return
    try:
        requests.post(
            f"{main_server_url.rstrip('/')}/api/worker/tasks/{task_id}/report-problem",
            json={"problem_codes": problem_codes},
            headers=worker_request_headers(worker_metadata, "report_problem"),
            timeout=10,
        )
    except Exception:
        logger.debug("Failed to report a problem of task %s", task_id)


def report_status_to_server(
    metadata: dict[str, Any],
    status: str,
    detailed_status: str,
    logs: str | list[str] | None = None,
    execution_time_ms: int | None = None,
    gpu_node: str | None = None,
    hf_ready: bool = False,
    failure_code: str | None = None,
    max_retries: int = Config.WORKER_REPORT_MAX_RETRIES,
    backoff_factor: int = 2,
) -> bool:
    """POST a run's progress or failure to the main server with exponential backoff retry."""
    if "main_server_url" not in metadata:
        return False

    submission_id = metadata.get("submission_id", "unknown")
    url = f"{metadata['main_server_url']}/api/worker/report/{submission_id}"

    payload: dict[str, Any] = {"status": status, "detailed_status": detailed_status}
    if logs is not None:
        if isinstance(logs, list):
            payload["logs"] = joined_log(logs)
        else:
            payload["logs"] = str(logs)
    if execution_time_ms is not None:
        payload["execution_time_ms"] = execution_time_ms
    if gpu_node is not None:
        payload["gpu_node"] = gpu_node
    if hf_ready:
        payload["hf_ready"] = True
    if failure_code is not None:
        payload["failure_code"] = failure_code

    for attempt in range(max_retries):
        try:
            headers = worker_request_headers(metadata, "report_submission")
            headers["Content-Type"] = "application/json"
            res = requests.post(
                url, json=payload, headers=headers, timeout=Config.WORKER_REPORT_TIMEOUT
            )
            if res.status_code == 200:
                return True
            if res.status_code == 404:
                logger.warning(
                    "Submission %s not found on server (404) — stopping retries",
                    submission_id,
                )
                return False
            logger.warning(
                "Server returned status %s for report attempt %s",
                res.status_code,
                attempt + 1,
            )
        except Exception as e:
            logger.warning(
                "Error reporting progress to server (attempt %s/%s): %s",
                attempt + 1,
                max_retries,
                e,
            )

        if attempt < max_retries - 1:
            sleep_time = backoff_factor**attempt
            time.sleep(sleep_time)

    return False


def _assets_manifest_path(task_id: Any) -> str:
    """Path of the per-task asset manifest, kept outside the data dir that runs copy."""
    return os.path.join(Config.TASK_CACHE_DIR, f"task_{task_id}", ".assets.json")


def _read_assets_manifest(task_id: Any) -> dict[str, Any]:
    try:
        with open(_assets_manifest_path(task_id)) as f:
            data: dict[str, Any] = json.load(f)
            return data
    except (OSError, ValueError):
        return {}


def _update_assets_manifest(task_id: Any, mutate: Callable[[dict[str, Any]], None]) -> bool:
    """Apply *mutate* to the manifest under its lock and write it atomically.

    Returns False when the update failed; the cached files are still verified, so the
    next sync only re-checks them.
    """
    path = _assets_manifest_path(task_id)
    lock_path = os.path.join(os.path.dirname(path), ".locks", "assets-manifest.lock")
    try:
        with _file_lock(lock_path, max_wait=_MANIFEST_LOCK_MAX_WAIT):
            manifest = _read_assets_manifest(task_id)
            mutate(manifest)
            fd, tmp_path = tempfile.mkstemp(
                dir=os.path.dirname(path), prefix=".assets.", suffix=".tmp"
            )
            try:
                with os.fdopen(fd, "w") as f:
                    json.dump(manifest, f)
                os.replace(tmp_path, path)
            finally:
                with contextlib.suppress(OSError):
                    os.remove(tmp_path)
    except (OSError, DownloadError) as e:
        logger.warning("Could not update the asset manifest of task %s: %s", task_id, e)
        return False
    return True


def sync_task_files_to_assets_cache(metadata: dict[str, Any], logs: list[str]) -> bool:
    """Synchronize task resource files into the persistent host-side cache.

    The cache lives at ``TASK_CACHE_DIR/task_{id}/data``; the runner snapshots
    it into each run (``/competition/<folder>`` and ``/workspace/<folder>``) at
    launch, so in-flight runs keep the files they started with even when a rebuild
    re-syncs the cache mid-run.
    Files are only transferred when the server-side ``saved_name`` differs from
    the cached one (uploads are stored under unique saved names, so a replaced
    file has a new saved name).

    Returns True when the cache is current; False when any download failed.
    """
    if not metadata.get("main_server_url"):
        return True
    task_id = metadata.get("task_id")
    if not task_id:
        return True
    files_list = metadata.get("task_files", []) or []
    # Hidden files (labels, the baseline submission) never reach the sandbox
    expected = [f for f in files_list if task_file_visibility(f) == "public"]
    expected_map = {f.get("filename", ""): f for f in expected}

    cache_dir = os.path.join(Config.TASK_CACHE_DIR, f"task_{task_id}", "data")
    os.makedirs(cache_dir, exist_ok=True)

    cached = _read_assets_manifest(task_id).get("files", {})

    # Prune cache entries no longer part of the task (deleted uploads must not
    # keep being served to students until the image is rebuilt)
    pruned = [fn for fn in cached if fn not in expected_map]
    for fn in pruned:
        with contextlib.suppress(OSError):
            os.remove(os.path.join(cache_dir, os.path.basename(fn)))

    to_download: list[tuple[dict[str, Any], bool]] = []
    for fn, ent in expected_map.items():
        safe_name = os.path.basename(fn)
        path = os.path.join(cache_dir, safe_name)
        meta = cached.get(fn)
        if meta and meta.get("saved_name") == ent.get("saved_name", fn) and os.path.isfile(path):
            continue
        # A different saved_name means the cached copy is stale: no point hashing it
        to_download.append((ent, not meta))

    if to_download:
        logs.append(f"Syncing {len(to_download)} task file(s) into the asset cache...")
        main_server_url = metadata["main_server_url"]
        all_ok = True
        synced: dict[str, dict[str, Any]] = {}
        for ent, reuse in to_download:
            filename = ent.get("filename", "")
            saved_name = ent.get("saved_name", filename)
            safe_name = os.path.basename(filename)
            url = f"{main_server_url}/api/worker/tasks/{task_id}/files/{filename}"
            dest_file = os.path.join(cache_dir, safe_name)
            try:
                logs.append(f"Downloading task file '{filename}' from server...")
                # A worker token's nonce is single-use, so each download signs its own
                download_file(
                    url,
                    worker_request_headers(metadata, "task_file"),
                    dest_file,
                    size_bytes=entry_size(ent),
                    sha256=ent.get("sha256"),
                    lock=True,
                    reuse=reuse,
                )
                synced[filename] = {
                    "saved_name": saved_name,
                    "size": os.path.getsize(dest_file),
                }
                logs.append(f"Downloaded task file '{filename}' successfully.")
            except Exception as e:
                logs.append(f"Error downloading task file '{filename}': {e!s}")
                all_ok = False

        def _merge(manifest: dict[str, Any]) -> None:
            files = manifest.setdefault("files", {})
            for fn in pruned:
                files.pop(fn, None)
            files.update(synced)

        _update_assets_manifest(task_id, _merge)
        return all_ok

    logs.append(f"Task files up-to-date in cache (task_{task_id}: {len(expected)} file(s))")
    return True


def run_stale_dir_sweep(max_age_hours: int = 24, logs: list[str] | None = None) -> int:
    """Remove abandoned task execution directories under the workspace root.

    Submission temp dirs are normally removed in a ``finally`` block, but a
    killed/restarted worker can leave them behind. Directories not modified in
    the last ``max_age_hours`` are considered abandoned and removed. Only
    directory entries are considered — loose files are left alone.

    Returns the number of directories removed.
    """
    workspace_root = Config.LAVBENCH_WORKSPACE_DIR
    if not workspace_root or not os.path.isdir(workspace_root):
        return 0
    cutoff = time.time() - max_age_hours * 3600
    removed = 0
    for entry in os.scandir(workspace_root):
        if not entry.is_dir():
            continue
        try:
            st = entry.stat()
        except OSError:
            continue
        if st.st_mtime <= cutoff:
            if logs is not None:
                stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(st.st_mtime))
                logs.append(f"Removing stale task dir {entry.name} (last modified {stamp})")
            shutil.rmtree(entry.path, ignore_errors=True)
            removed += 1
    if removed and logs is not None:
        logs.append(f"Swept {removed} stale directory(ies) from workspace.")
    return removed


# ── Hugging Face cache ──

HF_LAST_USED = ".last-used"
HF_TEMP_PREFIXES = (".extract-", ".trash-", DOWNLOAD_TEMP_PREFIX)
HF_TEMP_MAX_AGE_SECONDS = 86400
_CONTAINER_ID_RE = re.compile(r"/containers/([0-9a-f]{64})/")
# Docker creates this file in every container it starts
DOCKERENV = "/.dockerenv"
# Free space left after an HF ZIP is downloaded and extracted, for the run's own files
HF_FREE_SPACE_MARGIN_BYTES = 1024**3


class HfCacheError(RuntimeError):
    """The task's Hugging Face data could not be fetched, extracted or mounted (a platform
    failure); ``task_problem`` marks a fault of the task's data rather than of this worker."""

    def __init__(self, message: str, *, task_problem: bool = False) -> None:
        super().__init__(message)
        self.task_problem = task_problem


def ensure_hf_space(root: str, needed: int) -> None:
    """Free space for a download and its extracted files; when short, the unused-cache sweep
    runs first. Raises ``HfCacheError``, a fault of this worker, when it is still short."""
    if shutil.disk_usage(root).free >= needed:
        return
    run_hf_cache_sweep()
    free = shutil.disk_usage(root).free
    if free >= needed:
        return
    from utils.error_utils import format_size

    logger.error(
        "Worker disk full: %s free in %s, %s needed for Hugging Face data",
        format_size(free),
        root,
        format_size(needed),
    )
    raise HfCacheError(f"worker disk full: {format_size(free)} free, {format_size(needed)} needed")


def _hf_lock(sha256: str) -> str:
    return os.path.join(Config.HF_CACHE_DIR, ".locks", f"{sha256}.lock")


def _touch(path: str) -> None:
    with open(path, "a"):
        os.utime(path)


def ensure_hf_cache(
    sha256: str,
    size_bytes: int | None,
    unpacked_bytes: int | None,
    logs: list[str],
    *,
    metadata: dict[str, Any],
) -> str:
    """``HF_CACHE_DIR/<sha256>/`` with the ZIP's visible files, fetched and extracted once.

    The ZIP comes from the server, is checked against its sha256 and size, extracted into
    a temp dir and renamed into place under a per-hash lock. Raises ``HfCacheError``.
    """
    if not hf_zip.SHA256_RE.fullmatch(sha256):
        raise HfCacheError("invalid sha256", task_problem=True)
    root = Config.HF_CACHE_DIR
    final = os.path.join(root, sha256)
    # Another run may be fetching the same ZIP; it gets the same preparation budget
    wait = hf_prep_seconds(size_bytes) if size_bytes else DOWNLOAD_LOCK_MAX_WAIT
    try:
        os.makedirs(root, exist_ok=True)
        with contextlib.ExitStack() as stack:
            try:
                stack.enter_context(_file_lock(_hf_lock(sha256), max_wait=wait))
            except DownloadError as exc:
                raise HfCacheError(str(exc)) from exc
            if os.path.isdir(final):
                _touch(os.path.join(final, HF_LAST_USED))
                logs.append("Hugging Face data is cached on this worker.")
                return final
            # The ZIP and its extracted files share the cache disk until the ZIP is removed
            unpacked = unpacked_bytes if unpacked_bytes is not None else size_bytes or 0
            ensure_hf_space(root, (size_bytes or 0) + unpacked + HF_FREE_SPACE_MARGIN_BYTES)
            zip_path = os.path.join(root, f"{DOWNLOAD_TEMP_PREFIX}{sha256}.zip")
            temp_dir = tempfile.mkdtemp(prefix=f".extract-{sha256[:12]}-", dir=root)
            try:
                logs.append("Downloading the task's Hugging Face data...")
                url = f"{metadata.get('main_server_url')}/api/worker/hf-zip/{sha256}"
                download_file(
                    url,
                    worker_request_headers(metadata, "hf_zip"),
                    zip_path,
                    size_bytes=size_bytes,
                    sha256=sha256,
                    mode=0o600,
                )
                limit = unpacked_bytes if unpacked_bytes is not None else Config.HF_ZIP_MAX_BYTES
                written = hf_zip.extract(zip_path, temp_dir, limit)
                # The sandbox user (65534) reads the mounted folders
                os.chmod(temp_dir, 0o755)  # noqa: S103
                _touch(os.path.join(temp_dir, HF_LAST_USED))
                os.rename(temp_dir, final)
            finally:
                shutil.rmtree(temp_dir, ignore_errors=True)
                with contextlib.suppress(OSError):
                    os.remove(zip_path)
    except HfCacheError:
        raise
    except (DownloadError, hf_zip.HfZipError, requests.RequestException) as exc:
        raise HfCacheError(str(exc), task_problem=True) from exc
    except OSError as exc:
        # A full or unwritable cache disk is this worker's fault, not the task's
        raise HfCacheError(str(exc)) from exc
    logs.append(f"Extracted the Hugging Face data ({written} bytes).")
    return final


def _own_container_id() -> str | None:
    """The id in the source of this container's ``/etc/hostname`` bind mount.

    Docker writes that file under ``containers/<id>/``; other mountinfo lines may name
    other containers (for example a mounted Docker data root), so only this one counts.
    """
    with contextlib.suppress(OSError), open("/proc/self/mountinfo") as info:
        for line in info:
            fields = line.split()
            if len(fields) > 4 and fields[4] == "/etc/hostname":
                match = _CONTAINER_ID_RE.search(fields[3])
                return match.group(1) if match else None
    return None


def _own_container_mounts(docker_client: DockerClient) -> list[dict[str, Any]] | None:
    """The mounts of the container this worker runs in; None when it runs on the host.

    Raises ``SandboxStartError`` in a container that cannot be identified or inspected,
    since its own paths mean nothing to the daemon.
    """
    container_id = _own_container_id()
    if container_id is None:
        if os.path.exists(DOCKERENV):
            raise SandboxStartError("the worker container could not be identified")
        return None
    try:
        mounts: list[dict[str, Any]] = docker_client.containers.get(container_id).attrs["Mounts"]
    except Exception as exc:
        raise SandboxStartError(
            f"the worker container {container_id[:12]} could not be inspected"
        ) from exc
    return mounts


def worker_path_mounts(docker_client: DockerClient, paths: list[tuple[str, str]]) -> list[Mount]:
    """Read-only sandbox mounts of worker paths, given as ``(worker path, sandbox target)``.

    A worker in a container reaches the daemon through its socket, so each source is the
    volume behind the path with a subpath (or the host path of a bind mount); a worker on
    the host binds its own path. Raises ``SandboxStartError`` when no mount holds a path.
    """
    own_mounts = _own_container_mounts(docker_client)
    mounts = []
    for path, target in paths:
        real = os.path.realpath(path)
        backing = None
        for mount in own_mounts or []:
            destination = str(mount.get("Destination") or "")
            covers = destination and (real == destination or real.startswith(destination + "/"))
            if covers and (backing is None or len(destination) > len(str(backing["Destination"]))):
                backing = mount
        if own_mounts is None:
            mounts.append(Mount(target, real, type="bind", read_only=True))
            continue
        if backing is None:
            raise SandboxStartError(f"no mount of the worker container holds {real}")
        relative = os.path.relpath(real, str(backing["Destination"]))
        if backing.get("Type") == "volume":
            subpath = None if relative == "." else relative
            mounts.append(
                Mount(target, backing["Name"], type="volume", read_only=True, subpath=subpath)
            )
        else:
            source = os.path.join(str(backing["Source"]), relative)
            mounts.append(Mount(target, os.path.normpath(source), type="bind", read_only=True))
    return mounts


def hf_sandbox_mounts(docker_client: DockerClient, cache_dir: str) -> list[Mount]:
    """One hash's ``models/`` and ``datasets/``, read-only at ``/competition/<name>`` as in a
    workspace, and ``models/`` also at ``/workspace/models`` so ``../models/...`` resolves from
    the task folder. ``/workspace/datasets`` is the run's writable skeleton (``link_tree``).
    """
    paths = []
    for name in hf_zip.HF_ROOTS:
        folder = os.path.join(cache_dir, name)
        if os.path.isdir(folder):
            paths.append((folder, f"{COMPETITION_DIR}/{name}"))
            if name != hf_zip.HF_DATASETS:
                paths.append((folder, f"{WORKSPACE_DIR}/{name}"))
    try:
        return worker_path_mounts(docker_client, paths)
    except SandboxStartError as exc:
        raise HfCacheError(str(exc)) from exc


def run_hf_cache_sweep(logs: list[str] | None = None) -> int:
    """Remove HF caches unused for ``HF_CACHE_UNUSED_DAYS`` and stale partial files."""
    root = Config.HF_CACHE_DIR
    if not root or not os.path.isdir(root):
        return 0
    now = time.time()
    cutoff = now - Config.HF_CACHE_UNUSED_DAYS * 86400
    removed = 0
    for entry in os.scandir(root):
        name = entry.name
        if name.startswith(HF_TEMP_PREFIXES):
            with contextlib.suppress(OSError):
                if entry.stat(follow_symlinks=False).st_mtime < now - HF_TEMP_MAX_AGE_SECONDS:
                    if entry.is_dir(follow_symlinks=False):
                        shutil.rmtree(entry.path, ignore_errors=True)
                    else:
                        os.remove(entry.path)
            continue
        if not hf_zip.SHA256_RE.fullmatch(name) or not entry.is_dir(follow_symlinks=False):
            continue
        try:
            # A run holds the lock while it touches the marker, so a cache in use is never taken
            with _file_lock(_hf_lock(name), max_wait=0):
                marker = os.path.join(entry.path, HF_LAST_USED)
                used = os.path.getmtime(marker if os.path.exists(marker) else entry.path)
                if used >= cutoff:
                    continue
                trash = tempfile.mkdtemp(prefix=".trash-", dir=root)
                os.rename(entry.path, os.path.join(trash, name))
        except (OSError, DownloadError):
            continue
        shutil.rmtree(trash, ignore_errors=True)
        removed += 1
        if logs is not None:
            logs.append(f"Removed the unused Hugging Face cache {name[:12]}")
    return removed
