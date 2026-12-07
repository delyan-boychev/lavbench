#!/usr/bin/env python3
"""A fake nanoColab API for LavBench load tests (contract 2.3.1, the vendored OpenAPI file).

Answers only what LavBench's fetch and a student's launch call:
  POST /v1/workspaces/<id>/export/raw              ``<folder>/.submission/latest.json``
       (without ``run_id``) and the run's ``submission.parquet`` and ``solution.ipynb``
       (with ``run_id``), with Content-Length and Repr-Digest
  PUT  /v1/events/<event>/workspaces/<user>        the workspace, created on the first call
  POST /v1/workspaces/<id>/launch                  a launch token
  GET  /v1/events/<event>/workspaces               the workspaces created so far, running
Every other ``/v1`` call (the environment sync, the reconcile) gets 503 with Retry-After, which
LavBench treats as transient and never counts against its breaker.

Like nanoColab, at most ``--export-slots`` exports run at once (8 per API replica, 4 replicas);
a further one answers 503 EXPORTS_BUSY with Retry-After 2 at once, never waiting for a slot.
``--busy-rate`` answers that share of the workspace calls 503 SERVICE_UNAVAILABLE with
Retry-After 2 at once, as a nanoColab at its call limit does.

Faults, switched at run time through ``POST /_control`` (see chaos.sh):
  {"latency_ms": [20, 80]}                         every call waits this long first
  {"busy_rate": 0.05}                              the share of busy workspace calls
  {"unavailable_seconds": 60, "retry_after": 5}    503 SERVICE_UNAVAILABLE for 60 s
  {"archive_not_ready_seconds": 120}               409 ARCHIVE_NOT_READY (Retry-After 30)
  {"archive_at": <epoch>}                           from then on the source is ARCHIVE
``GET /_control`` returns the state and per-outcome counters. Standard library only, so it runs
in the backend image on the stack's network (fake.sh).
"""

from __future__ import annotations

import argparse
import json
import random
import re
import secrets
import threading
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

import shared

EXPORT_RAW = re.compile(r"/v1/workspaces/([0-9a-f]{64})/export/raw")
LAUNCH = re.compile(r"/v1/workspaces/([0-9a-f]{64})/launch")
EVENT = r"/v1/events/([A-Za-z0-9][A-Za-z0-9._-]{0,127})/workspaces"
WORKSPACE = re.compile(EVENT + r"/([a-z0-9][a-z0-9-]{0,62})")
WORKSPACES = re.compile(EVENT)
LIST_LIMIT = 1000
LAUNCH_TOKEN_SECONDS = 60
SESSION_SECONDS = 4 * 3600
RUN_ID = re.compile(r"[0-9a-f]{32}")
# The body is a handful of ids; anything larger is refused unread
MAX_BODY_BYTES = 16384
ARCHIVE_RETRY_SECONDS = 30
BUSY_RETRY_SECONDS = 2
OTHER_CALL_RETRY_SECONDS = 60


class State:
    """The fault switches and counters, shared by the server's threads."""

    def __init__(self, latency_ms: tuple[float, float], slots: int, busy_rate: float) -> None:
        self.lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(slots)
        self.latency_ms = latency_ms
        self.busy_rate = busy_rate
        self.unavailable_until = 0.0
        self.retry_after = 5
        self.archive_not_ready_until = 0.0
        self.archive_at: float | None = None
        self.counts: Counter[str] = Counter()
        # Event -> user -> created at, in creation order for the list's pages
        self.workspaces: dict[str, dict[str, str]] = {}

    def update(self, change: dict[str, Any]) -> None:
        now = time.time()
        with self.lock:
            if "latency_ms" in change:
                low, high = (float(v) for v in change["latency_ms"])
                self.latency_ms = (low, max(low, high))
            if "busy_rate" in change:
                self.busy_rate = float(change["busy_rate"])
            if "unavailable_seconds" in change:
                self.unavailable_until = now + float(change["unavailable_seconds"])
                self.retry_after = int(change.get("retry_after", self.retry_after))
            if "archive_not_ready_seconds" in change:
                self.archive_not_ready_until = now + float(change["archive_not_ready_seconds"])
            if "archive_at" in change:
                self.archive_at = float(change["archive_at"]) if change["archive_at"] else None

    def snapshot(self) -> dict[str, Any]:
        now = time.time()
        with self.lock:
            return {
                "artifact_version": shared.artifact_version(),
                "latency_ms": list(self.latency_ms),
                "busy_rate": self.busy_rate,
                "workspaces": sum(len(users) for users in self.workspaces.values()),
                "unavailable_for": max(0.0, self.unavailable_until - now),
                "archive_not_ready_for": max(0.0, self.archive_not_ready_until - now),
                "archive_at": self.archive_at,
                "counts": dict(self.counts),
            }

    def count(self, key: str) -> None:
        with self.lock:
            self.counts[key] += 1

    def ensure(self, event: str, user: str) -> tuple[str, bool]:
        """The workspace's creation time, and whether this call created it."""
        with self.lock:
            users = self.workspaces.setdefault(event, {})
            created = user not in users
            users.setdefault(user, _now())
            return users[user], created

    def listed(self, event: str, offset: int, limit: int) -> tuple[list[tuple[str, str]], int]:
        with self.lock:
            users = list(self.workspaces.get(event, {}).items())
        return users[offset : offset + limit], len(users)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # An idle client connection is dropped after this many seconds
    timeout = 30
    state: State
    api_key: str

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Counted in /_control instead of one line per request
        return

    def _send(self, status: int, body: bytes, headers: dict[str, str]) -> None:
        self.send_response(status)
        for name, value in {**headers, "Content-Length": str(len(body))}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _problem(self, status: int, code: str, retry_after: int | None = None) -> None:
        self.state.count(f"{status} {code}")
        problem: dict[str, Any] = {"type": "about:blank", "title": code, "status": status}
        problem.update({"code": code, "detail": f"Load-test fake: {code}"})
        headers = {"Content-Type": "application/problem+json", "Cache-Control": "no-store"}
        if retry_after is not None:
            problem["retry_after_seconds"] = retry_after
            headers["Retry-After"] = str(retry_after)
        self._send(status, json.dumps(problem).encode(), headers)

    def _body(self) -> dict[str, Any] | None:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY_BYTES:
            return None
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return None
        return body if isinstance(body, dict) else None

    def _authorized(self) -> bool:
        if self.headers.get("Authorization") == f"Bearer {self.api_key}":
            return True
        self._problem(401, "UNAUTHENTICATED")
        return False

    def _delayed(self) -> bool:
        """Wait the call's latency; False when an outage answered it instead."""
        with self.state.lock:
            low, high = self.state.latency_ms
            unavailable = time.time() < self.state.unavailable_until
            retry_after = self.state.retry_after
        time.sleep(random.uniform(low, high) / 1000)  # noqa: S311
        if unavailable:
            self._problem(503, "SERVICE_UNAVAILABLE", retry_after)
            return False
        return True

    def _admitted(self) -> bool:
        """A workspace call: busy at once for the busy share, else after the latency."""
        if not self._authorized():
            return False
        with self.state.lock:
            busy = random.random() < self.state.busy_rate  # noqa: S311
        if busy:
            self._problem(503, "SERVICE_UNAVAILABLE", BUSY_RETRY_SECONDS)
            return False
        return self._delayed()

    def do_GET(self) -> None:
        if self.path == "/_control":
            self._send(200, json.dumps(self.state.snapshot()).encode(), _JSON)
            return
        url = urlsplit(self.path)
        match = WORKSPACES.fullmatch(url.path)
        if match is None:
            self._problem(503, "SERVICE_UNAVAILABLE", OTHER_CALL_RETRY_SECONDS)
        elif self._admitted():
            self._list(match.group(1), parse_qs(url.query))

    def do_PUT(self) -> None:
        self._body()
        match = WORKSPACE.fullmatch(self.path)
        if match is None:
            self._problem(503, "SERVICE_UNAVAILABLE", OTHER_CALL_RETRY_SECONDS)
        elif self._admitted():
            self._ensure(match.group(1), match.group(2))

    def do_POST(self) -> None:
        body = self._body()
        if self.path == "/_control":
            if body is None:
                self._problem(422, "VALIDATION_FAILED")
                return
            self.state.update(body)
            self._send(200, json.dumps(self.state.snapshot()).encode(), _JSON)
            return
        launch = LAUNCH.fullmatch(self.path)
        if launch is not None:
            if self._admitted():
                self._launch(launch.group(1), body)
            return
        match = EXPORT_RAW.fullmatch(self.path)
        if match is None:
            self._problem(503, "SERVICE_UNAVAILABLE", OTHER_CALL_RETRY_SECONDS)
            return
        if not self._authorized():
            return
        if body is None:
            self._problem(422, "VALIDATION_FAILED")
            return
        if not self.state.slots.acquire(blocking=False):
            self._problem(503, "EXPORTS_BUSY", BUSY_RETRY_SECONDS)
            return
        try:
            self._export(match.group(1), body)
        finally:
            self.state.slots.release()

    def _ensure(self, event: str, user: str) -> None:
        created_at, created = self.state.ensure(event, user)
        status = 201 if created else 200
        self.state.count(f"{status} workspace")
        workspace = {
            "workspace_id": shared.workspace_id(user),
            "event_id": event,
            "external_user_id": user,
            "kind": "OFFICIAL",
            "state": "REQUESTED" if created else "RUNNING",
            "requested_at": created_at,
            "archive_id": None,
            "stopped_at": None,
        }
        self._send(status, json.dumps(workspace).encode(), _JSON)

    def _launch(self, workspace: str, body: dict[str, Any] | None) -> None:
        user = (body or {}).get("external_user_id")
        if not isinstance(user, str):
            self._problem(422, "VALIDATION_FAILED")
            return
        if shared.workspace_id(user) != workspace:
            self._problem(404, "WORKSPACE_NOT_FOUND")
            return
        self.state.count("200 launch")
        launch = {
            "launch_url": "https://hub.loadtest.invalid/hub/nanocolab/launch",
            "launch_token": secrets.token_urlsafe(24),
            "expires_at": _now(LAUNCH_TOKEN_SECONDS),
            "session_ends_at": _now(SESSION_SECONDS),
        }
        self._send(200, json.dumps(launch).encode(), _JSON)

    def _list(self, event: str, query: dict[str, list[str]]) -> None:
        try:
            limit = min(int(query.get("limit", [str(LIST_LIMIT)])[0]), LIST_LIMIT)
            offset = int(query.get("cursor", ["0"])[0])
        except ValueError:
            self._problem(422, "VALIDATION_FAILED")
            return
        rows, total = self.state.listed(event, offset, limit)
        end = offset + len(rows)
        self.state.count("200 list")
        listing = {
            "event_id": event,
            "generated_at": _now(),
            # LavBench marks the rows stale without the moment their states were read
            "sources": {"status_observed_at": _now()},
            "next_cursor": str(end) if end < total else None,
            "workspaces": [_running(user, created_at) for user, created_at in rows],
        }
        self._send(200, json.dumps(listing).encode(), _JSON)

    def _export(self, workspace: str, body: dict[str, Any]) -> None:
        user, path, rid = body.get("external_user_id"), body.get("path"), body.get("run_id")
        parts = path.split("/") if isinstance(path, str) else []
        valid_run = rid is None or (isinstance(rid, str) and RUN_ID.fullmatch(rid))
        if not isinstance(user, str) or len(parts) != 3 or parts[1] != ".submission":
            self._problem(422, "VALIDATION_FAILED")
            return
        if not valid_run:
            self._problem(422, "VALIDATION_FAILED")
            return
        if shared.workspace_id(user) != workspace:
            self._problem(404, "WORKSPACE_NOT_FOUND")
            return
        if not self._delayed():
            return
        with self.state.lock:
            not_archived = time.time() < self.state.archive_not_ready_until
            archive_at = self.state.archive_at
        if not_archived:
            self._problem(409, "ARCHIVE_NOT_READY", ARCHIVE_RETRY_SECONDS)
            return
        folder, name = parts[0], parts[2]
        content = _content(user, folder, name, rid)
        if content is None:
            self._problem(404, "FILE_NOT_FOUND")
            return
        archived = archive_at is not None and time.time() >= archive_at
        headers = {
            "Content-Type": "application/octet-stream",
            "Repr-Digest": shared.repr_digest(content),
            "X-Export-Source": "ARCHIVE" if archived else "LIVE",
            "Cache-Control": "no-store",
        }
        if not archived:
            headers["Last-Modified"] = formatdate(usegmt=True)
        self.state.count(f"200 {name}")
        self._send(200, content, headers)


_JSON = {"Content-Type": "application/json", "Cache-Control": "no-store"}


def _now(after_seconds: float = 0) -> str:
    return (datetime.now(UTC) + timedelta(seconds=after_seconds)).isoformat()


def _running(user: str, created_at: str) -> dict[str, Any]:
    """A workspace row of the list, with its server running since it was created."""
    return {
        "workspace_id": shared.workspace_id(user),
        "external_user_id": user,
        "state": "RUNNING",
        "server": {"state": "RUNNING", "launch_phase": None, "since": created_at},
        "disk": {"generation": 1, "state": "READY"},
        "staff_sessions": [],
        "resets": {"count": 0},
    }


def _content(user: str, folder: str, name: str, rid: str | None) -> bytes | None:
    """latest.json without a run, the run's own files with one; nothing else exists."""
    if rid is None:
        if name != shared.LATEST_JSON:
            return None
        latest = shared.latest_run_id(user, folder)
        return shared.run(user, folder, latest).latest_json()
    run = shared.run(user, folder, rid)
    return {shared.SUBMISSION_PARQUET: run.parquet, shared.SOLUTION_NOTEBOOK: run.notebook}.get(
        name
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", default="0.0.0.0")  # noqa: S104
    parser.add_argument("--port", type=int, default=8099)
    parser.add_argument("--api-key-file", required=True)
    parser.add_argument("--latency-ms", default="20,80", help="min,max per call")
    parser.add_argument("--export-slots", type=int, default=32)
    parser.add_argument("--busy-rate", type=float, default=0.0, help="busy workspace calls")
    args = parser.parse_args()
    low, high = (float(v) for v in args.latency_ms.split(","))
    with open(args.api_key_file, encoding="utf-8") as handle:
        Handler.api_key = handle.read().strip()
    Handler.state = State((low, high), args.export_slots, args.busy_rate)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    print(f"fake nanoColab on {args.host}:{args.port}", flush=True)  # noqa: T201
    server.serve_forever()


if __name__ == "__main__":
    main()
