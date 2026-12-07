#!/usr/bin/env python3
"""A fake nanoColab export API for LavBench load tests (contract 2.3.0, section 3).

Answers only what LavBench's fetch calls: ``POST /v1/workspaces/<id>/export/raw`` for
``<folder>/.submission/latest.json`` (without ``run_id``) and for the run's
``submission.parquet`` and ``solution.ipynb`` (with ``run_id``), with Content-Length and
Repr-Digest. Every other ``/v1`` call (the environment sync, the reconcile) gets 503 with
Retry-After, which LavBench treats as transient and never counts against its breaker.

Like nanoColab, at most ``--export-slots`` exports run at once (8 per API replica, 4 replicas);
a further one answers 503 EXPORTS_BUSY with Retry-After 2 at once, never waiting for a slot.

Faults, switched at run time through ``POST /_control`` (see chaos.sh):
  {"latency_ms": [20, 80]}                         every export waits this long first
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
import threading
import time
from collections import Counter
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import shared

EXPORT_RAW = re.compile(r"/v1/workspaces/([0-9a-f]{64})/export/raw")
RUN_ID = re.compile(r"[0-9a-f]{32}")
# The body is a handful of ids; anything larger is refused unread
MAX_BODY_BYTES = 16384
ARCHIVE_RETRY_SECONDS = 30
BUSY_RETRY_SECONDS = 2
OTHER_CALL_RETRY_SECONDS = 60


class State:
    """The fault switches and counters, shared by the server's threads."""

    def __init__(self, latency_ms: tuple[float, float], slots: int) -> None:
        self.lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(slots)
        self.latency_ms = latency_ms
        self.unavailable_until = 0.0
        self.retry_after = 5
        self.archive_not_ready_until = 0.0
        self.archive_at: float | None = None
        self.counts: Counter[str] = Counter()

    def update(self, change: dict[str, Any]) -> None:
        now = time.time()
        with self.lock:
            if "latency_ms" in change:
                low, high = (float(v) for v in change["latency_ms"])
                self.latency_ms = (low, max(low, high))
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
                "unavailable_for": max(0.0, self.unavailable_until - now),
                "archive_not_ready_for": max(0.0, self.archive_not_ready_until - now),
                "archive_at": self.archive_at,
                "counts": dict(self.counts),
            }

    def count(self, key: str) -> None:
        with self.lock:
            self.counts[key] += 1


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

    def do_GET(self) -> None:
        if self.path == "/_control":
            self._send(200, json.dumps(self.state.snapshot()).encode(), _JSON)
            return
        self._problem(503, "SERVICE_UNAVAILABLE", OTHER_CALL_RETRY_SECONDS)

    def do_PUT(self) -> None:
        self._body()
        self._problem(503, "SERVICE_UNAVAILABLE", OTHER_CALL_RETRY_SECONDS)

    def do_POST(self) -> None:
        body = self._body()
        if self.path == "/_control":
            if body is None:
                self._problem(422, "VALIDATION_FAILED")
                return
            self.state.update(body)
            self._send(200, json.dumps(self.state.snapshot()).encode(), _JSON)
            return
        match = EXPORT_RAW.fullmatch(self.path)
        if match is None:
            self._problem(503, "SERVICE_UNAVAILABLE", OTHER_CALL_RETRY_SECONDS)
            return
        if self.headers.get("Authorization") != f"Bearer {self.api_key}":
            self._problem(401, "UNAUTHENTICATED")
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
        with self.state.lock:
            low, high = self.state.latency_ms
            unavailable = time.time() < self.state.unavailable_until
            retry_after = self.state.retry_after
            not_archived = time.time() < self.state.archive_not_ready_until
            archive_at = self.state.archive_at
        time.sleep(random.uniform(low, high) / 1000)  # noqa: S311
        if unavailable:
            self._problem(503, "SERVICE_UNAVAILABLE", retry_after)
            return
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
    parser.add_argument("--latency-ms", default="20,80", help="min,max per export")
    parser.add_argument("--export-slots", type=int, default=32)
    args = parser.parse_args()
    low, high = (float(v) for v in args.latency_ms.split(","))
    with open(args.api_key_file, encoding="utf-8") as handle:
        Handler.api_key = handle.read().strip()
    Handler.state = State((low, high), args.export_slots)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    print(f"fake nanoColab on {args.host}:{args.port}", flush=True)  # noqa: T201
    server.serve_forever()


if __name__ == "__main__":
    main()
