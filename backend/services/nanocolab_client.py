"""Server-side client for the nanoColab /v1 API."""

from __future__ import annotations

import base64
import binascii
import contextlib
import email.utils
import hashlib
import logging
import math
import os
import random
import re
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import IO, Any
from urllib.parse import quote, urlsplit

import requests
from flask import has_request_context

from config import Config
from utils.cache_utils import circuit_record, circuit_wait

logger = logging.getLogger(__name__)

RETRY_STATUS = frozenset({502, 503, 504})
# An edge rate limit answers 429 without a problem body; it means busy, as a 503 would
BUSY_STATUS = 429
# Conflicts that clear when the other request finishes: one more attempt after Retry-After
RETRY_ONCE_CODES = frozenset({"CONCURRENT_UPDATE", "IDEMPOTENCY_REQUEST_IN_PROGRESS"})
CIRCUIT_KEY = "nanocolab:circuit"
# Exports have their own breaker, so a failing export path never pauses launches
EXPORT_CIRCUIT_KEY = "nanocolab:circuit:export"
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
UPLOAD_READ_TIMEOUT_SECONDS = 600.0
EXPORT_CHUNK = 1024 * 1024
WORKSPACE_PAGE = 1000
IDEMPOTENCY_KEY = re.compile(r"[\x20-\x7e]{1,255}")
# Every scope LavBench's key needs for the calls below; stop with a block needs manage
REQUIRED_SCOPES = frozenset(
    {
        "assets:write",
        "images:write",
        "events:read",
        "events:write",
        "workspaces:launch",
        "workspaces:read",
        "workspaces:manage",
        "workspaces:staff-access",
        "workspaces:export",
    }
)
STAFF = "STAFF"
STUDENT = "STUDENT"
SYSTEM = "SYSTEM"
_SHA256_DIGEST = re.compile(r"(?:^|,)\s*sha-256=:([A-Za-z0-9+/=]+):")
_rng = random.SystemRandom()
# A bulkhead per process; gevent patches threading before the web app imports this module
_slots = threading.BoundedSemaphore(max(1, Config.NANOCOLAB_MAX_CONCURRENT_CALLS))


class NanoColabError(Exception):
    """A nanoColab call failed; ``message`` is nanoColab's reason, safe for admins only.

    ``code`` is the RFC 9457 problem code and ``problem`` the whole problem body.
    """

    def __init__(
        self,
        status: int,
        message: str = "",
        retry_after: int | None = None,
        code: str | None = None,
        problem: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(f"nanoColab returned status {status}")
        self.status = status
        self.message = message
        self.retry_after = retry_after
        self.code = code
        self.problem = problem or {}


class NanoColabUnavailableError(NanoColabError):
    """nanoColab could not be reached or answered 5xx."""


class NanoColabBusyError(NanoColabUnavailableError):
    """LavBench did not call: the circuit is open or this process runs enough calls already."""


class ExportIntegrityError(NanoColabError):
    """An exported file ended early or did not match its announced size or sha256."""

    def __init__(self, message: str) -> None:
        super().__init__(502, message)


class CommitmentMismatchError(NanoColabError):
    """nanoColab announced another size or sha256 than the submission committed."""

    def __init__(self) -> None:
        super().__init__(409, "The file differs from the committed one")


def repr_digest_sha256(header: str) -> str | None:
    """The hex sha-256 of an RFC 9530 ``Repr-Digest`` header, or None."""
    found = _SHA256_DIGEST.search(header or "")
    if not found:
        return None
    try:
        raw = base64.b64decode(found.group(1), validate=True)
    except (binascii.Error, ValueError):
        return None
    return raw.hex() if len(raw) == 32 else None


def url_allowed(url: str, allow_insecure_http: bool) -> bool:
    """HTTPS everywhere; plain http only to a local host when the dev flag is on."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return False
    if parts.username or parts.password or not host:
        return False
    if parts.scheme == "https":
        return True
    return parts.scheme == "http" and allow_insecure_http and host in LOCAL_HOSTS


def detail_message(problem: dict[str, Any]) -> str:
    """One sentence from a problem: its ``detail``, plus the fields it names."""
    detail = problem.get("detail")
    message = detail if isinstance(detail, str) else ""
    fields = problem.get("fields")
    if isinstance(fields, list) and fields:
        message = f"{message} ({', '.join(str(f) for f in fields)})"
    return message[:500]


def parse_retry_after(value: str, now: datetime | None = None) -> int | None:
    """Seconds from a ``Retry-After`` header in either RFC 9110 form: delay-seconds or a date."""
    value = (value or "").strip()
    if value.isdigit():
        return int(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    seconds = (when - (now or datetime.now(UTC))).total_seconds()
    return max(1, math.ceil(seconds))


def _problem(response: requests.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _error_from(response: requests.Response) -> NanoColabError:
    problem = _problem(response)
    code = problem.get("code")
    retry_after = parse_retry_after(response.headers.get("Retry-After", ""))
    member = problem.get("retry_after_seconds")
    if retry_after is None and type(member) is int and member > 0:
        retry_after = member
    status = response.status_code
    if status == BUSY_STATUS and retry_after is None:
        retry_after = Config.NANOCOLAB_BUSY_RETRY_SECONDS
    error_class = (
        NanoColabUnavailableError if status >= 500 or status == BUSY_STATUS else NanoColabError
    )
    return error_class(
        status,
        detail_message(problem),
        retry_after,
        code=code if isinstance(code, str) else None,
        problem=problem,
    )


def backoff_delay(retry: int) -> float:
    """Full-jitter exponential backoff (AWS Architecture Blog): 0 to base * 2 ** retry."""
    return _rng.uniform(0, Config.NANOCOLAB_RETRY_BASE_SECONDS * 2**retry)


def _retryable(exc: NanoColabUnavailableError) -> bool:
    # A Retry-After goes back to the caller instead of being slept on
    return exc.retry_after is None and exc.status in RETRY_STATUS


def _retry_delay(exc: NanoColabError, failures: int) -> float | None:
    """How long to wait before the next attempt, or None when this error is final."""
    if exc.code in RETRY_ONCE_CODES:
        return float(exc.retry_after or 1) if failures == 1 else None
    if isinstance(exc, NanoColabUnavailableError) and _retryable(exc):
        return backoff_delay(failures - 1)
    return None


def _record(key: str, error: NanoColabError | None) -> None:
    # Only an unanswered call or a 5xx without Retry-After counts against nanoColab
    failed = isinstance(error, NanoColabUnavailableError) and error.retry_after is None
    circuit_record(
        key,
        not failed,
        threshold=Config.NANOCOLAB_BREAKER_FAILURES,
        window=Config.NANOCOLAB_BREAKER_WINDOW_SECONDS,
        cooldown=Config.NANOCOLAB_BREAKER_COOLDOWN_SECONDS,
    )


@contextlib.contextmanager
def _guarded(key: str) -> Iterator[None]:
    """Hold a call slot, refuse at once while the circuit ``key`` is open, and record the
    outcome."""
    if not _slots.acquire(blocking=False):
        raise NanoColabBusyError(
            503, "Too many nanoColab calls are in progress", Config.NANOCOLAB_BUSY_RETRY_SECONDS
        )
    try:
        wait = circuit_wait(key, Config.NANOCOLAB_BREAKER_COOLDOWN_SECONDS)
        if wait > 0:
            raise NanoColabBusyError(503, "nanoColab keeps failing; calls are paused", wait)
        try:
            yield
        except NanoColabError as exc:
            _record(key, exc)
            raise
        _record(key, None)
    finally:
        _slots.release()


def read_api_key(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        logger.error("Cannot read NANOCOLAB_API_KEY_FILE")
        return ""


class _ProgressReader:
    """File wrapper that reports how many bytes requests has sent."""

    def __init__(self, handle: IO[bytes], size: int, progress: Callable[[int], None]) -> None:
        self._handle = handle
        self._size = size
        self._sent = 0
        self._progress = progress

    def __len__(self) -> int:
        return self._size

    def read(self, amount: int = -1) -> bytes:
        chunk = self._handle.read(amount)
        self._sent += len(chunk)
        self._progress(self._sent)
        return chunk


@dataclass(frozen=True)
class Answer:
    """A 2xx or 304 answer: its status, headers and JSON object body."""

    status: int
    headers: Mapping[str, str]
    body: dict[str, Any]


def idempotency_header(key: str) -> str:
    """The key as an RFC 9651 sf-string, the Idempotency-Key header's syntax."""
    if not IDEMPOTENCY_KEY.fullmatch(key):
        raise ValueError("An Idempotency-Key is 1 to 255 printable ASCII characters")
    return '"' + key.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _new_session() -> requests.Session:
    session = requests.Session()
    # A pooled connection for every call slot, so concurrent calls reuse their TLS sessions
    adapter = requests.adapters.HTTPAdapter(
        pool_maxsize=max(1, Config.NANOCOLAB_MAX_CONCURRENT_CALLS)
    )
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


# (pid, session): one connection pool per process; a forked worker child builds its own
_session: tuple[int, requests.Session] | None = None


def process_session() -> requests.Session:
    global _session
    if _session is None or _session[0] != os.getpid():
        _session = (os.getpid(), _new_session())
    return _session[1]


@dataclass
class NanoColabClient:
    base_url: str
    api_key: str
    timeout: float
    allow_insecure_http: bool = False
    session: requests.Session = field(default_factory=process_session)

    @classmethod
    def from_config(cls) -> NanoColabClient | None:
        """Build the client, or None when the integration is off or misconfigured."""
        if not Config.NANOCOLAB_API_URL:
            return None
        if not url_allowed(Config.NANOCOLAB_API_URL, Config.NANOCOLAB_ALLOW_INSECURE_HTTP):
            logger.error("NANOCOLAB_API_URL must use https")
            return None
        api_key = read_api_key(Config.NANOCOLAB_API_KEY_FILE)
        if not api_key:
            return None
        return cls(
            Config.NANOCOLAB_API_URL,
            api_key,
            Config.NANOCOLAB_TIMEOUT_SECONDS,
            Config.NANOCOLAB_ALLOW_INSECURE_HTTP,
        )

    def _once(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None,
        timeout: float,
        headers: Mapping[str, str],
    ) -> Answer:
        try:
            response = self.session.request(
                method,
                f"{self.base_url}{path}",
                json=body,
                headers={"Authorization": f"Bearer {self.api_key}", **headers},
                timeout=timeout,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            logger.warning("nanoColab %s %s failed: %s", method, path, type(exc).__name__)
            raise NanoColabUnavailableError(503, "nanoColab is unreachable") from None
        if response.status_code == 304:
            return Answer(304, response.headers, {})
        if response.status_code >= 300:
            error = _error_from(response)
            logger.warning(
                "nanoColab %s %s returned %s %s: %s",
                method,
                path,
                error.status,
                error.code,
                error.message,
            )
            raise error
        try:
            payload = response.json()
        except ValueError:
            raise NanoColabUnavailableError(502, "nanoColab sent an invalid response") from None
        if not isinstance(payload, dict):
            raise NanoColabUnavailableError(502, "nanoColab sent an invalid response")
        return Answer(response.status_code, response.headers, payload)

    def _send(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        retry: bool,
        circuit: str = CIRCUIT_KEY,
    ) -> Answer:
        """Every attempt and backoff fits in one deadline, so a timeout leaves no retry.

        Only background jobs wait and retry; a web request answers at once with the
        Retry-After it got. The headers, an Idempotency-Key included, are the same on every
        attempt.
        """
        deadline = time.monotonic() + self.timeout
        attempts = max(1, Config.NANOCOLAB_MAX_ATTEMPTS) if retry else 1
        failures = 0
        with _guarded(circuit):
            while True:
                try:
                    return self._once(
                        method, path, body, deadline - time.monotonic(), headers or {}
                    )
                except NanoColabError as exc:
                    failures += 1
                    delay = _retry_delay(exc, failures) if failures < attempts else None
                    if delay is None or time.monotonic() + delay >= deadline:
                        raise
                    # No request waits: the page gets the answer and its Retry-After now
                    if has_request_context():
                        raise
                    time.sleep(delay)

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        retry: bool,
        circuit: str = CIRCUIT_KEY,
    ) -> dict[str, Any]:
        return self._send(
            method, path, body=body, headers=headers, retry=retry, circuit=circuit
        ).body

    def limits(self, etag: str | None = None) -> tuple[dict[str, Any] | None, str | None]:
        """Every bound nanoColab enforces, and its ETag; None while ``etag`` is still current."""
        headers = {"If-None-Match": etag} if etag else {}
        answer = self._send("GET", "/v1/limits", headers=headers, retry=True)
        tag = answer.headers.get("ETag") or etag
        return (None if answer.status == 304 else answer.body), tag

    def catalog(self) -> dict[str, Any]:
        """Workspace images; the compute profiles come from ``limits``."""
        body = self._request("GET", "/v1/images", retry=True)
        return {"images": [image for image in body.get("images") or [] if isinstance(image, dict)]}

    def request_image(self, base_image_id: str, lock: str, name: str, actor: str) -> dict[str, Any]:
        """Queue a build of a Python base plus a hashed lock; a repeat returns the same image."""
        body = {"base_image_id": base_image_id, "lock": lock, "name": name[:100], "actor": actor}
        return self._request("POST", "/v1/images", body=body, retry=True)

    def get_image(self, image_id: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/images/{quote(image_id, safe='')}", retry=True)

    def start_asset_upload(self, version: str, size_bytes: int, sha256: str) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/v1/assets/{version}/uploads",
            body={"size_bytes": size_bytes, "sha256": sha256},
            retry=True,
        )

    def upload_asset(
        self, target: dict[str, Any], path: str, progress: Callable[[int], None]
    ) -> None:
        """PUT the package to the signed URL with the grant's headers, which the URL signs."""
        url = str(target.get("url") or "")
        if target.get("method", "PUT") != "PUT" or not url_allowed(url, self.allow_insecure_http):
            raise NanoColabError(502, "The storage upload URL is not an allowed HTTPS URL")
        headers = {str(k): str(v) for k, v in (target.get("headers") or {}).items()}
        names = {name.lower() for name in headers}
        if "authorization" in names:
            raise NanoColabError(502, "The storage upload URL must not carry credentials")
        size = os.path.getsize(path)
        try:
            with open(path, "rb") as handle:
                response = self.session.put(
                    url,
                    data=_ProgressReader(handle, size, progress),
                    headers=headers,
                    timeout=(self.timeout, UPLOAD_READ_TIMEOUT_SECONDS),
                    allow_redirects=False,
                )
        except requests.RequestException as exc:
            logger.warning("Environment package upload failed: %s", type(exc).__name__)
            raise NanoColabUnavailableError(503, "The package upload failed") from None
        # A grant with If-None-Match: * answers 412 when an earlier attempt already stored the ZIP
        if response.status_code == 412 and "if-none-match" in names:
            return
        if response.status_code >= 300:
            logger.warning("Environment package upload returned %s", response.status_code)
            raise _error_from(response)

    def complete_asset_upload(self, version: str) -> dict[str, Any]:
        return self._request("POST", f"/v1/assets/{version}/complete", retry=True)

    def get_asset(self, version: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/assets/{version}", retry=True)

    def put_event(self, external_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("PUT", f"/v1/events/{external_id}", body=payload, retry=True)

    def get_readiness(self, external_id: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/events/{external_id}/readiness", retry=True)

    def ensure_workspace(self, external_id: str, external_user_id: str) -> dict[str, Any]:
        return self._request(
            "PUT", f"/v1/events/{external_id}/workspaces/{external_user_id}", retry=True
        )

    def ensure_roster(
        self, external_id: str, external_user_ids: list[str], actor: str
    ) -> dict[str, Any]:
        """Create the workspace records of these students; repeating a batch changes nothing."""
        return self._request(
            "POST",
            f"/v1/events/{external_id}/workspaces",
            body={
                "users": [{"external_user_id": user} for user in external_user_ids],
                "actor": actor,
                "actor_role": SYSTEM,
            },
            retry=True,
        )

    def list_workspaces(self, external_id: str) -> dict[str, Any]:
        """Every workspace of the event with its live state, all pages joined."""
        rows: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            query = f"limit={WORKSPACE_PAGE}" + (f"&cursor={quote(cursor)}" if cursor else "")
            page = self._request("GET", f"/v1/events/{external_id}/workspaces?{query}", retry=True)
            rows.extend(row for row in page.get("workspaces") or [] if isinstance(row, dict))
            next_cursor = page.get("next_cursor")
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor == cursor:
                return {**page, "workspaces": rows, "next_cursor": None}
            cursor = next_cursor

    def launch(self, workspace_id: str, external_user_id: str) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/v1/workspaces/{workspace_id}/launch",
            body={"external_user_id": external_user_id},
            retry=False,
        )

    def stop_workspace(
        self,
        workspace_id: str,
        external_user_id: str,
        actor: str,
        actor_role: str,
        reason: str | None = None,
        block: bool = False,
    ) -> dict[str, Any]:
        """Stop the server and keep the disk; ``block`` also keeps it closed until released."""
        return self._request(
            "POST",
            f"/v1/workspaces/{workspace_id}/stop",
            body={
                "external_user_id": external_user_id,
                "actor": actor,
                "actor_role": actor_role,
                "reason": reason,
                "block": block,
            },
            retry=True,
        )

    def release_workspace(
        self, workspace_id: str, external_user_id: str, actor: str, reason: str | None = None
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/v1/workspaces/{workspace_id}/release",
            body={
                "external_user_id": external_user_id,
                "actor": actor,
                "actor_role": STAFF,
                "reason": reason,
            },
            retry=True,
        )

    def restart_workspace(
        self,
        workspace_id: str,
        external_user_id: str,
        actor: str,
        actor_role: str,
        idempotency_key: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Queue a restart; the key makes the backoff retries of this one action safe."""
        return self._request(
            "POST",
            f"/v1/workspaces/{workspace_id}/restart",
            body={
                "external_user_id": external_user_id,
                "actor": actor,
                "actor_role": actor_role,
                "reason": reason,
            },
            headers={"Idempotency-Key": idempotency_header(idempotency_key)},
            retry=True,
        )

    def restore_workspace(
        self,
        workspace_id: str,
        external_user_id: str,
        actor: str,
        actor_role: str,
        idempotency_key: str,
        folder: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Queue a restore of one task folder's original files; the server keeps running."""
        return self._request(
            "POST",
            f"/v1/workspaces/{workspace_id}/restore",
            body={
                "external_user_id": external_user_id,
                "actor": actor,
                "actor_role": actor_role,
                "reason": reason,
                "folder": folder,
            },
            headers={"Idempotency-Key": idempotency_header(idempotency_key)},
            retry=True,
        )

    def start_staff_session(
        self,
        workspace_id: str,
        external_user_id: str,
        staff_external_id: str,
        subject_label: str,
        actor: str,
        reason: str,
    ) -> dict[str, Any]:
        """A staff member's access to one running workspace, with a single-use launch token."""
        return self._request(
            "POST",
            f"/v1/workspaces/{workspace_id}/staff-sessions",
            body={
                "external_user_id": external_user_id,
                "staff_external_id": staff_external_id,
                "subject_label": subject_label,
                "actor": actor,
                "actor_role": STAFF,
                "reason": reason,
            },
            retry=False,
        )

    def end_staff_session(
        self,
        workspace_id: str,
        session_id: str,
        external_user_id: str,
        actor: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/v1/workspaces/{workspace_id}/staff-sessions/{session_id}/end",
            body={
                "external_user_id": external_user_id,
                "actor": actor,
                "actor_role": STAFF,
                "reason": reason,
            },
            retry=True,
        )

    def list_events(self) -> list[dict[str, Any]]:
        """Every event this API client owns, cancelled ones included."""
        body = self._request("GET", "/v1/events", retry=True)
        return [event for event in body.get("events") or [] if isinstance(event, dict)]

    def cancel_event(self, external_id: str, actor: str, reason: str) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/v1/events/{external_id}/cancel",
            body={"actor": actor, "actor_role": SYSTEM, "reason": reason},
            retry=True,
        )

    def export_describe(
        self, workspace_id: str, external_user_id: str, paths: list[str], run_id: str
    ) -> dict[str, Any]:
        """Size and sha256 of a prepared run's declared files, without their content."""
        return self._request(
            "POST",
            f"/v1/workspaces/{workspace_id}/export/describe",
            body={"external_user_id": external_user_id, "paths": paths, "run_id": run_id},
            retry=True,
            circuit=EXPORT_CIRCUIT_KEY,
        )

    def export_raw(
        self,
        workspace_id: str,
        external_user_id: str,
        path: str,
        target: IO[bytes],
        max_bytes: int,
        run_id: str | None = None,
        committed: tuple[int, str] | None = None,
    ) -> dict[str, Any]:
        """Stream one declared file into *target*, checked against its length and digest.

        ``run_id`` reads the file from that prepared run's folder; ``committed`` (size,
        sha256) refuses another file before its body is read.
        """
        with _guarded(EXPORT_CIRCUIT_KEY):
            return self._export_raw(
                workspace_id, external_user_id, path, target, max_bytes, run_id, committed
            )

    def _export_raw(
        self,
        workspace_id: str,
        external_user_id: str,
        path: str,
        target: IO[bytes],
        max_bytes: int,
        run_id: str | None,
        committed: tuple[int, str] | None,
    ) -> dict[str, Any]:
        body = {"external_user_id": external_user_id, "path": path}
        if run_id is not None:
            body["run_id"] = run_id
        try:
            response = self.session.post(
                f"{self.base_url}/v1/workspaces/{workspace_id}/export/raw",
                json=body,
                headers={"Authorization": f"Bearer {self.api_key}"},
                timeout=(self.timeout, Config.NANOCOLAB_EXPORT_TIMEOUT_SECONDS),
                allow_redirects=False,
                stream=True,
            )
        except requests.RequestException as exc:
            logger.warning("nanoColab raw export failed: %s", type(exc).__name__)
            raise NanoColabUnavailableError(503, "nanoColab is unreachable") from None
        with contextlib.closing(response):
            if response.status_code >= 300:
                error = _error_from(response)
                logger.warning("nanoColab raw export returned %s: %s", error.status, error.message)
                raise error
            length = response.headers.get("Content-Length", "")
            expected_sha = repr_digest_sha256(response.headers.get("Repr-Digest", ""))
            if not length.isdigit() or expected_sha is None:
                raise ExportIntegrityError("The export has no Content-Length or Repr-Digest")
            expected_size = int(length)
            if expected_size > max_bytes:
                raise NanoColabError(413, "The file exceeds the limit", code="FILE_TOO_LARGE")
            if committed is not None and committed != (expected_size, expected_sha):
                raise CommitmentMismatchError
            digest = hashlib.sha256()
            received = 0
            try:
                for chunk in response.iter_content(chunk_size=EXPORT_CHUNK):
                    received += len(chunk)
                    if received > expected_size:
                        raise ExportIntegrityError("The export is longer than announced")
                    digest.update(chunk)
                    target.write(chunk)
            except requests.RequestException:
                raise ExportIntegrityError("The export ended early") from None
            if received != expected_size or digest.hexdigest() != expected_sha:
                raise ExportIntegrityError("The export does not match its size or digest")
            return {
                "size": received,
                "sha256": expected_sha,
                "source": response.headers.get("X-Export-Source") or None,
                "modified_at": response.headers.get("Last-Modified") or None,
            }
