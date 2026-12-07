#!/usr/bin/env python3
"""api_smoke_test.py — end-to-end smoke test of a RUNNING LavBench deployment.

Tests the full API surface through nginx (default http://localhost:80):
health, auth + CSRF, challenge/stage/task CRUD (incl. multipart upload +
streamed download), submissions, leaderboard, admin endpoints, backups
(trigger + poll), docs, and every SSE stream (initial payload must arrive
through nginx with buffering off).

Usage:
    python3 scripts/api_smoke_test.py [--base http://localhost:80]
        [--admin-user NAME --admin-pass KEY | --admin-credentials admin_credentials.txt]

Set SMOKE_EVALUATE=1 to enable the evaluation section: notebook runs need an
evaluation worker consuming cpu_queue on the broker; every score (file tasks,
notebook outputs, custom evaluators) comes from the score service on the server
(celery_score, queue "score").
Set SMOKE_NO_WORKERS=1 against a stack started with NOTEBOOK_RUNNER=none and no
evaluation worker: notebook tasks must be refused (409 ERR_NOTEBOOK_RUNS_UNAVAILABLE),
the early sections use a file task, the evaluation section runs only the file-task
checks (scored without any worker) and the notebook and worker sections are skipped.
Set SMOKE_PIXEL_ACCURACY=1 (with SMOKE_EVALUATE=1) to additionally run the
pixel-mask metric E2E.
Set SMOKE_WORKER_KEY=<base64 ed25519 private key> (or SMOKE_WORKER_ENV pointing
at a worker.env containing WORKER_PRIVATE_KEY) to enable the worker API
contract section (run-content, report, submission-output, logs, kill-with-409
replay guard).
Set SMOKE_GUARD_CAPS=1 (worker.env with MAX_EXTRACT_MEMBER_BYTES /
MAX_COLLECT_BUFFER_BYTES tuned small) to run the oversized-archive resilience
E2E.

Notebook tasks run in an environment image that nanoColab builds per stage (or
per competition without stages), on an evaluation worker. The first challenge's
notebook_runs_available decides the run: with workers and nanoColab, each
competition's environment is saved and its build awaited before its first
notebook submission; without either, the notebook sections are skipped and only
file tasks run.

Exit code: 0 = all passed, 1 = at least one FAIL.
"""

from __future__ import annotations

import argparse
import datetime
import gzip
import hashlib
import http.cookiejar
import io
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile

PASS: list[str] = []
FAIL: list[str] = []
WARN: list[str] = []

EVALUATE = os.environ.get("SMOKE_EVALUATE") == "1"
# The stack runs with NOTEBOOK_RUNNER=none and no evaluation worker: file tasks only
NO_WORKERS = os.environ.get("SMOKE_NO_WORKERS") == "1"


class Api:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")
        jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        self.csrf = ""

    def _req(self, method: str, path: str, body: bytes | None = None,
             ctype: str | None = None, headers: dict[str, str] | None = None,
             csrf: bool = True) -> urllib.request.Request:
        h = {"Accept": "application/json"}
        if headers:
            h.update(headers)
        if body is not None:
            h["Content-Type"] = ctype or "application/json"
        if csrf and method not in ("GET", "HEAD", "OPTIONS", "TRACE") and self.csrf:
            h["X-CSRF-Token"] = self.csrf
        return urllib.request.Request(self.base + path, data=body, method=method, headers=h)

    def send(self, method: str, path: str, payload=None, ctype: str | None = None,
             headers: dict[str, str] | None = None, csrf: bool = True,
             timeout: float = 30.0) -> tuple[int, dict | str | None]:
        body: bytes | None = None
        if payload is not None and ctype != "application/x-www-form-urlencoded":
            if isinstance(payload, (dict, list)):
                body = json.dumps(payload).encode()
            elif isinstance(payload, str):
                body = payload.encode()
            else:
                body = payload
        try:
            with self.opener.open(self._req(method, path, body, ctype, headers, csrf), timeout=timeout) as r:
                self.last_headers = dict(r.headers)
                raw = r.read()
                ct = r.headers.get("Content-Type", "")
                data: dict | str | None
                if "application/json" in ct:
                    data = json.loads(raw.decode())
                else:
                    data = raw.decode(errors="replace")
                return r.status, data
        except urllib.error.HTTPError as e:
            self.last_headers = dict(e.headers)
            raw = e.read()
            ct = e.headers.get("Content-Type", "")
            data = None
            if "application/json" in ct:
                try:
                    data = json.loads(raw.decode())
                except json.JSONDecodeError:
                    data = None
            return e.code, data
        except Exception as e:  # noqa: BLE001
            return -1, f"{type(e).__name__}: {e}"

    def multipart(self, method: str, path: str, fields: dict[str, str],
                  files: dict[str, tuple[str, bytes]], timeout: float = 60.0) -> tuple[int, dict | str | None]:
        boundary = f"----lavbench{uuid.uuid4().hex}"
        buf = io.BytesIO()
        for k, v in fields.items():
            buf.write(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
        for k, (fname, content) in files.items():
            buf.write(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"; filename=\"{fname}\"\r\n".encode())
            buf.write(b"Content-Type: application/octet-stream\r\n\r\n")
            buf.write(content)
            buf.write(b"\r\n")
        buf.write(f"--{boundary}--\r\n".encode())
        return self.send(method, path, buf.getvalue(), f"multipart/form-data; boundary={boundary}",
                         timeout=timeout)

    def put_raw(self, path: str, body: bytes, ctype: str = "application/octet-stream",
                timeout: float = 120.0) -> tuple[int, dict | str | None]:
        """Stream one file as the raw request body, as the task form's upload list does."""
        return self.send("PUT", path, body, ctype, timeout=timeout)

    def create_task(self, cid: str, fields: dict[str, str],
                    files: dict[str, tuple[str, bytes]] | None = None,
                    data_files: list[tuple[str, bytes, str]] | None = None,
                    ) -> tuple[int, dict | str | None]:
        """Save the task with its small files, then stream each data file; 201 on success."""
        code, data = self.multipart("POST", f"/api/challenges/{cid}/tasks", fields, files or {})
        if code != 201 or not isinstance(data, dict):
            return code, data
        tid = data["id"]
        for name, content, visibility in data_files or []:
            code, data = self.put_raw(
                f"/api/tasks/{tid}/files/{urllib.parse.quote(name)}?visibility={visibility}",
                content)
            if code != 200:
                return code, data
        return 201, data

    def sse_first_data(self, path: str, timeout: float = 20.0) -> dict | None:
        """Open an SSE stream and return the first non-heartbeat data payload."""
        try:
            with self.opener.open(self._req("GET", path), timeout=timeout) as r:
                if r.headers.get("Content-Type", "") != "text/event-stream":
                    return {"__not_sse__": r.headers.get("Content-Type", "")}
                deadline = time.time() + timeout
                while time.time() < deadline:
                    line = r.readline()
                    if not line:
                        return {"__eof__": True}
                    if line.startswith(b"data:"):
                        payload = line[5:].strip()
                        if payload:
                            return json.loads(payload)
                return {"__timeout__": True}
        except Exception as e:  # noqa: BLE001
            return {"__error__": f"{type(e).__name__}: {e}"}

    def sse_roundtrip(self, path: str, trigger, timeout: float = 75.0) -> tuple[bool, list[dict], str]:
        """SSE publish→subscribe round-trip on a signal-only stream.

        Waits for the opening ``{"info": "connected"}`` event, calls *trigger*
        (a zero-arg callable that changes the leaderboard), then waits for
        ``{"event": "update"}``. Leaderboard updates are published only by the
        rebuild beat task, which runs every 20 s, so the default timeout covers
        several beat intervals; the trigger is repeated every 25 s, up to 3 times.

        Returns ``(ok, payloads, detail)``.
        """
        try:
            with self.opener.open(self._req("GET", path), timeout=timeout) as r:
                if r.headers.get("Content-Type", "") != "text/event-stream":
                    return False, [], f"not SSE: Content-Type={r.headers.get('Content-Type', '')}"
                deadline = time.time() + timeout
                payloads: list[dict] = []
                triggered = 0
                last_trigger_at = 0.0
                while time.time() < deadline:
                    if triggered and triggered < 3 and time.time() - last_trigger_at >= 25.0:
                        trigger()
                        triggered += 1
                        last_trigger_at = time.time()
                    # Keep-alive comments arrive every ~10 s, so this never blocks for long
                    line = r.readline()
                    if not line:
                        return False, payloads, "stream EOF before update"
                    if not line.startswith(b"data:"):
                        continue
                    raw = line[5:].strip()
                    if not raw:
                        continue
                    payload = json.loads(raw)
                    payloads.append(payload)
                    if payload.get("info") == "connected" and not triggered:
                        trigger()
                        triggered = 1
                        last_trigger_at = time.time()
                    elif payload == {"event": "update"}:
                        return True, payloads, f"update received (triggers={triggered})"
                return False, payloads, f"timeout (payloads={len(payloads)}, triggers={triggered})"
        except Exception as e:  # noqa: BLE001
            return False, [], f"{type(e).__name__}: {e}"


def live_cpu_workers(client: "Api") -> tuple[int, list[dict]]:
    """Return (status, workers with a fresh heartbeat consuming cpu_queue) from system-status."""
    code, data = client.send("GET", "/api/admin/system-status")
    workers = data.get("workers", []) if code == 200 and isinstance(data, dict) else []
    return code, [
        w for w in workers
        if isinstance(w, dict) and w.get("online") and "cpu_queue" in (w.get("queues") or [])
    ]


STATUS_WORDS = {"operational", "degraded_performance", "partial_outage", "major_outage",
                "under_maintenance"}


def check(name: str, ok: bool, detail: str = "") -> None:
    (PASS if ok else FAIL).append(name)
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{' — ' + detail if detail else ''}")


def warn(name: str, detail: str = "") -> None:
    WARN.append(name)
    print(f"  [WARN] {name}{' — ' + detail if detail else ''}")


# Wall-clock profile: each section prints how long the previous one took
_RUN_START = time.monotonic()
_SECTION: list = [None, _RUN_START]
SECTION_TIMES: list[tuple[str, float]] = []


def _close_section() -> None:
    title, started = _SECTION
    if title is not None:
        SECTION_TIMES.append((title, time.monotonic() - started))


def section(title: str) -> None:
    _close_section()
    _SECTION[0], _SECTION[1] = title, time.monotonic()
    print(f"\n== {title} == (t+{time.monotonic() - _RUN_START:.0f}s)")


def expect_error(data, code: str) -> bool:
    return isinstance(data, dict) and data.get("code") == code


def submit_cells(client: Api, tid: str, payload: dict) -> tuple[int, dict | str | None]:
    """POST /api/tasks/<id>/submit, waiting out one 429 ERR_RATE_LIMITED as Retry-After asks.

    The route allows 10 submissions per minute per user; sections that submit many
    evaluations as one competitor would otherwise depend on how fast the runner is.
    """
    code, data = client.send("POST", f"/api/tasks/{tid}/submit", payload)
    if code == 429 and expect_error(data, "ERR_RATE_LIMITED"):
        headers = getattr(client, "last_headers", {}) or {}
        wait = min(65, max(1, int(headers.get("Retry-After", "60"))))
        print(f"    (submit rate limit reached; waiting {wait}s as Retry-After asks)")
        time.sleep(wait)
        code, data = client.send("POST", f"/api/tasks/{tid}/submit", payload)
    return code, data


def poll_baseline(client: Api, tid: str, poll_timeout: float = 900.0) -> tuple[bool, dict]:
    """Wait for the baseline run a task change schedules (about 60 s after the last change),
    then until it reaches a terminal state."""
    deadline = time.time() + 180
    sid = ""
    while not sid and time.time() < deadline:
        code, data = client.send("GET", f"/api/tasks/{tid}/submissions?baseline=true&page=1&per_page=1")
        items = data.get("items", []) if code == 200 and isinstance(data, dict) else []
        sid = items[0].get("id", "") if items and isinstance(items[0], dict) else ""
        if not sid:
            time.sleep(1)
    if not sid:
        return False, {}
    return poll_submission(client, sid, poll_timeout=poll_timeout)


def poll_submission(poll_client: Api, sid: str, poll_timeout: float = 600.0,
                    interval: float = 1.0) -> tuple[bool, dict]:
    """Poll an EXISTING submission id until a terminal state (completed/failed)."""
    deadline = time.time() + poll_timeout
    last: dict = {}
    while time.time() < deadline:
        time.sleep(interval)
        code, data = poll_client.send("GET", f"/api/submissions/{sid}")
        if code == 200 and isinstance(data, dict):
            last = data
            if data.get("status") in ("completed", "failed"):
                return True, data
    return False, last


def submit_and_poll(submit_client: Api, poll_client: Api, cid: str, tid: str, source: str,
                    poll_timeout: float = 600.0, interval: float = 1.0) -> tuple[bool, dict]:
    """Submit a single code cell and poll GET /api/submissions/<id> until a
    terminal state (completed/failed). Returns (reached_terminal, payload).

    The generous poll timeout covers a worker pulling the environment image on its first run.
    """
    code, data = submit_cells(
        submit_client, tid, {"selected_cells": [{"id": 0, "type": "code", "source": source}]})
    if code != 202 or not isinstance(data, dict) or not data.get("submission_id"):
        print(f"    submit not accepted: HTTP {code} {str(data)[:300]}")
        return False, {"submit_status": code, **(data if isinstance(data, dict) else {})}
    sid = data["submission_id"]
    deadline = time.time() + poll_timeout
    last: dict = {}
    while time.time() < deadline:
        time.sleep(interval)
        code, data = poll_client.send("GET", f"/api/submissions/{sid}")
        if code == 200 and isinstance(data, dict):
            last = data
            if data.get("status") in ("completed", "failed"):
                return True, data
    return False, last


NOTEBOOK_SKIP = "notebook runs unavailable: no evaluation workers or no nanoColab on this stack"
SMOKE_REQUIREMENTS = "pandas==2.3.3\npyarrow==22.0.0"
# A first build installs pandas and pyarrow; a cached lock is ready at once
ENVIRONMENT_BUILD_TIMEOUT = 1200


def environment_setting(requirements: str = SMOKE_REQUIREMENTS) -> dict:
    """A competition environment: nanoColab's default Python and machine, no workspaces."""
    return {"enabled": False, "python_version": "", "requirements": requirements,
            "profile_id": "", "gpu_type": None}


def save_environment(client: Api, cid: str,
                     requirements: str = SMOKE_REQUIREMENTS) -> tuple[int, dict | str | None]:
    """PUT the competition environment, which freezes at the start."""
    # Saving resolves the pins against the package index
    return client.send("PUT", f"/api/challenges/{cid}", {"workspace": environment_setting(requirements)},
                       timeout=120.0)


def wait_for_environment(client: Api, cid: str) -> tuple[bool, str]:
    """Wait until every environment image of the competition is READY; (ready, detail)."""
    deadline = time.time() + ENVIRONMENT_BUILD_TIMEOUT
    states: list = []
    while True:
        code, data = client.send("GET", f"/api/challenges/{cid}/environments")
        rows = data.get("environments", []) if code == 200 and isinstance(data, dict) else []
        builds = [row.get("build") or {} for row in rows if isinstance(row, dict)]
        if [b.get("state") for b in builds] != states:
            states = [b.get("state") for b in builds]
            print(f"    (environment build: {states})")
        failed = next((b for b in builds if b.get("state") == "FAILED"), None)
        ready = bool(states) and all(state == "READY" for state in states)
        if failed or ready or time.time() >= deadline:
            break
        time.sleep(10)
    detail = (f"FAILED {failed.get('error_code')}: {str(failed.get('error'))[:200]}" if failed
              else f"states={states}")
    return ready, detail


def ensure_environment(client: Api, cid: str, prefix: str = "") -> None:
    """Save the competition environment before its start, when it freezes, then wait until every
    environment image is READY."""
    code, data = save_environment(client, cid)
    check(f"{prefix}save the competition environment 200", code == 200,
          f"got {code} {str(data)[:200]}")
    if code != 200:
        return
    ready, detail = wait_for_environment(client, cid)
    check(f"{prefix}environment image READY (within {ENVIRONMENT_BUILD_TIMEOUT}s)", ready, detail)


def _read_env_file_value(path: str, key: str) -> str:
    if not os.path.exists(path):
        return ""
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if line.startswith(key + "=") and not line.startswith("#"):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def _load_worker_private_key() -> str:
    """Opt-in worker-contract section: return the base64 Ed25519 private key.

    Priority: SMOKE_WORKER_KEY env var, then WORKER_PRIVATE_KEY in the file
    named by SMOKE_WORKER_ENV (default worker.env) on the smoke host.
    """
    key = os.environ.get("SMOKE_WORKER_KEY", "")
    if key:
        return key
    env_file = os.environ.get("SMOKE_WORKER_ENV", "worker.env")
    return _read_env_file_value(env_file, "WORKER_PRIVATE_KEY")


def _load_worker_id() -> str:
    """Return the worker identity paired with the smoke-test private key."""
    worker_id = os.environ.get("SMOKE_WORKER_ID", "")
    if worker_id:
        return worker_id
    env_file = os.environ.get("SMOKE_WORKER_ENV", "worker.env")
    return _read_env_file_value(env_file, "WORKER_ID")


def _sign_worker_token(worker_id: str, priv_key_b64: str) -> str:
    """Sign a fresh versioned Ed25519 worker authentication token.

    Mirrors ``utils.worker_auth.sign_worker_token``; used to drive the /api/worker/*
    endpoints black-box. Returns "" if no signing library is available.
    """
    import base64 as _b64
    import secrets as _secrets
    import time as _time

    def _pad_b64(s: str) -> str:
        return s + "=" * (-len(s) % 4)

    timestamp = str(int(_time.time()))
    nonce = _secrets.token_urlsafe(18)
    message = ".".join(("v1", worker_id, timestamp, nonce))
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # type: ignore[import-not-found]
            Ed25519PrivateKey,
        )

        pk = Ed25519PrivateKey.from_private_bytes(_b64.b64decode(_pad_b64(priv_key_b64)))
        signature = _b64.urlsafe_b64encode(pk.sign(message.encode())).decode().rstrip("=")
        return f"{message}.{signature}"
    except Exception:  # noqa: BLE001
        try:
            import nacl.signing  # type: ignore[import-not-found]

            sk = nacl.signing.SigningKey(_b64.b64decode(_pad_b64(priv_key_b64)))
            signature = _b64.urlsafe_b64encode(sk.sign(message.encode()).signature).decode()
            return f"{message}.{signature.rstrip('=')}"
        except Exception:  # noqa: BLE001
            return ""


MIN_IPYNB = {
    "cells": [{"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
               "source": ["import pandas as pd\n", "print('ok')\n"]}],
    "metadata": {"kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"}},
    "nbformat": 4,
    "nbformat_minor": 5,
}

# Parquet with id 1-5 and label 0,1,0,1,0, built once with pyarrow so the smoke host needs neither
TINY_LABELS_B64 = (
    "UEFSMRUEFVAVUEwVChUAEgAAAQAAAAAAAAACAAAAAAAAAAMAAAAAAAAABAAAAAAAAAAFAAAAAAAAABUAFRYVFiwVChUQ"
    "FQYVBhwYCAUAAAAAAAAAGAgBAAAAAAAAABYAKAgFAAAAAAAAABgIAQAAAAAAAAAREQAAAAIAAAAKAQMDiEYAFQQVIBUg"
    "TBUEFQASAAAAAAAAAAAAAAEAAAAAAAAAFQAVEhUSLBUKFRAVBhUGHBgIAQAAAAAAAAAYCAAAAAAAAAAAFgAoCAEAAAAA"
    "AAAAGAgAAAAAAAAAABERAAAAAgAAAAoBAQMKFQQZPDUAGAZzY2hlbWEVBAAVBCUCGAJpZAAVBCUCGAVsYWJlbAAWChkc"
    "GSwmABwVBBk1AAYQGRgCaWQVABYKFoACFoACJnQmCBwYCAUAAAAAAAAAGAgBAAAAAAAAABYAKAgFAAAAAAAAABgIAQAA"
    "AAAAAAAREQAZLBUEFQAVAgAVABUQFQIAPCkGGSYACgAAACYAHBUEGTUABhAZGAVsYWJlbBUAFgoWzAEWzAEmxAImiAIc"
    "GAgBAAAAAAAAABgIAAAAAAAAAAAWACgIAQAAAAAAAAAYCAAAAAAAAAAAEREAGSwVBBUAFQIAFQAVEBUCADwpBhkmAAoA"
    "AAAWzAMWCiYIFswDABkcGAxBUlJPVzpzY2hlbWEY+AEvLy8vLzdBQUFBQVFBQUFBQUFBS0FBd0FCZ0FGQUFnQUNnQUFB"
    "QUFCQkFBTUFBQUFDQUFJQUFBQUJBQUlBQUFBQkFBQUFBSUFBQUJJQUFBQUJBQUFBTkQvLy84QUFBRUNFQUFBQUJnQUFB"
    "QUVBQUFBQUFBQUFBVUFBQUJzWVdKbGJBQUFBTVQvLy84QUFBQUJRQUFBQUJBQUZBQUlBQVlBQndBTUFBQUFFQUFRQUFB"
    "QUFBQUJBaEFBQUFBY0FBQUFCQUFBQUFBQUFBQUNBQUFBYVdRQUFBZ0FEQUFJQUFjQUNBQUFBQUFBQUFGQUFBQUFBQUFB"
    "QUE9PQAYIHBhcnF1ZXQtY3BwLWFycm93IHZlcnNpb24gMjUuMC4wGSwcAAAcAAAAPQIAAFBBUjE="
)
TINY_LABELS = __import__("base64").b64decode(TINY_LABELS_B64)
# A baseline that writes those labels as its predictions, so it scores 1.0
SCORED_BASELINE_IPYNB = {
    "cells": [{"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
               "source": ["import base64\n",
                          "open('submission.parquet', 'wb').write(base64.b64decode(\n",
                          f"    '{TINY_LABELS_B64}'))\n"]}],
    "metadata": {"kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"}},
    "nbformat": 4,
    "nbformat_minor": 5,
}
ACCURACY_METRICS = json.dumps({"accuracy": {"weight": 1.0, "higher_is_better": True}})
CUSTOM_METRICS = json.dumps({"custom_score": {"weight": 1.0, "higher_is_better": True}})
CE_META = (
    'METRIC_NAME = "custom_score"\n'
    'SUBMISSION_COLUMNS = [{"name": "prediction", "type": "int64"}]\n'
    'LABELS_COLUMNS = [{"name": "label", "type": "int64"}]\n'
    'EVALUATOR_OPTIONS = {"scale": 1.0}\n'
)
# Accuracy of the predictions against the labels, merged on id
CE_OK_EVALUATOR = CE_META + (
    "def evaluate(df_sub, df_labels, options):\n"
    "    import pandas as pd\n"
    "    merged = pd.merge(df_sub, df_labels, on='id', how='inner', "
    "suffixes=('_s', '_l'))\n"
    "    acc = float((merged['prediction'] == merged['label']).mean())\n"
    "    return {'custom_score': acc * options.get('scale', 1.0)}\n"
)


def matrix_run(label: str, method: str, path: str, payload, expect: dict[str, tuple],
               clients: dict[str, Api], files: dict[str, tuple[str, bytes]] | None = None) -> None:
    """Role matrix check: for each role run the request and compare (status[, error_code])."""
    for role, (status, code) in expect.items():
        client = clients[role]
        if files:
            st, dt = client.multipart(method, path, payload or {}, files)
        else:
            st, dt = client.send(method, path, payload)
        statuses = status if isinstance(status, tuple) else (status,)
        got_code = dt.get("code") if isinstance(dt, dict) else None
        ok = st in statuses and (code is None or got_code == code)
        check(f"[{role}] {label}", ok,
              f"got {st} code={got_code} want {statuses}{f'/{code}' if code else ''}")


def read_admin_credentials(path: str) -> tuple[str, str]:
    if not os.path.exists(path):
        print(f"ERROR: {path} not found (run 'make setup-admin' first)")
        sys.exit(2)
    lines = [line.strip() for line in open(path, encoding="utf-8") if line.strip()]
    user = key = ""
    for idx, line in enumerate(lines):
        if "Admin Username" in line:
            user = line.split(":", 1)[-1].strip()
        if "Master Key" in line:
            key = line.split(":", 1)[-1].strip()
        if not user and "Generated Admin Username" in line and idx + 1 < len(lines):
            user = lines[idx + 1]
        if not key and "Generated Master Key" in line and idx + 1 < len(lines):
            key = lines[idx + 1]
    if not user or not key:
        print(f"ERROR: could not parse credentials from {path}")
        sys.exit(2)
    return user, key


def open_first_stage(api: Api, cid: str, sid: str, challenge_times: dict, stage_times: dict) -> bool:
    """Move a competition and its first stage, both created before the start, to their times."""
    code, _ = api.send("PUT", f"/api/challenges/{cid}", challenge_times)
    if code != 200:
        return False
    code, _ = api.send("PUT", f"/api/challenges/{cid}/stages/{sid}", stage_times)
    return code == 200


def create_challenge_and_competitor(api: Api, base: str, title: str,
                                    start: str, future: str) -> tuple[str, str, str]:
    """Create a throwaway challenge + a fresh competitor in it.

    Returns (challenge_id, generated_username, generated_password). The
    challenge has no max_eval_requests so contract tests cannot trip the
    daily submission cap. Admin API only (uses *api*'s session).
    """
    code, data = api.send("POST", "/api/challenges",
                          {"title": title, "description": "created by api_smoke_test.py",
                           "start_time": start, "end_time": future})
    cid2 = data.get("id", "") if code == 201 and isinstance(data, dict) else ""
    comp_user = comp_pass = ""
    if cid2:
        code, data = api.send("POST", "/api/admin/register-competitor",
                              {"name": "Contract", "surname": "Probe", "middle_name": "M",
                               "birth_date": "2006-04-04", "grade": "10",
                               "school": "Contract HS", "city": "Ruse", "challenge_id": cid2})
        comp_user = data.get("generated_username", "") if code == 201 and isinstance(data, dict) else ""
        comp_pass = data.get("generated_password", "") if code == 201 and isinstance(data, dict) else ""
    return cid2, comp_user, comp_pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=os.environ.get("LAVBENCH_BASE", "http://localhost:80"))
    ap.add_argument("--admin-user")
    ap.add_argument("--admin-pass")
    ap.add_argument("--admin-credentials", default="admin_credentials.txt")
    args = ap.parse_args()

    api = Api(args.base)
    if args.admin_user and args.admin_pass:
        admin_user, admin_pass = args.admin_user, args.admin_pass
    else:
        admin_user, admin_pass = read_admin_credentials(args.admin_credentials)

    started = datetime.datetime.now(datetime.timezone.utc)
    now = started.strftime("%Y-%m-%dT%H:%M:%SZ")
    # A first stage is created before its competition starts, then both move to `now`
    later = (started + datetime.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    future = "2027-12-31T00:00:00Z"
    cid = tid = sid = stage_id = comp_user = comp_pass = jury_user = jury_pass = jury_id = comp_id = comp_alias = ""
    pipe_cid = pipe_uid = ""

    # ── 1. Health, docs, swagger (no auth) ──────────────────────────────
    section("1. Health / docs")
    code, data = api.send("GET", "/api/health")
    check("GET /api/health 200 ok", code == 200 and isinstance(data, dict)
          and data.get("status") == "ok", json.dumps(data) if isinstance(data, dict) else "")
    code, data = Api(args.base).send("GET", "/api/status")
    check("GET /api/status 200 without login (Statuspage words)",
          code == 200 and isinstance(data, dict) and data.get("status") in STATUS_WORDS
          and set(data.get("components", {})) == {"api", "scoring", "workspaces"}
          and str(data.get("updated_at", "")).endswith("Z")
          and str(data.get("server_time", "")).endswith("Z"),
          json.dumps(data)[:200] if isinstance(data, dict) else str(data)[:200])
    code, data = api.send("GET", "/apidoc/swagger/")
    check("GET /apidoc/swagger/ 200 HTML", code == 200 and isinstance(data, str) and "<html" in data.lower())
    code, data = api.send("GET", "/apidoc/openapi.json")
    check("GET /apidoc/openapi.json 200 JSON", code == 200 and isinstance(data, dict) and "openapi" in data)

    # ── 2. Auth: bad login, CSRF, good login, me ───────────────────────
    section("2. Auth + CSRF")
    code, data = api.send("POST", "/api/auth/login", {"username": "definitely_missing_user", "password": "x"})
    check("bad login 401 ERR_INVALID_CREDENTIALS", code == 401 and expect_error(data, "ERR_INVALID_CREDENTIALS"))
    code, data = api.send("GET", "/api/auth/csrf-token")
    check("GET /api/auth/csrf-token 200 + cookie", code == 200 and isinstance(data, dict) and "csrf_token" in data)
    api.csrf = data.get("csrf_token", "") if isinstance(data, dict) else ""
    code, data = api.send("POST", "/api/auth/login", {"username": admin_user, "password": admin_pass})
    check("admin login 200", code == 200 and isinstance(data, dict) and data.get("user", {}).get("role") == "admin")
    code, data = api.send("GET", "/api/auth/me")
    check("GET /api/auth/me admin", code == 200 and isinstance(data, dict) and data.get("user", {}).get("role") == "admin")

    # ── 3. Challenge CRUD + validation + CSRF enforcement ──────────────
    section("3. Challenges")
    code, data = api.send("POST", "/api/challenges", {"title": "smoke", "start_time": now, "end_time": now},
                          csrf=False)
    check("no-CSRF POST → 403 ERR_CSRF_FAILED", code == 403 and expect_error(data, "ERR_CSRF_FAILED"))
    code, data = api.send("POST", "/api/challenges",
                          {"title": "smoke", "start_time": future, "end_time": now})
    check("end<start → 422 ERR_INVALID_DATE_RANGE", code == 422 and expect_error(data, "ERR_INVALID_DATE_RANGE"))
    code, data = api.send("POST", "/api/challenges",
                          {"title": "smoke-test-challenge", "description": "created by api_smoke_test.py",
                           "start_time": later, "end_time": future, "double_blind": False,
                           "max_eval_requests": 2})
    if code == 201 and isinstance(data, dict) and data.get("id"):
        cid = data["id"]
    check("POST /api/challenges 201", code == 201 and bool(cid))
    code, data = api.send("PUT", f"/api/challenges/{cid}", {"description": "updated by smoke test"})
    check("PUT /api/challenges/<id> 200", code == 200 and isinstance(data, dict) and data.get("id") == cid)
    code, data = api.send("GET", f"/api/challenges/{cid}")
    check("GET /api/challenges/<id> 200", code == 200 and isinstance(data, dict) and data.get("id") == cid)
    runs = data.get("notebook_runs_available") if isinstance(data, dict) else None
    check("challenge reports notebook_runs_available", isinstance(runs, bool),
          f"notebook_runs_available={runs!r}")
    # One answer for the whole run: without workers or nanoColab only file tasks exist
    notebook_mode = runs is True

    # ── 4. Stages ──────────────────────────────────────────────────────
    section("4. Stages")
    code, data = api.send("POST", f"/api/challenges/{cid}/stages",
                          {"title": "Main stage", "start_time": later, "end_time": future})
    if code == 201 and isinstance(data, dict) and data.get("id"):
        stage_id = data["id"]
    check("POST stages 201", code == 201 and bool(stage_id))
    code, data = api.send("PUT", f"/api/challenges/{cid}/stages/{stage_id}", {"title": "Main stage v2"})
    check("PUT stage 200", code == 200 and isinstance(data, dict) and data.get("title") == "Main stage v2")

    # ── 5. Tasks: multipart create, get, download, parse-notebook ─────
    section("5. Tasks")
    ipynb = json.dumps(MIN_IPYNB).encode()
    # Labels are required before competitors may submit, and the baseline must score against them
    task_fields = {"title": "smoke-task", "stage_id": stage_id, "metrics_config": ACCURACY_METRICS}
    task_data = [("labels.parquet", TINY_LABELS, "hidden"), ("data.csv", b"id,x\n1,2\n", "public")]
    code, data = api.create_task(
        cid, task_fields,
        {"baseline_notebook": ("baseline.ipynb", json.dumps(SCORED_BASELINE_IPYNB).encode())},
        task_data)
    if not notebook_mode:
        refusal = "ERR_NOTEBOOK_RUNS_UNAVAILABLE" if NO_WORKERS else "ERR_NOTEBOOK_MODE_UNAVAILABLE"
        check(f"notebook task without workers or nanoColab → 409 {refusal}",
              code == 409 and expect_error(data, refusal), f"got {code} {str(data)[:200]}")
        # The labels double as the hidden baseline, so the file task scores 1.0
        code, data = api.create_task(
            cid, {**task_fields, "evaluation_mode": "file"}, {},
            [*task_data, ("baseline_submission.parquet", TINY_LABELS, "hidden")])
    if code == 201 and isinstance(data, dict) and data.get("id"):
        tid = data["id"]
    check("POST tasks 201 (multipart)", code == 201 and bool(tid))
    check("task folder name generated", isinstance(data, dict) and data.get("folder_name") == "smoke-task")
    files = data.get("files", []) if isinstance(data, dict) else []
    public = [f for f in files if isinstance(f, dict) and f.get("visibility") == "public"]
    fname = public[0].get("filename", "") if public else ""
    code, data = api.send("GET", f"/api/tasks/{tid}")
    check("GET /api/tasks/<id> 200", code == 200 and isinstance(data, dict) and data.get("id") == tid)
    if fname:
        code, data = api.send("GET", f"/api/tasks/{tid}/download/{fname}")
        check("task file download streams", code == 200 and isinstance(data, str) and len(data) > 0)
    else:
        warn("task file download", "no files in task response")
    code, data = api.multipart("POST", f"/api/challenges/{cid}/parse-notebook",
                               {}, {"file": ("cells.ipynb", ipynb)})
    check("POST parse-notebook 200", code == 200 and isinstance(data, dict) and "cells" in data)
    # The image list answers either way, so the admin forms know whether to offer workspaces
    code, data = api.send("GET", "/api/environment/images")
    nanocolab_on = isinstance(data, dict) and data.get("available") is True
    check("image list → 200 with available", code == 200 and isinstance(data, dict)
          and isinstance(data.get("available"), bool), f"got {code}")
    check("notebook_runs_available needs evaluation workers and nanoColab",
          notebook_mode is (not NO_WORKERS and nanocolab_on),
          f"notebook_runs_available={notebook_mode} nanocolab={nanocolab_on}")
    code, data = api.send("GET", f"/api/challenges/{cid}/environments")
    if nanocolab_on:
        rows = data.get("environments") if code == 200 and isinstance(data, dict) else None
        check("GET environments 200, one row for the one stage",
              isinstance(rows, list) and len(rows) == 1, f"got {code}")
        # Requirements are exact pins of packages that exist; nothing is saved on a refusal
        code, data = save_environment(api, cid, "pandas>=2")
        check("environment requirement pandas>=2 → 422 not_pinned",
              code == 422 and expect_error(data, "ERR_ENVIRONMENT_REQUIREMENTS_INVALID")
              and data.get("field") == "workspace.requirements"
              and data.get("reason") == "not_pinned" and data.get("line") == 1
              and data.get("package") == "pandas", f"got {code} {str(data)[:200]}")
        code, data = save_environment(api, cid, "definitely-not-a-real-package-xyz==1.0")
        check("environment requirement of an unknown package → 422 not_found",
              code == 422 and expect_error(data, "ERR_ENVIRONMENT_REQUIREMENTS_INVALID")
              and data.get("field") == "workspace.requirements"
              and data.get("reason") == "not_found"
              and data.get("package") == "definitely-not-a-real-package-xyz",
              f"got {code} {str(data)[:200]}")
    else:
        check("environment off without nanoColab → 404 ERR_NANOCOLAB_DISABLED",
              code == 404 and expect_error(data, "ERR_NANOCOLAB_DISABLED"))
    if notebook_mode:
        ensure_environment(api, cid)
    check("competition and first stage open now",
          open_first_stage(api, cid, stage_id, {"start_time": now}, {"start_time": now}))

    # ── 6. Competitor lifecycle ────────────────────────────────────────
    section("6. Competitor")
    code, data = api.send("POST", "/api/admin/register-competitor",
                          {"name": "Smoke", "surname": "Tester", "middle_name": "M", "birth_date": "2005-01-01",
                           "grade": "10", "school": "Test HS", "city": "Sofia", "challenge_id": cid})
    if code == 201 and isinstance(data, dict):
        comp_user = data.get("generated_username", "")
        comp_pass = data.get("generated_password", "")
        comp_id = data.get("user", {}).get("id", "")
        comp_alias = data.get("user", {}).get("alias_id", "")
    check("register-competitor 201", code == 201 and bool(comp_user))
    comp = Api(args.base)
    code, data = comp.send("POST", "/api/auth/login", {"username": comp_user, "password": comp_pass})
    check("competitor login 200", code == 200 and isinstance(data, dict) and data.get("user", {}).get("role") == "competitor")
    code, data = comp.send("GET", "/api/auth/csrf-token")
    comp.csrf = data.get("csrf_token", "") if isinstance(data, dict) else ""
    code, data = comp.send("GET", "/api/challenges")
    own = [i for i in data.get("items", []) if i.get("id") == cid] if isinstance(data, dict) else []
    check("competitor sees only own challenge", code == 200 and len(own) == 1)

    # ── 7. Submissions ─────────────────────────────────────────────────
    section("7. Submissions")
    cells = [{"id": 0, "type": "code", "source": "print(1)"}]
    code, data = submit_cells(comp, tid,
                           {"selected_cells": [{}]})
    check("invalid selected_cells → 422 ERR_INVALID_SELECTED_CELLS",
          code == 422 and expect_error(data, "ERR_INVALID_SELECTED_CELLS"))
    code, data = submit_cells(comp, tid,
                           {"selected_cells": ["print(1)"]})
    check("non-dict selected_cells → 422 ERR_INVALID_SELECTED_CELLS",
          code == 422 and expect_error(data, "ERR_INVALID_SELECTED_CELLS"))
    code, data = comp.send("POST", "/api/tasks/00000000-0000-0000-0000-000000000000/submit",
                           {"selected_cells": cells})
    check("unknown task → 404", code == 404)
    if not notebook_mode:
        # Without notebook runs the task is a file task; without workspaces it takes uploads
        code, data = comp.multipart("POST", f"/api/tasks/{tid}/submit-file", {},
                                    {"submission": ("submission.parquet", TINY_LABELS),
                                     "notebook": ("solution.ipynb", ipynb)})
    else:
        code, data = submit_cells(comp, tid, {"selected_cells": cells})
    if code == 202 and isinstance(data, dict) and data.get("submission_id"):
        sid = data["submission_id"]
    check("competitor submit 202 queued", code == 202 and bool(sid) and data.get("status") == "queued")
    code, data = api.send("GET", f"/api/submissions/{sid}")
    st = data.get("status", "") if isinstance(data, dict) else ""
    check("GET submission status valid", code == 200 and st in ("queued", "running", "completed", "failed"), st)
    # Only the competitor selects their final submission; staff never change it
    code, data = api.send("POST", f"/api/submissions/{sid}/select-final")
    check("admin select-final → 403 ERR_ROLE_REQUIRED",
          code == 403 and expect_error(data, "ERR_ROLE_REQUIRED"), f"got {code}")
    # Only a completed run can be selected; this one has only just been queued
    code, data = comp.send("POST", f"/api/submissions/{sid}/select-final")
    _, now_sub = api.send("GET", f"/api/submissions/{sid}")
    finished = isinstance(now_sub, dict) and now_sub.get("status") == "completed"
    check("competitor select-final of an unfinished run → 400 ERR_SUBMISSION_NOT_SELECTABLE",
          (code == 400 and expect_error(data, "ERR_SUBMISSION_NOT_SELECTABLE"))
          or (code == 200 and finished), f"got {code}")
    if not notebook_mode:
        warn("daily limit and kill of a queued notebook run", NOTEBOOK_SKIP)
    else:
        code, data = submit_cells(comp, tid, {"selected_cells": cells})
        sid2 = data.get("submission_id", "") if code == 202 and isinstance(data, dict) else ""
        code, data = submit_cells(comp, tid, {"selected_cells": cells})
        check("3rd submit → 429 ERR_DAILY_LIMIT_REACHED (max_eval_requests=2, failed excluded)",
              code == 429 and expect_error(data, "ERR_DAILY_LIMIT_REACHED"))
        code, data = api.send("POST", f"/api/submissions/{sid2}/kill")
        check("admin kill queued submission 200", code == 200 and isinstance(data, dict) and "killed" in str(data.get("message", "")))
    code, data = comp.send("POST", "/api/admin/register-user",
                           {"name": "X", "surname": "Y", "role": "competitor", "challenge_id": cid})
    check("competitor on admin endpoint → 403", code == 403 and expect_error(data, "ERR_ROLE_REQUIRED"))

    # ── 8. Leaderboard + jury manual points ────────────────────────────
    section("8. Leaderboard")
    code, data = api.send("GET", f"/api/challenges/{cid}/leaderboard")
    check("GET leaderboard 200, 100 rows a page by default", code == 200 and isinstance(data, dict)
          and isinstance(data.get("items"), list) and {"total", "page", "pages"} <= set(data)
          and data.get("per_page") == 100)
    code, data = api.send("GET", f"/api/challenges/{cid}/leaderboard?per_page=1")
    board = data if code == 200 and isinstance(data, dict) else {}
    check("GET leaderboard page of 1 row",
          len(board.get("items", [])) <= 1 and board.get("pages") == board.get("total"),
          f"status={code} pages={board.get('pages')} total={board.get('total')}")
    code, data = comp.send("GET", f"/api/challenges/{cid}/leaderboard?per_page=1")
    own = (data.get("own_row") or {}) if code == 200 and isinstance(data, dict) else {}
    check("competitor leaderboard carries the own row and its page",
          (own.get("entry") or {}).get("user", {}).get("alias_id") == comp_alias and own.get("page", 0) >= 1,
          f"status={code} own_row={json.dumps(own)[:160]}")
    code, data = _post_register(api,
                                {"name": "Jury", "surname": "One", "role": "jury", "jury_challenges": [cid]})
    if code == 201 and isinstance(data, dict):
        jury_user = data.get("generated_username", "")
        jury_pass = data.get("generated_password", "")
        jury_id = data.get("user", {}).get("id", "")
    check("register jury 201", code == 201 and bool(jury_user))
    jury = Api(args.base)
    code, data = jury.send("POST", "/api/auth/login", {"username": jury_user, "password": jury_pass})
    check("jury login 200", code == 200 and isinstance(data, dict) and data.get("user", {}).get("role") == "jury")
    code, data = jury.send("GET", "/api/auth/csrf-token")
    jury.csrf = data.get("csrf_token", "") if isinstance(data, dict) else ""
    code, data = jury.send("POST", f"/api/challenges/{cid}/manual-points",
                           {"user_id": comp_id, "points": {tid: 90}, "reason": "smoke"})
    check("jury manual-points 200", code == 200 and isinstance(data, dict) and data.get("user_id") == comp_id)

    # ── 9. Admin surface ───────────────────────────────────────────────
    section("9. Admin")
    code, data = api.send("GET", "/api/admin/users")
    check("GET /api/admin/users 200", code == 200 and isinstance(data, dict) and isinstance(data.get("items"), list))
    code, data = api.send("GET", "/api/admin/metrics")
    check("GET /api/admin/metrics 200", code == 200 and isinstance(data, dict))
    code, data = api.send("GET", "/api/admin/audit-logs")
    check("GET /api/admin/audit-logs 200", code == 200 and isinstance(data, dict) and isinstance(data.get("logs"), list),
          f"status={code} body={json.dumps(data)[:160] if not isinstance(data, str) else data[:160]}")
    code, data = api.send("GET", "/api/admin/dead-letters")
    check("GET /api/admin/dead-letters 200", code == 200 and isinstance(data, dict) and isinstance(data.get("items"), list))
    code, data = api.send("GET", "/api/admin/submissions/queue")
    check("GET /api/admin/submissions/queue 200", code == 200 and isinstance(data, dict) and isinstance(data.get("items"), list))
    code, data = api.send("GET", "/api/admin/system-status")
    sstatus = data if code == 200 and isinstance(data, dict) else {}
    check("GET /api/admin/system-status 200 (admin)",
          code == 200 and sstatus.get("status") in STATUS_WORDS
          and isinstance(sstatus.get("queues"), list) and isinstance(sstatus.get("workers"), list)
          and isinstance(sstatus.get("submissions"), dict)
          and isinstance(sstatus.get("checks"), dict) and isinstance(sstatus.get("alerts"), list),
          f"keys={sorted(sstatus.keys())[:8]}")
    queue_names = [q.get("name") for q in sstatus.get("queues", []) if isinstance(q, dict)]
    if NO_WORKERS:
        check("system-status always lists only the score queue without workers",
              queue_names[:1] == ["score"] and not {"cpu_queue", "gpu_queue"} & set(queue_names),
              f"queues={queue_names}")
    else:
        check("system-status lists score, cpu_queue and gpu_queue first",
              queue_names[:3] == ["score", "cpu_queue", "gpu_queue"], f"queues={queue_names}")
    wlist = sstatus.get("workers", [])
    spec_keys = ("name", "type", "queues", "online", "last_seen")
    if wlist:
        check("worker heartbeats carry name/type/queues/online/last_seen",
              all(isinstance(w, dict) and all(k in w for k in spec_keys) for w in wlist),
              f"workers={len(wlist)}")
        if not NO_WORKERS:
            check("a CPU worker heartbeat reports cpu_queue",
                  any(w.get("type") == "cpu" and "cpu_queue" in (w.get("queues") or []) for w in wlist),
                  f"types={sorted({w.get('type') for w in wlist if isinstance(w, dict)})}")
    else:
        warn("worker heartbeats",
             "no worker heartbeats (external machines absent) — verified endpoint shape only")
    if EVALUATE or NO_WORKERS:
        scorers = [w.get("name") for w in wlist if isinstance(w, dict) and w.get("online")
                   and "score" in (w.get("queues") or [])]
        check("an online worker consumes the score queue (score service heartbeat)",
              bool(scorers), f"scorers={scorers}")
    if NO_WORKERS:
        alert_codes = {a.get("code") for a in sstatus.get("alerts", []) if isinstance(a, dict)}
        check("no worker alerts without workers (SCORING_NO_CPU_WORKER, QUEUE_NO_CONSUMER)",
              not {"SCORING_NO_CPU_WORKER", "QUEUE_NO_CONSUMER"} & alert_codes,
              f"alerts={sorted(c for c in alert_codes if c)}")
        scoring = sstatus.get("components", {}).get("scoring")
        check("scoring component operational without workers", scoring == "operational",
              f"scoring={scoring} reasons={sstatus.get('reasons', {}).get('scoring')}")
    code, data = api.send("GET", "/api/admin/backups")
    known_backups = data.get("backups", []) if isinstance(data, dict) else []
    check("GET /api/admin/backups 200", code == 200 and isinstance(known_backups, list))

    # ── 10. Backups: trigger + poll ────────────────────────────────────
    section("10. Backups")
    code, data = api.send("POST", "/api/admin/backups/force")
    check("POST backups/force 202", code == 202 and isinstance(data, dict) and data.get("status") == "started")
    # The backup runs as a Celery task on the internal worker (queue: celery),
    # which also handles 20s leaderboard recalculations and may restart mid-run.
    # Poll every second and give it up to 240s so queue backlog/restarts don't flake.
    deadline = time.time() + 240
    created = False
    if code == 202:
        while time.time() < deadline:
            time.sleep(1)
            code, data = api.send("GET", "/api/admin/backups")
            backups = data.get("backups", []) if isinstance(data, dict) else []
            if len(backups) > len(known_backups):
                created = True
                break
    check("backup appears within 240s", created, "see celery_worker logs if failing")

    # ── 11. SSE streams through nginx ──────────────────────────────────
    section("11. SSE")
    # Streams are signal-only: they open with {"info": "connected"} and later send
    # Only {"event": "update"}; clients refetch over REST
    sse = [
        ("leaderboard/live (admin)", f"/api/challenges/{cid}/leaderboard/live", api),
        ("submission logs/live (admin)", f"/api/submissions/{sid}/logs/live", api),
        ("admin backups/live", "/api/admin/backups/live", api),
        ("admin queue/live", "/api/admin/submissions/queue/live", api),
        ("leaderboard/live (competitor)", f"/api/challenges/{cid}/leaderboard/live", comp),
    ]
    for name, path, client in sse:
        payload = client.sse_first_data(path)
        if "__not_sse__" in payload:
            check(f"SSE {name}", False, f"Content-Type={payload['__not_sse__']}")
        elif "__timeout__" in payload or "__eof__" in payload or "__error__" in payload:
            check(f"SSE {name}", False, str(payload))
        elif not isinstance(payload, dict):
            check(f"SSE {name}", False, f"non-JSON payload: {payload}")
        else:
            check(f"SSE {name}", payload == {"info": "connected"}, f"first={payload}")

    # ── 11b. SSE round-trips (coordination pub/sub over the broker Redis) ──
    section("11b. SSE round-trips")
    # queue_updates channel: connection only — no deterministic trigger exists
    # (kill/clear only publish when submissions are still queued, which is
    # worker-timing dependent)
    payload = api.sse_first_data("/api/admin/submissions/queue/live")
    check("SSE queue/live opens with the connected signal (queue_updates channel)",
          payload == {"info": "connected"}, f"first={payload}")
    # leaderboard live round-trip: manual points mark the leaderboard dirty; the
    # 20 s rebuild beat rebuilds it and publishes {"event": "update"}
    if comp_id and tid:
        def _trigger_leaderboard_update() -> None:
            api.send("POST", f"/api/challenges/{cid}/manual-points",
                     {"user_id": comp_id, "points": {tid: 90}, "reason": "smoke"})

        ok, payloads, detail = api.sse_roundtrip(
            f"/api/challenges/{cid}/leaderboard/live", _trigger_leaderboard_update)
        check("SSE leaderboard/live round-trip (beat rebuild → {\"event\": \"update\"})",
              ok, detail)
        check("SSE leaderboard/live sends no payload (signal-only)",
              all(set(p) <= {"info", "event"} for p in payloads),
              str(payloads)[:160])
        check("SSE leaderboard/live initial 'info: connected' event",
              bool(payloads) and payloads[0].get("info") == "connected",
              str(payloads[0])[:120] if payloads else "no payloads collected")
    else:
        warn("SSE leaderboard/live round-trip", "no competitor or task (prior checks failed)")

    # ── 12. Edge cases ─────────────────────────────────────────────────
    section("12. Edge cases")
    anon = Api(args.base)
    code, data = anon.send("GET", "/api/challenges")
    check("anonymous GET challenges → 401 ERR_TOKEN_INVALID",
          code == 401 and expect_error(data, "ERR_TOKEN_INVALID"))
    code, data = anon.send("POST", "/api/auth/login", {"username": "", "password": ""})
    check("empty credentials → 422 ERR_VALIDATION", code == 422 and expect_error(data, "ERR_VALIDATION"))
    code, data = api.send("POST", "/api/challenges",
                          {"title": "", "start_time": now, "end_time": future})
    check("empty title → 422 ERR_VALIDATION", code == 422 and expect_error(data, "ERR_VALIDATION"))
    code, data = api.send("GET", "/api/challenges/00000000-0000-0000-0000-000000000000")
    check("nonexistent challenge → 404", code == 404)
    # Routes removed as dead code must stay gone (the UI submits via /api/tasks/<id>/submit)
    for method, path, label in (
        ("GET", f"/api/challenges/{cid}/export-results", "challenges/<id>/export-results"),
        ("GET", f"/api/tasks/{tid}/leaderboard", "tasks/<id>/leaderboard"),
        ("POST", f"/api/challenges/{cid}/submit", "challenges/<id>/submit"),
    ):
        code, _ = api.send(method, path, {} if method == "POST" else None)
        check(f"removed route {method} {label} → 404/405", code in (404, 405), f"got {code}")
    code, data = api.send("GET", f"/api/tasks/{tid}/download/does-not-exist.ipynb")
    check("missing task file → 404 ERR_FILE_NOT_FOUND", code == 404 and expect_error(data, "ERR_FILE_NOT_FOUND"))
    code, data = api.send("GET", "/api/admin/backups/%2E%2E%2F%2E%2E%2Fetc%2Fpasswd/download")
    check("backup download path traversal → 404", code == 404)
    code, data = jury.send("GET", "/api/admin/backups")
    check("jury GET backups → 403 ERR_ROLE_REQUIRED (admin-only)",
          code == 403 and expect_error(data, "ERR_ROLE_REQUIRED"))
    code, data = jury.send("DELETE", "/api/admin/backups/manual_nonexistent.tar.gz")
    check("jury DELETE backup → 403 ERR_ROLE_REQUIRED", code == 403 and expect_error(data, "ERR_ROLE_REQUIRED"))
    code, data = jury.send("POST", f"/api/challenges/{cid}/manual-points",
                           {"user_id": comp_id, "points": {tid: 150}, "reason": "smoke"})
    check("manual points > 100 → 422 ERR_POINTS_OUT_OF_BOUNDS",
          code == 422 and expect_error(data, "ERR_POINTS_OUT_OF_BOUNDS"))
    code, data = jury.send("POST", f"/api/challenges/{cid}/manual-points",
                           {"user_id": comp_id, "points": {tid: 12.345}, "reason": "smoke"})
    check("manual points with 3 decimals → 422 ERR_POINTS_INVALID",
          code == 422 and expect_error(data, "ERR_POINTS_INVALID"))
    code, data = submit_cells(comp, tid, {"selected_cells": []})
    check("empty selected_cells → 422 ERR_VALIDATION", code == 422 and expect_error(data, "ERR_VALIDATION"))
    if fname:
        code, data = comp.send("GET", f"/api/tasks/{tid}/download/{fname}")
        check("competitor downloads baseline file 200", code == 200)
    code, data = api.send("POST", "/api/challenges",
                          {"title": "edge-other-challenge", "start_time": now, "end_time": future})
    cid2 = data.get("id", "") if isinstance(data, dict) else ""
    if cid2:
        code, data = comp.send("GET", f"/api/challenges/{cid2}")
        check("competitor other challenge → 403 ERR_NOT_REGISTERED",
              code == 403 and expect_error(data, "ERR_NOT_REGISTERED"))
        api.send("DELETE", f"/api/challenges/{cid2}")
    code, data = api.send("POST", f"/api/challenges/{cid}/archive")
    check("archive challenge 200", code == 200 and isinstance(data, dict) and data.get("challenge", {}).get("is_archived") is True)
    comp2 = Api(args.base)
    code, data = comp2.send("POST", "/api/auth/login", {"username": comp_user, "password": comp_pass})
    check("competitor login while archived → 403 ERR_COMPETITION_ARCHIVED",
          code == 403 and expect_error(data, "ERR_COMPETITION_ARCHIVED"))
    code, data = api.send("POST", f"/api/challenges/{cid}/archive")
    check("unarchive challenge 200", code == 200 and isinstance(data, dict) and data.get("challenge", {}).get("is_archived") is False)
    comp = Api(args.base)
    code, data = comp.send("POST", "/api/auth/login", {"username": comp_user, "password": comp_pass})
    check("competitor login after unarchive 200", code == 200)
    code, data = comp.send("GET", "/api/auth/csrf-token")
    comp.csrf = data.get("csrf_token", "") if isinstance(data, dict) else ""
    # The 10th failure locks the username, so the 11th attempt is refused before the password check
    for i in range(11):
        code, data = anon.send("POST", "/api/auth/login", {"username": "rate_limit_probe", "password": "x"})
    check("11th bad login same user → 429 ERR_RATE_LIMIT_EXCEEDED",
          code == 429 and expect_error(data, "ERR_RATE_LIMIT_EXCEEDED"))
    payload = anon.sse_first_data(f"/api/challenges/{cid}/leaderboard/live", timeout=10)
    check("anonymous SSE → 401", "__error__" in payload and "401" in str(payload.get("__error__")))
    # ── 13. Role matrix ────────────────────────────────────────────────
    section("13. Role matrix")
    clients = {"a": api, "j": jury, "c": comp, "n": Api(args.base)}
    matrix = [
        ("POST /api/challenges (create)", "POST", "/api/challenges",
         {"title": "matrix-junk", "start_time": now, "end_time": future},
         {"j": (403, "ERR_ROLE_REQUIRED"), "c": (403, "ERR_ROLE_REQUIRED"), "n": (401, "ERR_TOKEN_INVALID")}),
        ("GET /api/admin/users", "GET", "/api/admin/users", None,
         {"j": (200, None), "c": (403, "ERR_ROLE_REQUIRED"), "n": (401, "ERR_TOKEN_INVALID")}),
        ("GET /api/admin/metrics", "GET", "/api/admin/metrics", None,
         {"j": (200, None), "c": (403, "ERR_ROLE_REQUIRED"), "n": (401, "ERR_TOKEN_INVALID")}),
        ("GET /api/admin/audit-logs", "GET", "/api/admin/audit-logs", None,
         {"j": (403, "ERR_ROLE_REQUIRED"), "c": (403, "ERR_ROLE_REQUIRED"), "n": (401, "ERR_TOKEN_INVALID")}),
        ("GET /api/admin/dead-letters", "GET", "/api/admin/dead-letters", None,
         {"j": (403, "ERR_ROLE_REQUIRED"), "c": (403, "ERR_ROLE_REQUIRED"), "n": (401, "ERR_TOKEN_INVALID")}),
        ("GET /api/admin/backups", "GET", "/api/admin/backups", None,
         {"j": (403, "ERR_ROLE_REQUIRED"), "c": (403, "ERR_ROLE_REQUIRED"), "n": (401, "ERR_TOKEN_INVALID")}),
        ("GET /api/admin/backups/<f>/download", "GET", "/api/admin/backups/missing.tar.gz/download", None,
         {"j": (403, "ERR_ROLE_REQUIRED"), "c": (403, "ERR_ROLE_REQUIRED"), "n": (401, "ERR_TOKEN_INVALID")}),
        ("GET /api/admin/submissions/queue", "GET", "/api/admin/submissions/queue", None,
         {"j": (200, None), "c": (403, "ERR_ROLE_REQUIRED"), "n": (401, "ERR_TOKEN_INVALID")}),
        ("GET /api/admin/system-status", "GET", "/api/admin/system-status", None,
         {"j": (403, "ERR_ROLE_REQUIRED"), "c": (403, "ERR_ROLE_REQUIRED"), "n": (401, "ERR_TOKEN_INVALID")}),
        ("GET /api/jury/system-status", "GET", "/api/jury/system-status", None,
         {"a": (403, "ERR_ROLE_REQUIRED"), "j": (200, None), "c": (403, "ERR_ROLE_REQUIRED"),
          "n": (401, "ERR_TOKEN_INVALID")}),
        ("GET /api/status", "GET", "/api/status", None,
         {"j": (200, None), "c": (200, None), "n": (200, None)}),
        ("GET scores CSV (not finalized)", "GET", f"/api/admin/challenges/{cid}/download-scores-csv", None,
         {"a": (400, None), "j": (400, None), "c": (403, "ERR_ROLE_REQUIRED"), "n": (401, "ERR_TOKEN_INVALID")}),
        ("GET submissions zip", "GET", f"/api/admin/challenges/{cid}/download-submissions-zip", None,
         {"a": (400, None), "j": (400, None), "c": (403, "ERR_ROLE_REQUIRED"), "n": (401, "ERR_TOKEN_INVALID")}),
        ("GET /api/challenges/<id>/export", "GET", f"/api/challenges/{cid}/export", None,
         {"j": (200, None), "c": (403, "ERR_ROLE_REQUIRED"), "n": (401, "ERR_TOKEN_INVALID")}),
        ("GET /api/tasks/<id>", "GET", f"/api/tasks/{tid}", None,
         {"j": (200, None), "c": (200, None), "n": (401, "ERR_TOKEN_INVALID")}),
        ("GET /api/tasks/<id>/submissions", "GET", f"/api/tasks/{tid}/submissions", None,
         {"j": (200, None), "c": (200, None), "n": (401, "ERR_TOKEN_INVALID")}),
        ("GET /api/challenges/<id>/leaderboard", "GET", f"/api/challenges/{cid}/leaderboard", None,
         {"j": (200, None), "c": (200, None), "n": (401, "ERR_TOKEN_INVALID")}),
        ("GET /api/challenges/<id>/submissions", "GET", f"/api/challenges/{cid}/submissions", None,
         {"j": (200, None), "c": (200, None), "n": (401, "ERR_TOKEN_INVALID")}),
        ("POST manual-points", "POST", f"/api/challenges/{cid}/manual-points",
         {"user_id": comp_id, "points": {tid: 1}, "reason": "role-matrix"},
         {"a": (200, None), "c": (403, "ERR_ROLE_REQUIRED"), "n": (401, "ERR_TOKEN_INVALID")}),
        ("POST submit (jury)", "POST", f"/api/tasks/{tid}/submit",
         {"selected_cells": [{"id": 0, "type": "code", "source": "print(1)"}]},
         # Without notebook runs tid is a file task, which refuses cells after the role check
         {"j": (202, None) if notebook_mode else (409, "ERR_TASK_MODE_MISMATCH"),
          "n": (401, "ERR_TOKEN_INVALID")}),
        ("POST parse-notebook (multipart)", "POST", f"/api/challenges/{cid}/parse-notebook",
         {}, {"j": (200, None), "c": (200, None), "n": (401, "ERR_TOKEN_INVALID")},
         {"file": ("cells.ipynb", ipynb)}),
    ]
    for label, method, path, payload, expect, *rest in matrix:
        matrix_run(label, method, path, payload, expect, clients,
                   files=rest[0] if rest else None)
    # Upcoming, so the jury can add its first stage; then both move into the past
    code, data = api.send("POST", "/api/challenges",
                          {"title": "role-throwaway", "start_time": later, "end_time": future})
    role_cid = data.get("id", "") if isinstance(data, dict) else ""
    role_sid = ""
    jury2_id = ""
    if role_cid:
        code, data = _post_register(api,
                                    {"name": "RC", "surname": "One", "middle_name": "M", "birth_date": "2010-01-01",
                                     "grade": "8", "school": "S", "city": "Sofia",
                                     "role": "competitor", "challenge_id": role_cid})
        check("register competitor for throwaway challenge 201",
              code == 201 and isinstance(data, dict))
        code, data = _post_register(api,
                                    {"name": "Jury", "surname": "Two", "role": "jury", "jury_challenges": [role_cid]})
        if code == 201 and isinstance(data, dict):
            jury2_id = data.get("user", {}).get("id", "")
            jury2 = Api(args.base)
            jury2.send("GET", "/api/auth/csrf-token")
            jury2.csrf = jury2.send("GET", "/api/auth/csrf-token")[1]["csrf_token"]
            jury2.send("POST", "/api/auth/login",
                       {"username": data.get("generated_username", ""),
                        "password": data.get("generated_password", "")})
            clients["j2"] = jury2
            matrix_run("POST stages (jury on own challenge)", "POST", f"/api/challenges/{role_cid}/stages",
                       {"title": "RS", "start_time": later, "end_time": future}, {"j2": (201, None)}, clients)
            code, data = api.send("GET", f"/api/challenges/{role_cid}")
            role_sid = data.get("stages", [{}])[0].get("id", "") if isinstance(data, dict) else ""
            past = {"start_time": "2024-01-01T00:00:00Z", "end_time": "2025-12-31T00:00:00Z"}
            if role_sid and not open_first_stage(api, role_cid, role_sid, past, past):
                check("role-throwaway: move into the past", False)
            if role_sid:
                matrix_run("POST stage finalize (jury)", "POST",
                           f"/api/challenges/{role_cid}/stages/{role_sid}/finalize",
                           {"reveal_results": False}, {"j2": (200, None)}, clients)
                matrix_run("POST challenge finalize (jury)", "POST",
                           f"/api/challenges/{role_cid}/finalize",
                           {"reveal_results": False}, {"j2": (200, None), "a": (403, "ERR_ROLE_REQUIRED"),
                                                       "c": (403, "ERR_ROLE_REQUIRED"), "n": (401, "ERR_TOKEN_INVALID")}, clients)
                matrix_run("PUT reveal-results (jury)", "PUT",
                           f"/api/challenges/{role_cid}/reveal-results",
                           {"reveal_results": True}, {"j2": (200, None)}, clients)
                matrix_run("POST archive (jury)", "POST", f"/api/challenges/{role_cid}/archive",
                           None, {"j2": (200, None), "c": (403, "ERR_ROLE_REQUIRED"), "n": (401, "ERR_TOKEN_INVALID")}, clients)
                matrix_run("DELETE challenge (admin)", "DELETE", f"/api/challenges/{role_cid}",
                           None, {"a": (200, None), "j2": (401, "ERR_TOKEN_INVALID")}, clients)
    if jury2_id:
        code, data = api.send("DELETE", f"/api/admin/users/{jury2_id}")
        check("DELETE jury2 user → 404 ERR_USER_NOT_FOUND (challenge cascade)",
              code == 404 and expect_error(data, "ERR_USER_NOT_FOUND"))
    rl_users: list[str] = []
    rl_status, rl_data = 0, None
    for attempt in range(2):
        rl_users, rl_status, rl_data = [], 0, None
        for i in range(25):
            rl_status, rl_data = api.send("POST", "/api/admin/register-user",
                                          {"name": f"RL{i}", "surname": "Probe", "middle_name": "M",
                                           "birth_date": "2010-01-01", "grade": "8", "school": "Test School",
                                           "city": "Sofia", "role": "competitor", "challenge_id": cid})
            if rl_status == 201 and isinstance(rl_data, dict):
                rl_users.append(rl_data.get("user", {}).get("id", ""))
            elif rl_status == 429:
                break
        if attempt == 0 and (rl_status != 429 or not rl_users):
            print("  (admin register budget still cooling down from a prior run — waiting 65s, retrying)")
            time.sleep(65)
            continue
        break
    check("register-user rate limit → 429 ERR_RATE_LIMITED (admin 20/60s budget)",
          rl_status == 429 and expect_error(rl_data, "ERR_RATE_LIMITED") and len(rl_users) >= 15,
          f"status={rl_status} users_created={len(rl_users)}")
    for uid in rl_users:
        api.send("DELETE", f"/api/admin/users/{uid}")
    check("rate-limit test users cleaned up", True)

    # ── 14. Docs endpoints ─────────────────────────────────────────────
    section("14. Docs")
    code, data = api.send("GET", "/api/docs/competitor?lang=en")
    check("GET /api/docs/competitor 200", code == 200 and isinstance(data, dict) and data.get("title"))
    code, data = api.send("GET", "/api/docs/jury?lang=en")
    check("GET /api/docs/jury 200", code == 200 and isinstance(data, dict) and data.get("title"))

    # ── 15. Evaluation E2E (SMOKE_EVALUATE=1 or SMOKE_NO_WORKERS=1) ───
    if EVALUATE or NO_WORKERS:
        section("15. Scoring without workers (file tasks)" if NO_WORKERS
                else "15. Evaluation (notebooks on a worker, scores on the server)")
        try:
            import pandas as pd
            import pyarrow  # noqa: F401

            have_parquet = True
        except ImportError as e:
            have_parquet = False
            warn("eval worker E2E",
                 f"pandas/pyarrow not importable on smoke host ({e}) — skipped")
        if have_parquet:
            code, data = api.send("POST", "/api/admin/register-competitor",
                                  {"name": "Eval", "surname": "Probe", "middle_name": "M",
                                   "birth_date": "2006-02-02", "grade": "10",
                                   "school": "Eval HS", "city": "Plovdiv", "challenge_id": cid})
            ecomp_user = data.get("generated_username", "") if code == 201 and isinstance(data, dict) else ""
            ecomp_pass = data.get("generated_password", "") if code == 201 and isinstance(data, dict) else ""
            ecomp_id = data.get("user", {}).get("id", "") if code == 201 and isinstance(data, dict) else ""
            check("eval: register fresh competitor 201", code == 201 and bool(ecomp_user))
            ecomp = Api(args.base)
            code, data = ecomp.send("POST", "/api/auth/login",
                                    {"username": ecomp_user, "password": ecomp_pass})
            check("eval: competitor login 200", code == 200 and isinstance(data, dict)
                  and data.get("user", {}).get("role") == "competitor")
            code, data = ecomp.send("GET", "/api/auth/csrf-token")
            ecomp.csrf = data.get("csrf_token", "") if isinstance(data, dict) else ""

            # cid was created with max_eval_requests=2 for the earlier daily-limit
            # test. Failed submissions now count toward that quota too, and this
            # section submits 3 evaluations (boom-ci, good, no-parquet) for a
            # fresh competitor — raise the cap so none are quota-rejected.
            code, data = api.send("PUT", f"/api/challenges/{cid}",
                                  {"max_eval_requests": 20})
            check("eval: raise max_eval_requests for eval section 200", code == 200)

            labels_df = pd.DataFrame({"id": [1, 2, 3, 4, 5], "label": [0, 1, 0, 1, 0]})
            labels_buf = io.BytesIO()
            labels_df.to_parquet(labels_buf, index=False)
            worker_ok = False
            if NO_WORKERS:
                print("  (notebook sections 15, 15b-15d and 15g skipped: SMOKE_NO_WORKERS=1)")
            elif not notebook_mode:
                warn("eval: notebook sections 15, 15b, 15b-hf, 15c, 15d, 15g", NOTEBOOK_SKIP)
            else:
                code, live = live_cpu_workers(api)
                worker_ok = bool(live)
                check("eval: live CPU worker heartbeat on cpu_queue (system-status)",
                      worker_ok, f"status={code} live={[w.get('name') for w in live]}")
                if not worker_ok:
                    warn("eval worker E2E",
                         "no CPU worker registered — notebook E2E skipped, file tasks still run "
                         "(SMOKE_EVALUATE=1 requires one)")
            if worker_ok:
                # The auto-baseline must WRITE submission.parquet matching the
                # labels, otherwise it fails and arms ERR_BASELINE_FAILED, which
                # gates the whole task (strict readiness gate) and blocks the
                # competitor submissions below.
                eval_baseline_nb = {
                    "cells": [{"cell_type": "code", "execution_count": None, "metadata": {},
                               "outputs": [],
                               "source": ["import pandas as pd\n",
                                          "pd.DataFrame({'id': [1, 2, 3, 4, 5], "
                                          "'label': [0, 1, 0, 1, 0]})"
                                          ".to_parquet('submission.parquet')\n"]}],
                    "metadata": {"kernelspec": {"display_name": "Python 3", "language": "python",
                                                "name": "python3"}},
                    "nbformat": 4, "nbformat_minor": 5,
                }
                code, data = api.create_task(
                    cid,
                    {"title": "smoke-eval-task", "stage_id": stage_id, "time_limit_sec": "60",
                     "metrics_config": json.dumps(
                         {"accuracy": {"weight": 1.0, "higher_is_better": True}}),
                     "public_eval_percentage": "50"},
                    {"baseline_notebook": ("baseline.ipynb", json.dumps(eval_baseline_nb).encode())},
                    [("labels.parquet", labels_buf.getvalue(), "hidden")])
                eval_tid = data.get("id", "") if code == 201 and isinstance(data, dict) else ""
                check("eval: create task with labels.parquet 201", code == 201 and bool(eval_tid))
                code, data = ecomp.send("GET", f"/api/tasks/{eval_tid}/download/labels.parquet")
                check("eval: competitor labels.parquet download → 403 ERR_ACCESS_DENIED",
                      code == 403 and expect_error(data, "ERR_ACCESS_DENIED"))
                # boom-ci: raises before writing parquet → failed; the stderr
                # traceback is merged into the submission logs.
                reached, sub = submit_and_poll(ecomp, api, cid, eval_tid,
                                               'raise RuntimeError("boom-ci")')
                check("eval: boom-ci submission failed",
                      reached and sub.get("status") == "failed", f"status={sub.get('status')}")
                check("eval: boom-ci traceback in logs",
                      reached and "boom-ci" in str(sub.get("logs", "")),
                      f"logs={str(sub.get('logs', ''))[:200]}")
                # Good submission: writes submission.parquet (labels match ground truth).
                good_code = ("import pandas as pd\n"
                             "pd.DataFrame({'id': [1, 2, 3, 4, 5], 'label': [0, 1, 0, 1, 0]})"
                             ".to_parquet('submission.parquet')\n")
                reached, sub = submit_and_poll(ecomp, api, cid, eval_tid, good_code)
                check("eval: good submission completed",
                      reached and sub.get("status") == "completed", f"status={sub.get('status')}")
                score = sub.get("public_score")
                check("eval: public_score == 1.0 (accuracy)",
                      isinstance(score, (int, float)) and abs(float(score) - 1.0) < 1e-6,
                      f"score={score}")
                et = sub.get("execution_time_ms")
                check("eval: execution_time_ms is a non-negative int",
                      isinstance(et, int) and et >= 0, f"execution_time_ms={et}")
                mpub = sub.get("metrics_payload_public")
                check("eval: metrics_payload_public accuracy 1.0",
                      isinstance(mpub, dict) and abs(float(mpub.get("accuracy", -1)) - 1.0) < 1e-6,
                      f"payload={mpub}")
                # No-parquet: runs fine but never writes submission.parquet.
                reached, sub = submit_and_poll(ecomp, api, cid, eval_tid, "print('no parquet')")
                check("eval: no-parquet submission failed",
                      reached and sub.get("status") == "failed", f"status={sub.get('status')}")
                check("eval: no-parquet error in logs",
                      reached and "submission.parquet" in str(sub.get("logs", "")),
                      f"logs={str(sub.get('logs', ''))[:200]}")
                # Leaderboard: the completed eval submission scores 1.0.
                # The raw leaderboard is cached and only rebuilt by the
                # recalculate-dirty-leaderboards beat task (every 20 s), so poll
                # briefly for the fresh entry instead of asserting immediately.
                ts_score = ts = None
                for _ in range(60):
                    code, data = api.send("GET", f"/api/challenges/{cid}/leaderboard?per_page=200")
                    lb = data.get("items", []) if code == 200 and isinstance(data, dict) else []
                    entry = {}
                    for e in lb:
                        if isinstance(e, dict) and isinstance(e.get("user"), dict) \
                                and e["user"].get("id") == ecomp_id:
                            entry = e
                            break
                    ts = entry.get("task_scores", {}).get(str(eval_tid), {}) if isinstance(entry, dict) else {}
                    ts_score = ts.get("public_score") if isinstance(ts, dict) else None
                    if isinstance(ts_score, (int, float)) and abs(float(ts_score) - 1.0) < 1e-6:
                        break
                    time.sleep(1)
                check("eval: leaderboard task_score 1.0 (fresh competitor)",
                      isinstance(ts_score, (int, float)) and abs(float(ts_score) - 1.0) < 1e-6,
                      f"task_scores={ts}")
                code, data = api.send("DELETE", f"/api/tasks/{eval_tid}")
                check("eval: delete task 200", code == 200 and isinstance(data, dict))

            # ── 15a. File task: hidden baseline, upload, checks ──
            # Runs without a CPU worker: file tasks go straight to the score service
            section("15a. File task (upload)")
            ids = [1, 2, 3, 4, 5]

            def _pq(frame) -> bytes:
                buf = io.BytesIO()
                frame.to_parquet(buf, index=False)
                return buf.getvalue()

            good_pq = _pq(pd.DataFrame({"id": ids, "prediction": [0, 1, 0, 1, 0]}))
            # Every prediction wrong, so the score is 0.0 whichever ids the public split holds
            wrong_pq = _pq(pd.DataFrame({"id": ids, "prediction": [1, 0, 1, 0, 1]}))
            bad_pq = _pq(pd.DataFrame({"id": [1, 2, 3, 4, 99], "prediction": [0, 1, 0, 1, 0]}))
            nb_no_code = json.dumps({"cells": [], "metadata": {}, "nbformat": 4,
                                     "nbformat_minor": 5}).encode()
            nb_bytes_file = json.dumps(MIN_IPYNB).encode()
            code, data = api.create_task(
                cid,
                {"title": "smoke-file-task", "stage_id": stage_id, "evaluation_mode": "file",
                 "metrics_config": json.dumps(
                     {"accuracy": {"weight": 1.0, "higher_is_better": True}}),
                 "public_eval_percentage": "50"},
                {},
                [("train.csv", b"id,x\n1,2\n", "public"),
                 ("labels.parquet", labels_buf.getvalue(), "hidden"),
                 ("baseline_submission.parquet", good_pq, "hidden")])
            file_tid = data.get("id", "") if code == 201 and isinstance(data, dict) else ""
            check("file: create file task 201", code == 201 and bool(file_tid),
                  f"status={code} body={str(data)[:200]}")
            check("file: labels and baseline are hidden",
                  isinstance(data, dict) and {f.get("filename"): f.get("visibility")
                                              for f in data.get("files", [])}
                  == {"train.csv": "public", "labels.parquet": "hidden",
                      "baseline_submission.parquet": "hidden"})
            code, data = api.create_task(
                cid,
                {"title": "smoke-file-bad-baseline", "stage_id": stage_id,
                 "evaluation_mode": "file"},
                {},
                [("labels.parquet", labels_buf.getvalue(), "hidden"),
                 ("baseline_submission.parquet", bad_pq, "hidden")])
            check("file: mismatched baseline → 422 ERR_BASELINE_SUBMISSION_INVALID",
                  code == 422 and expect_error(data, "ERR_BASELINE_SUBMISSION_INVALID"))
            if file_tid:
                reached, base = poll_baseline(api, file_tid, poll_timeout=300)
                check("file: baseline scored on the server",
                      reached and base.get("status") == "completed"
                      and abs(float(base.get("public_score") or 0) - 1.0) < 1e-6,
                      f"status={base.get('status')} score={base.get('public_score')}")
                files = {"submission": ("submission.parquet", wrong_pq),
                         "notebook": ("solution.ipynb", nb_bytes_file)}
                # Without workspaces the upload is the normal path, so the switch does not apply
                code, data = api.send("PUT", f"/api/tasks/{file_tid}/emergency-upload",
                                      {"enabled": True, "reason": "smoke outage drill"})
                check("file: emergency switch without workspaces → 409 ERR_EMERGENCY_NOT_APPLICABLE",
                      code == 409 and expect_error(data, "ERR_EMERGENCY_NOT_APPLICABLE"))
                # The upload checks only the transport; the score step refuses a bad file,
                # which then uses no run
                refusals = (
                    ("notebook without code cells", wrong_pq, nb_no_code, "no_code_cells"),
                    ("wrong ids", bad_pq, nb_bytes_file, "ids_mismatch"),
                )
                for label, parquet_bytes, notebook_bytes, reason in refusals:
                    code, data = ecomp.multipart(
                        "POST", f"/api/tasks/{file_tid}/submit-file", {},
                        {"submission": ("submission.parquet", parquet_bytes),
                         "notebook": ("solution.ipynb", notebook_bytes)})
                    accepted = code == 202 and isinstance(data, dict)
                    refused_sid = data.get("submission_id", "") if accepted else ""
                    check(f"file: {label} → 202", bool(refused_sid), f"status={code}")
                    if refused_sid:
                        reached, sub = poll_submission(api, refused_sid, poll_timeout=300)
                        check(f"file: {label} → refused ({reason}), not counted",
                              reached and sub.get("detailed_status") == "refused"
                              and sub.get("failure_code") == "invalid_file"
                              and (sub.get("refusal") or {}).get("reason") == reason,
                              f"status={sub.get('detailed_status')} refusal={sub.get('refusal')}")
                code, data = ecomp.multipart(
                    "POST", f"/api/tasks/{file_tid}/submit-file", {}, files)
                file_sid = data.get("submission_id", "") if code == 202 and isinstance(data, dict) else ""
                check("file: upload accepted 202", bool(file_sid),
                      f"status={code} body={str(data)[:200]}")
                code, data = ecomp.multipart(
                    "POST", f"/api/tasks/{file_tid}/submit-file", {}, files)
                check("file: same file again → 409 ERR_SUBMISSION_DUPLICATE",
                      code == 409 and expect_error(data, "ERR_SUBMISSION_DUPLICATE"))
                if file_sid:
                    reached, sub = poll_submission(api, file_sid, poll_timeout=300)
                    score = sub.get("public_score")
                    check("file: submission scored on the server (all wrong → 0.0)",
                          reached and sub.get("status") == "completed"
                          and isinstance(score, (int, float)) and abs(float(score)) < 1e-6,
                          f"status={sub.get('status')} score={score} "
                          f"logs={str(sub.get('logs', ''))[:200]}")
                    stored = json.loads(sub.get("code_cells") or "[]")
                    check("file: origin, size and the notebook's code cells recorded",
                          sub.get("origin") == "upload"
                          and sub.get("artifact_size") == len(wrong_pq)
                          and [c.get("source") for c in stored]
                          == ["import pandas as pd\nprint('ok')\n"],
                          f"origin={sub.get('origin')} cells={stored}")
                    code, _data = api.send("GET", f"/api/submissions/{file_sid}/files/parquet")
                    check("file: admin downloads the Parquet 200", code == 200
                          and ".parquet" in api.last_headers.get("Content-Disposition", ""))
                    code, _data = api.send("GET", f"/api/submissions/{file_sid}/files/notebook")
                    check("file: admin downloads the notebook 200", code == 200)
                    code, _data = ecomp.send("GET", f"/api/submissions/{file_sid}/files/parquet")
                    check("file: competitor cannot use the jury download (403)", code == 403)
                code, data = api.send("DELETE", f"/api/tasks/{file_tid}")
                check("file: delete file task 200", code == 200)

            # ── 15a-ce. File task with a custom evaluator (scored on the server) ──
            section("15a-ce. File task with a custom evaluator (server)")
            code, data = api.create_task(
                cid,
                {"title": "smoke-ce-file", "stage_id": stage_id, "evaluation_mode": "file",
                 "metrics_config": CUSTOM_METRICS, "public_eval_percentage": "50"},
                {"evaluator_script": ("evaluator.py", CE_OK_EVALUATOR.encode())},
                [("labels.parquet", labels_buf.getvalue(), "hidden"),
                 ("baseline_submission.parquet", good_pq, "hidden")])
            ce_file_tid = data.get("id", "") if code == 201 and isinstance(data, dict) else ""
            check("15a-ce: file task with a working evaluator 201", bool(ce_file_tid),
                  f"status={code} body={str(data)[:200]}")
            if ce_file_tid:
                # With labels and baseline_submission.parquet in place the self-test scores them
                raising = CE_META + ("def evaluate(df_sub, df_labels, options):\n"
                                     "    raise RuntimeError('boom-file-eval')\n")
                code, data = api.multipart("PUT", f"/api/tasks/{ce_file_tid}", {},
                                           {"evaluator_script": ("evaluator.py", raising.encode())})
                reason = data.get("reason") if isinstance(data, dict) else None
                check("15a-ce: evaluator failing on the task's sample → 422 "
                      "ERR_EVALUATOR_SELF_TEST_FAILED (evaluator_crashed)",
                      code == 422 and expect_error(data, "ERR_EVALUATOR_SELF_TEST_FAILED")
                      and reason == "evaluator_crashed", f"got {code} reason={reason}")
                reached, base = poll_baseline(api, ce_file_tid, poll_timeout=300)
                mpub = base.get("metrics_payload_public")
                cev = mpub.get("custom_score") if isinstance(mpub, dict) else None
                check("15a-ce: baseline scored by the custom evaluator "
                      "(custom_score 1.0, evaluator_sha256)",
                      reached and base.get("status") == "completed"
                      and isinstance(cev, (int, float)) and abs(float(cev) - 1.0) < 1e-6
                      and bool(base.get("evaluator_sha256")),
                      f"status={base.get('status')} payload={mpub} "
                      f"sha={base.get('evaluator_sha256')}")
                api.send("DELETE", f"/api/tasks/{ce_file_tid}")

            if worker_ok:
                # ── 15b. Asset pipeline (cache, re-upload) ──
                section("15b. Asset pipeline (worker-backed)")
                code, data = api.send("POST", "/api/challenges",
                                      {"title": "smoke-asset-pipeline",
                                       "description": "asset pipeline smoke",
                                       "start_time": later, "end_time": future,
                                       "max_eval_requests": 50})
                pipe_cid = data.get("id", "") if code == 201 and isinstance(data, dict) else ""
                check("15b: create pipeline challenge 201", code == 201 and bool(pipe_cid))
                code, data = api.send("POST", "/api/admin/register-competitor",
                                      {"name": "Pipe", "surname": "Probe", "middle_name": "M",
                                       "birth_date": "2006-03-03", "grade": "10",
                                       "school": "Pipe HS", "city": "Varna", "challenge_id": pipe_cid})
                pipe_user = data.get("generated_username", "") if code == 201 and isinstance(data, dict) else ""
                pipe_pass = data.get("generated_password", "") if code == 201 and isinstance(data, dict) else ""
                pipe_uid = data.get("user", {}).get("id", "") if code == 201 and isinstance(data, dict) else ""
                check("15b: register pipeline competitor 201", code == 201 and bool(pipe_user))
                pipe = Api(args.base)
                code, data = pipe.send("POST", "/api/auth/login",
                                       {"username": pipe_user, "password": pipe_pass})
                check("15b: pipeline competitor login 200", code == 200 and isinstance(data, dict))
                code, data = pipe.send("GET", "/api/auth/csrf-token")
                pipe.csrf = data.get("csrf_token", "") if isinstance(data, dict) else ""
                ensure_environment(api, pipe_cid, "15b: ")
                code, _ = api.send("PUT", f"/api/challenges/{pipe_cid}", {"start_time": now})
                check("15b: pipeline challenge opens now", code == 200, f"got {code}")

                pipe_labels = pd.DataFrame({"id": [1], "value": [7]})
                labels_buf = io.BytesIO()
                pipe_labels.to_parquet(labels_buf, index=False)
                pipe_nb = {
                    "cells": [{"cell_type": "code", "execution_count": None, "metadata": {},
                               "outputs": [],
                               "source": ["import pandas as pd\n",
                                          "pd.DataFrame({'id': [1], 'value': [7]})"
                                          ".to_parquet('submission.parquet')\n"]}],
                    "metadata": {"kernelspec": {"display_name": "Python 3", "language": "python",
                                                "name": "python3"}},
                    "nbformat": 4,
                    "nbformat_minor": 5,
                }
                nb_bytes = json.dumps(pipe_nb).encode()
                pipe_fields = {"time_limit_sec": "60",
                               "metrics_config": json.dumps(
                                   {"accuracy": {"weight": 1.0, "higher_is_better": True}}),
                               "public_eval_percentage": "50", "max_submissions_per_period": "50"}
                # The baseline notebook above WRITES submission.parquet so the
                # auto-baseline completes and never arms ERR_BASELINE_FAILED.
                # The run mirrors the workspace: cwd /workspace/<folder>, the task files
                # beside the notebook, read-only originals in /competition/<folder>
                read_code = ("import os\n"
                             "import pandas as pd\n"
                             "_folder = os.path.basename(os.getcwd())\n"
                             "_ok = os.getcwd() == f'/workspace/{_folder}'\n"
                             "_ok = _ok and os.path.isfile(f'/competition/{_folder}/data.txt')\n"
                             "_ok = _ok and os.environ.get('OMP_NUM_THREADS', '').isdigit()\n"
                             "with open('data.txt') as _f:\n"
                             "    _v = int(_f.read().strip())\n"
                             "pd.DataFrame({'id': [1], 'value': [_v if _ok else 0]})"
                             ".to_parquet('submission.parquet')\n")

                # (a) asset cache: fresh data beside the notebook, then
                # changed-file relsync (same filename, new saved_name).
                code, data = api.create_task(
                    pipe_cid,
                    {"title": "smoke-cache-task", **pipe_fields},
                    {"baseline_notebook": ("baseline.ipynb", nb_bytes)},
                    [("labels.parquet", labels_buf.getvalue(), "hidden"),
                     ("data.txt", b"7", "public")])
                cache_tid = data.get("id", "") if code == 201 and isinstance(data, dict) else ""
                check("15b: create cache task 201", code == 201 and bool(cache_tid))
                prev_saved = ""
                if code == 201 and isinstance(data, dict):
                    for f in data.get("files", []):
                        if isinstance(f, dict) and f.get("filename") == "data.txt":
                            prev_saved = f.get("saved_name", "")
                reached, sub = submit_and_poll(pipe, api, pipe_cid, cache_tid, read_code,
                                               poll_timeout=900.0)
                score = sub.get("public_score") if isinstance(sub, dict) else None
                check("15b: cache first run — the workspace layout serves the fresh file "
                      "(score 1.0)",
                      reached and sub.get("status") == "completed"
                      and isinstance(score, (int, float)) and abs(float(score) - 1.0) < 1e-6,
                      f"status={sub.get('status')} score={score}")
                code, data = api.put_raw(f"/api/tasks/{cache_tid}/files/data.txt", b"9")
                new_saved = ""
                data_entries = 0
                if code == 200 and isinstance(data, dict):
                    for f in data.get("files", []):
                        if isinstance(f, dict) and f.get("filename") == "data.txt":
                            data_entries += 1
                            new_saved = f.get("saved_name", "")
                check("15b: re-upload rotates saved_name (cache change marker)",
                      code == 200 and data_entries == 1 and bool(prev_saved)
                      and new_saved != prev_saved,
                      f"prev={prev_saved} new={new_saved}")
                reached, sub = submit_and_poll(pipe, api, pipe_cid, cache_tid, read_code,
                                               poll_timeout=900.0)
                score = sub.get("public_score") if isinstance(sub, dict) else None
                check("15b: relsync — re-uploaded file served on next run (score 0.0)",
                      reached and sub.get("status") == "completed"
                      and isinstance(score, (int, float)) and abs(float(score) - 0.0) < 1e-6,
                      f"status={sub.get('status')} score={score}")

                # The ticked cells run in order in one kernel; a failing cell is named,
                # with the file hint, and staff can download the executed notebook
                cells = ["print('kernel-first')",
                         "%time _x = 1\n!echo kernel-shell",
                         "open('data/data.txt')"]
                code, data = submit_cells(pipe, cache_tid, {"selected_cells": [
                    {"id": n, "type": "code", "source": src} for n, src in enumerate(cells)]})
                kern_sid = data.get("submission_id", "") if code == 202 and isinstance(data, dict) else ""
                check("15b: multi-cell kernel submission 202 queued", code == 202 and bool(kern_sid))
                reached, sub = poll_submission(api, kern_sid, poll_timeout=900.0)
                klogs = str(sub.get("logs", "")) if isinstance(sub, dict) else ""
                check("15b: a failing cell fails the run as the student's error",
                      reached and sub.get("status") == "failed"
                      and sub.get("failure_code") == "runtime_error",
                      f"status={sub.get('status')} failure={sub.get('failure_code')}")
                check("15b: the log streams each cell and names the failing one with a hint",
                      all(part in klogs for part in (
                          "--- Cell 1 of 3 ---", "kernel-first", "Wall time", "kernel-shell",
                          "Error in cell 3 of 3", "FileNotFoundError",
                          "'data/data.txt' is not one of them")),
                      klogs[-400:])
                check("15b: staff see the executed notebook",
                      sub.get("has_executed_notebook") is True,
                      f"has_executed_notebook={sub.get('has_executed_notebook')}")
                code, data = api.send("GET", f"/api/submissions/{kern_sid}/files/executed")
                executed = {}
                if code == 200 and isinstance(data, str):
                    try:
                        executed = json.loads(data)
                    except json.JSONDecodeError:
                        executed = {}
                counts = [c.get("execution_count") for c in executed.get("cells", [])]
                check("15b: the executed notebook downloads with its outputs",
                      code == 200 and counts == [1, 2, 3], f"status={code} counts={counts}")
                code, data = pipe.send("GET", f"/api/submissions/{kern_sid}/files/executed")
                check("15b: competitors cannot download the executed notebook", code == 403,
                      f"got {code}")

                # (b) a file re-uploaded mid-execution must not kill or poison the
                # in-flight run; it completes with the data it read at start.
                code, data = api.create_task(
                    pipe_cid,
                    {"title": "smoke-midrun-task", **pipe_fields},
                    {"baseline_notebook": ("baseline.ipynb", nb_bytes)},
                    [("labels.parquet", labels_buf.getvalue(), "hidden"),
                     ("data.txt", b"7", "public")])
                mid_tid = data.get("id", "") if code == 201 and isinstance(data, dict) else ""
                check("15b: create midrun task 201", code == 201 and bool(mid_tid))
                mid_code = ("import pandas as pd\n"
                            "import time\n"
                            "with open('data.txt') as _f:\n"
                            "    _v = int(_f.read().strip())\n"
                            "time.sleep(12)\n"
                            "pd.DataFrame({'id': [1], 'value': [_v]})"
                            ".to_parquet('submission.parquet')\n")
                code, data = submit_cells(pipe, mid_tid,
                                       {"selected_cells": [{"id": 0, "type": "code",
                                                            "source": mid_code}]})
                mid_sid = data.get("submission_id", "") if code == 202 and isinstance(data, dict) else ""
                check("15b: midrun submission 202 queued", code == 202 and bool(mid_sid))
                # Wait for running_inference: "running" starts earlier, while the worker
                # pulls the environment image and syncs the task files, so a PUT landing then feeds
                # the run the new data.txt. By running_inference the files are copied
                # into the sandbox and a re-upload can no longer reach this run.
                running = False
                for _ in range(120):
                    time.sleep(1)
                    c2, d2 = api.send("GET", f"/api/submissions/{mid_sid}")
                    if (c2 == 200 and isinstance(d2, dict)
                            and d2.get("detailed_status") == "running_inference"):
                        running = True
                        break
                check("15b: submission reaches running_inference (files synced, container started)",
                      running, f"status={d2.get('status') if isinstance(d2, dict) else d2} "
                               f"detail={d2.get('detailed_status') if isinstance(d2, dict) else ''}")
                code, data = api.put_raw(f"/api/tasks/{mid_tid}/files/data.txt", b"9")
                check("15b: re-upload PUT mid-run 200",
                      code == 200 and isinstance(data, dict))
                reached, sub = poll_submission(api, mid_sid, poll_timeout=900.0)
                score = sub.get("public_score") if isinstance(sub, dict) else None
                check("15b: in-flight run survives the re-upload (completed, score 1.0)",
                      reached and sub.get("status") == "completed"
                      and isinstance(score, (int, float)) and abs(float(score) - 1.0) < 1e-6,
                      f"status={sub.get('status')} score={score}")

                # (c) verdict replay + enforced run cleanup:
                # unchanged task re-runs identically (no-transfer parity) …
                reached, sub = submit_and_poll(pipe, api, pipe_cid, cache_tid, read_code,
                                               poll_timeout=900.0)
                score = sub.get("public_score") if isinstance(sub, dict) else None
                check("15b: verdict replay — unchanged task re-runs identically (score 0.0)",
                      reached and sub.get("status") == "completed"
                      and isinstance(score, (int, float)) and abs(float(score) - 0.0) < 1e-6,
                      f"status={sub.get('status')} score={score}")
                code, data = api.send("GET", f"/api/tasks/{cache_tid}")
                problems = data.get("problem_codes") if code == 200 and isinstance(data, dict) else None
                check("15b: replay run left the task healthy (no problem codes)",
                      code == 200 and not problems, f"problem_codes={problems}")
                # … and an over-time run is reclaimed by the enforced time
                # limit (watchdog analog), then vanishes from the admin queue.
                code, data = api.create_task(
                    pipe_cid,
                    {"title": "smoke-timeout-task", **pipe_fields, "time_limit_sec": "4"},
                    {"baseline_notebook": ("baseline.ipynb", nb_bytes)},
                    [("labels.parquet", labels_buf.getvalue(), "hidden")])
                to_tid = data.get("id", "") if code == 201 and isinstance(data, dict) else ""
                check("15b: create tiny-time-limit task 201", code == 201 and bool(to_tid))
                code, data = submit_cells(pipe, to_tid,
                                       {"selected_cells": [{"id": 0, "type": "code",
                                                            "source": "import time\n"
                                                                      "time.sleep(120)\n"}]})
                to_sid = data.get("submission_id", "") if code == 202 and isinstance(data, dict) else ""
                check("15b: over-time submission 202 queued", code == 202 and bool(to_sid))
                reached, sub = poll_submission(api, to_sid, poll_timeout=900.0)
                check("15b: over-time run reclaimed (failed at enforced limit)",
                      reached and sub.get("status") == "failed",
                      f"status={sub.get('status')}")
                logs_l = str(sub.get("logs", "")).lower() if isinstance(sub, dict) else ""
                check("15b: time-limit kill logged",
                      "timeout" in logs_l or "limit" in logs_l, logs_l[:160])
                check("15b: the killed run's log shows the cell that was running",
                      "--- cell 1 of 1 ---" in logs_l, logs_l[:160])
                code, data = api.send("GET", "/api/admin/submissions/queue")
                items = data.get("items", []) if code == 200 and isinstance(data, dict) else []
                queue_ids = [str(i.get("id", "")) for i in items if isinstance(i, dict)]
                check("15b: reclaimed run absent from the admin queue",
                      code == 200 and to_sid not in queue_ids,
                      f"queue_len={len(queue_ids)}")
                for tdel in (cache_tid, mid_tid, to_tid):
                    if tdel:
                        api.send("DELETE", f"/api/tasks/{tdel}")

                # ── 15b-hf. Hugging Face ZIP mounted read-only in the sandbox ──
                section("15b-hf. Hugging Face ZIP in the sandbox")
                hf_buf = io.BytesIO()
                with zipfile.ZipFile(hf_buf, "w", zipfile.ZIP_DEFLATED) as hf_archive:
                    hf_archive.writestr("models/acme/tiny/config.json", '{"model_type": "bert"}')
                    hf_archive.writestr("models/acme/tiny/.gitattributes", "*.bin lfs\n")
                    hf_archive.writestr("datasets/acme/reviews/train.txt", "7")
                code, data = api.create_task(
                    pipe_cid,
                    {"title": "smoke-hf-zip-task", **pipe_fields},
                    {"baseline_notebook": ("baseline.ipynb", nb_bytes)},
                    [("labels.parquet", labels_buf.getvalue(), "hidden"),
                     ("data.txt", b"7", "public")])
                zip_tid = data.get("id", "") if code == 201 and isinstance(data, dict) else ""
                check("15b-hf: create notebook task with a public file 201",
                      code == 201 and bool(zip_tid))
                code, data = api.put_raw(f"/api/tasks/{zip_tid}/hf-zip", hf_buf.getvalue(),
                                         "application/zip")
                check("15b-hf: PUT hf-zip 200 with folders and the skipped hidden file",
                      code == 200 and isinstance(data, dict)
                      and data.get("hf_folders") == ["datasets/acme/reviews", "models/acme/tiny"]
                      and data.get("hf_skipped_count") == 1,
                      f"status={code} body={str(data)[:200]}")
                code, data = pipe.send("GET", f"/api/tasks/{zip_tid}")
                check("15b-hf: competitor sees the HF folders",
                      code == 200 and isinstance(data, dict)
                      and data.get("hf_folders") == ["datasets/acme/reviews", "models/acme/tiny"])
                hf_code = (
                    "import json, os\n"
                    "import pandas as pd\n"
                    "ok = True\n"
                    "with open('../models/acme/tiny/config.json') as f:\n"
                    "    ok = ok and json.load(f)['model_type'] == 'bert'\n"
                    "with open('../datasets/acme/reviews/train.txt') as f:\n"
                    "    v = int(f.read())\n"
                    "with open('data.txt') as f:\n"
                    "    ok = ok and int(f.read()) == v\n"
                    "ok = ok and os.environ.get('HF_HUB_OFFLINE') == '1'\n"
                    "ok = ok and os.environ.get('TRANSFORMERS_OFFLINE') == '1'\n"
                    "ok = ok and not os.path.exists('../models/acme/tiny/.gitattributes')\n"
                    # The datasets skeleton: Docker kept its symlinks, its folders are writable
                    # and the data behind them stays read-only
                    "ok = ok and os.environ.get('HF_DATASETS_CACHE') == '/workspace/datasets'\n"
                    "ok = ok and os.readlink('../datasets/acme/reviews/train.txt')"
                    " == '/competition/datasets/acme/reviews/train.txt'\n"
                    "open('../datasets/acme/reviews/cache.lock', 'w').close()\n"
                    "try:\n"
                    "    open('../datasets/acme/reviews/train.txt', 'a')\n"
                    "    ok = False\n"
                    "except OSError:\n"
                    "    pass\n"
                    "try:\n"
                    "    open('../models/acme/tiny/new.txt', 'w')\n"
                    "    ok = False\n"
                    "except OSError:\n"
                    "    pass\n"
                    "print('hf-check', ok, sorted(os.listdir('..')))\n"
                    "pd.DataFrame({'id': [1], 'value': [v if ok else 0]})"
                    ".to_parquet('submission.parquet')\n"
                )
                reached, sub = submit_and_poll(pipe, api, pipe_cid, zip_tid, hf_code,
                                               poll_timeout=900.0)
                score = sub.get("public_score") if isinstance(sub, dict) else None
                check("15b-hf: notebook reads ../models and ../datasets read-only, offline, "
                      "through a writable datasets skeleton of symlinks (score 1.0)",
                      reached and sub.get("status") == "completed"
                      and isinstance(score, (int, float)) and abs(float(score) - 1.0) < 1e-6,
                      f"status={sub.get('status')} score={score} "
                      f"logs={str(sub.get('logs', ''))[-300:] if isinstance(sub, dict) else ''}")
                code, data = api.send("DELETE", f"/api/tasks/{zip_tid}/hf-zip")
                check("15b-hf: DELETE hf-zip 200", code == 200
                      and isinstance(data, dict) and data.get("hf_folders") == [])
                if zip_tid:
                    api.send("DELETE", f"/api/tasks/{zip_tid}")

                # ── 15c. Kill semantics (worker-backed) ─────────────────
                section("15c. Kill semantics (worker-backed)")
                code, data = api.create_task(
                    pipe_cid,
                    {"title": "smoke-kill-task", **pipe_fields, "time_limit_sec": "120"},
                    {"baseline_notebook": ("baseline.ipynb", nb_bytes)},
                    [("labels.parquet", labels_buf.getvalue(), "hidden")])
                kill_tid = data.get("id", "") if code == 201 and isinstance(data, dict) else ""
                check("15c: create kill task 201", code == 201 and bool(kill_tid))
                code, data = submit_cells(pipe, kill_tid,
                                       {"selected_cells": [{"id": 0, "type": "code",
                                                            "source": "import time\ntime.sleep(120)\n"}]})
                kill_sid = data.get("submission_id", "") if code == 202 and isinstance(data, dict) else ""
                check("15c: killable submission 202 queued", code == 202 and bool(kill_sid))
                running = False
                for _ in range(120):
                    time.sleep(1)
                    c2, d2 = api.send("GET", f"/api/submissions/{kill_sid}")
                    if c2 == 200 and isinstance(d2, dict) and d2.get("status") == "running":
                        running = True
                        break
                check("15c: submission reaches running (before kill)",
                      running, f"status={d2.get('status') if isinstance(d2, dict) else d2}")
                code, data = ecomp.send("POST", f"/api/submissions/{kill_sid}/kill")
                check("15c: cross-user competitor kill → 403 ERR_SUBMISSION_KILL_DENIED",
                      code == 403 and expect_error(data, "ERR_SUBMISSION_KILL_DENIED"), f"got {code}")
                code, data = api.send("POST", f"/api/submissions/{kill_sid}/kill")
                check("15c: admin kill 200", code == 200 and isinstance(data, dict), f"got {code}")
                code, data = api.send("GET", f"/api/submissions/{kill_sid}")
                dstat = data if code == 200 and isinstance(data, dict) else {}
                check("15c: killed submission status failed + detailed_status killed",
                      code == 200 and dstat.get("status") == "failed"
                      and dstat.get("detailed_status") == "killed",
                      f"status={dstat.get('status')} detailed={dstat.get('detailed_status')}")
                code, data = api.send("POST", f"/api/submissions/{kill_sid}/kill")
                check("15c: re-kill → 400 ERR_SUBMISSION_NOT_KILLABLE",
                      code == 400 and expect_error(data, "ERR_SUBMISSION_NOT_KILLABLE"), f"got {code}")
                if kill_tid:
                    api.send("DELETE", f"/api/tasks/{kill_tid}")

                # ── 15d. Pixel-mask metric E2E (SMOKE_PIXEL_ACCURACY=1) ─
                if os.environ.get("SMOKE_PIXEL_ACCURACY") == "1":
                    section("15d. Pixel-mask metric (worker-backed)")
                    mask_true = bytes([0, 1, 0, 1, 0, 1, 0, 1, 1, 0, 1, 0, 1, 0, 1, 0])
                    mask_repr = repr(mask_true)
                    labels_df = pd.DataFrame({"id": [1], "label": [mask_true]})
                    labels_buf2 = io.BytesIO()
                    labels_df.to_parquet(labels_buf2, index=False)
                    mask_nb = {
                        "cells": [{"cell_type": "code", "execution_count": None, "metadata": {},
                                   "outputs": [],
                                   "source": ["import pandas as pd\n",
                                              f"pd.DataFrame({{'id': [1], 'prediction': [{mask_repr}]}})"
                                              ".to_parquet('submission.parquet')\n"]}],
                        "metadata": {"kernelspec": {"display_name": "Python 3", "language": "python",
                                                    "name": "python3"}},
                        "nbformat": 4,
                        "nbformat_minor": 5,
                    }
                    code, data = api.create_task(
                        pipe_cid,
                        {"title": "smoke-mask-task", **pipe_fields,
                         "metrics_config": json.dumps(
                             {"pixel_accuracy": {"weight": 1.0, "higher_is_better": True}})},
                        {"baseline_notebook": ("baseline.ipynb", json.dumps(mask_nb).encode())},
                        [("labels.parquet", labels_buf2.getvalue(), "hidden")])
                    mask_tid = data.get("id", "") if code == 201 and isinstance(data, dict) else ""
                    check("15d: create pixel-mask task 201", code == 201 and bool(mask_tid))
                    if mask_tid:
                        good_mask_src = (
                            "import pandas as pd\n"
                            f"pd.DataFrame({{'id': [1], 'prediction': [{mask_repr}]}})"
                            ".to_parquet('submission.parquet')\n"
                        )
                        reached, sub = submit_and_poll(pipe, api, pipe_cid, mask_tid,
                                                       good_mask_src, poll_timeout=900.0)
                        score = sub.get("public_score") if isinstance(sub, dict) else None
                        check("15d: exact mask verifies at 1.0 (pixel_accuracy)",
                              reached and sub.get("status") == "completed"
                              and isinstance(score, (int, float)) and abs(float(score) - 1.0) < 1e-6,
                              f"status={sub.get('status')} score={score}")
                        wrong_repr = repr(bytes([1, 1, 0, 1, 0, 1, 0, 1, 1, 0, 1, 0, 1, 0, 1, 0]))
                        reached, sub = submit_and_poll(pipe, api, pipe_cid, mask_tid,
                                                       "import pandas as pd\n"
                                                       f"pd.DataFrame({{'id': [1], 'prediction': [{wrong_repr}]}})"
                                                       ".to_parquet('submission.parquet')\n",
                                                       poll_timeout=900.0)
                        score = sub.get("public_score") if isinstance(sub, dict) else None
                        check("15d: single-pixel flip penalized (0.9375)",
                              reached and sub.get("status") == "completed"
                              and isinstance(score, (int, float)) and abs(float(score) - 0.9375) < 1e-6,
                              f"status={sub.get('status')} score={score}")
                        api.send("DELETE", f"/api/tasks/{mask_tid}")

                # ── 15g. Custom evaluator E2E (notebook task, scored on the server) ──
                section("15g. Custom evaluator (notebook on a worker, scored on the server)")
                ce_labels = pd.DataFrame({"id": [1, 2, 3, 4, 5], "label": [0, 1, 0, 1, 0]})
                ce_labels_buf = io.BytesIO()
                ce_labels.to_parquet(ce_labels_buf, index=False)
                ce_baseline = ("import pandas as pd\n"
                               "pd.DataFrame({'id': [1, 2, 3, 4, 5], 'prediction': [0, 1, 0, 1, 0]})"
                               ".to_parquet('submission.parquet')\n")
                ce_baseline_nb = {
                    "cells": [{"cell_type": "code", "execution_count": None, "metadata": {},
                               "outputs": [], "source": [ce_baseline]}],
                    "metadata": {"kernelspec": {"display_name": "Python 3", "language": "python",
                                                "name": "python3"}},
                    "nbformat": 4, "nbformat_minor": 5,
                }
                ce_meta = CE_META
                ce_pred_source = ("import pandas as pd\n"
                                  "pd.DataFrame({'id': [1, 2, 3, 4, 5], "
                                  "'prediction': [0, 1, 0, 1, 0]})"
                                  ".to_parquet('submission.parquet')\n")

                def ce_create(ce_title: str, eval_code: str):
                    return api.create_task(
                        pipe_cid,
                        {"title": ce_title, **pipe_fields, "metrics_config": CUSTOM_METRICS},
                        {"baseline_notebook": ("baseline.ipynb", json.dumps(ce_baseline_nb).encode()),
                         "evaluator_script": ("evaluator.py", eval_code.encode())},
                        [("labels.parquet", ce_labels_buf.getvalue(), "hidden")])

                def ce_run(ce_tid: str, source: str) -> tuple[bool, dict]:
                    return submit_and_poll(pipe, api, pipe_cid, ce_tid, source,
                                           poll_timeout=900.0)

                # Upload-time rejection edge cases (fatal shape errors).
                # The route validates METRIC_NAME / SUBMISSION_COLUMNS /
                # LABELS_COLUMNS and rejects BEFORE a task is created.
                code, data = ce_create("smoke-ce-syntax", ce_meta + "def evaluate(df_sub, df_labels, options):\n    this is !!! not python\n")
                check("15g: syntax-error evaluator rejected at upload",
                      code == 400 and expect_error(data, "ERR_EVALUATOR_SCRIPT_INVALID"), f"got {code}")
                code, data = ce_create("smoke-ce-nometric",
                                       "def evaluate(df_sub, df_labels, options):\n    return {'custom_score': 1.0}\n")
                check("15g: missing METRIC_NAME rejected at upload",
                      code == 400 and expect_error(data, "ERR_EVALUATOR_SCRIPT_INVALID"), f"got {code}")
                code, data = ce_create("smoke-ce-badcols",
                                       'METRIC_NAME = "custom_score"\n'
                                       'SUBMISSION_COLUMNS = "nope"\n'
                                       'LABELS_COLUMNS = [{"name": "label", "type": "int64"}]\n')
                check("15g: bad SUBMISSION_COLUMNS shape rejected at upload",
                      code == 400 and expect_error(data, "ERR_EVALUATOR_SCRIPT_INVALID"), f"got {code}")

                # The upload self-test loads the evaluator in the scoring sandbox, so one that
                # cannot load is refused before a task exists
                code, data = ce_create("smoke-ce-noeval", ce_meta)
                reason = data.get("reason") if isinstance(data, dict) else None
                check("15g: evaluator without evaluate() → 422 ERR_EVALUATOR_SELF_TEST_FAILED "
                      "(evaluator_invalid_script)",
                      code == 422 and expect_error(data, "ERR_EVALUATOR_SELF_TEST_FAILED")
                      and reason == "evaluator_invalid_script", f"got {code} reason={reason}")

                # Runtime fail-closed edge cases: a new task has no sample to self-test, so the
                # upload accepts these, but the evaluator cannot produce a trustworthy score. The
                # task's own baseline run exercises the broken evaluator: it must fail without
                # a fabricated score, and the readiness gate must then block competitors.
                # (Submitting as a competitor would race the baseline.)
                ce_fail_cases = [
                    ("smoke-ce-raise",
                     ce_meta + "def evaluate(df_sub, df_labels, options):\n    raise RuntimeError('boom-eval')\n",
                     "15g: evaluate() raising fails evaluation", "boom-eval"),
                    ("smoke-ce-nondict",
                     ce_meta + "def evaluate(df_sub, df_labels, options):\n    return ['not-a-dict']\n",
                     "15g: non-dict evaluate() return fails evaluation", ""),
                    ("smoke-ce-nonnum",
                     ce_meta + "def evaluate(df_sub, df_labels, options):\n    return {'custom_score': 'abc'}\n",
                     "15g: non-numeric metric value fails evaluation", ""),
                    ("smoke-ce-mismatch",
                     ce_meta + "def evaluate(df_sub, df_labels, options):\n    return {'other_metric': 1.0}\n",
                     "15g: metric-key mismatch fails evaluation", ""),
                ]
                for ce_title, ce_code, ce_label, ce_secret in ce_fail_cases:
                    code, data = ce_create(ce_title, ce_code)
                    ce_tid = data.get("id", "") if code == 201 and isinstance(data, dict) else ""
                    check(f"{ce_label} — task 201", code == 201 and bool(ce_tid), f"got {code}")
                    if ce_tid:
                        reached, sub = poll_baseline(api, ce_tid)
                        score = sub.get("public_score") if isinstance(sub, dict) else None
                        mpub = sub.get("metrics_payload_public") if isinstance(sub, dict) else {}
                        cev = mpub.get("custom_score", None) if isinstance(mpub, dict) else None
                        check(f"{ce_label}: baseline run failed without a score",
                              reached and sub.get("status") == "failed" and score is None,
                              f"status={sub.get('status')} score={score}")
                        check(f"{ce_label}: failed_infra with failure_code evaluator_error",
                              sub.get("detailed_status") == "failed_infra"
                              and sub.get("failure_code") == "evaluator_error",
                              f"detail={sub.get('detailed_status')} "
                              f"failure_code={sub.get('failure_code')}")
                        check(f"{ce_label}: metrics payload has no fabricated score",
                              cev is None,
                              f"custom_score={cev}")
                        if ce_secret:
                            logs = str(sub.get("logs") or "")
                            check(f"{ce_label}: run logs never carry the evaluator's exception text",
                                  reached and ce_secret not in logs, logs[-200:])
                        code, data = submit_cells(
                            pipe, ce_tid,
                            {"selected_cells": [{"id": 0, "type": "code", "source": ce_pred_source}]})
                        problems = [p.get("code") for p in (data.get("problems") or [])] \
                            if isinstance(data, dict) else []
                        check(f"{ce_label}: readiness gate blocks competitors (ERR_BASELINE_FAILED)",
                              code == 403 and expect_error(data, "ERR_TASK_NOT_READY")
                              and "ERR_BASELINE_FAILED" in problems,
                              f"got {code} problems={problems}")
                        api.send("DELETE", f"/api/tasks/{ce_tid}")

                # Success path: the evaluator merges predictions vs labels.
                code, data = ce_create("smoke-ce-ok", CE_OK_EVALUATOR)
                ce_ok_tid = data.get("id", "") if code == 201 and isinstance(data, dict) else ""
                check("15g: success evaluator task 201", code == 201 and bool(ce_ok_tid), f"got {code}")
                if ce_ok_tid:
                    reached, sub = ce_run(ce_ok_tid, ce_pred_source)
                    score = sub.get("public_score") if isinstance(sub, dict) else None
                    mpub = sub.get("metrics_payload_public") if isinstance(sub, dict) else {}
                    cev = mpub.get("custom_score", None) if isinstance(mpub, dict) else None
                    check("15g: exact prediction scores 1.0 via custom evaluator",
                          reached and sub.get("status") == "completed"
                          and isinstance(score, (int, float)) and abs(float(score) - 1.0) < 1e-6,
                          f"status={sub.get('status')} score={score}")
                    check("15g: metrics payload custom_score 1.0",
                          isinstance(cev, (int, float)) and abs(float(cev) - 1.0) < 1e-6,
                          f"custom_score={cev}")
                    # Use the opposite label for every identifier so the
                    # assertion is independent of the keyed public split.
                    reached, sub = ce_run(ce_ok_tid,
                                          "import pandas as pd\n"
                                          "pd.DataFrame({'id': [1, 2, 3, 4, 5], "
                                          "'prediction': [1, 0, 1, 0, 1]})"
                                          ".to_parquet('submission.parquet')\n")
                    score = sub.get("public_score") if isinstance(sub, dict) else None
                    check("15g: incorrect prediction penalized (0.0)",
                          reached and sub.get("status") == "completed"
                          and isinstance(score, (int, float)) and abs(float(score) - 0.0) < 1e-6,
                          f"status={sub.get('status')} score={score}")
                    api.send("DELETE", f"/api/tasks/{ce_ok_tid}")

    # ── 15e. Worker API contract (opt-in SMOKE_WORKER_KEY) ─────────────
    section("15e. Worker API contract")
    wpriv = _load_worker_private_key()
    worker_id = _load_worker_id()
    wc_cid = ""
    if NO_WORKERS:
        print("  (skipped: SMOKE_NO_WORKERS=1, this platform has no evaluation workers)")
    elif not wpriv or not worker_id:
        warn(
            "worker-contract",
            "no worker ID/private key in worker.env — skipped",
        )
    elif not notebook_mode:
        warn("worker-contract: submission, capabilities, report and kill", NOTEBOOK_SKIP)
    else:
        wc_cid, wc_user, wc_pass = create_challenge_and_competitor(
            api, args.base, "smoke-worker-contract", later, future)
        check("worker-contract: create challenge + competitor 201", bool(wc_cid) and bool(wc_user))
        wcomp = Api(args.base)
        code, data = wcomp.send("POST", "/api/auth/login",
                                {"username": wc_user, "password": wc_pass})
        check("worker-contract: competitor login 200", code == 200 and isinstance(data, dict))
        code, data = wcomp.send("GET", "/api/auth/csrf-token")
        wcomp.csrf = data.get("csrf_token", "") if isinstance(data, dict) else ""
        wc_sid = ""
        if wc_cid:
            code, data = api.send("POST", f"/api/challenges/{wc_cid}/stages",
                                  {"title": "Contract stage", "start_time": later, "end_time": future})
            wc_sid = data.get("id", "") if code == 201 and isinstance(data, dict) else ""
            check("worker-contract: create stage 201", code == 201 and bool(wc_sid))
        if wc_cid and wcomp.csrf and wc_sid:
            ensure_environment(api, wc_cid, "worker-contract: ")
            check("worker-contract: competition and stage open now",
                  open_first_stage(api, wc_cid, wc_sid, {"start_time": now}, {"start_time": now}))
            code, data = api.create_task(
                wc_cid,
                {"title": "smoke-contract-task", "stage_id": wc_sid, "time_limit_sec": "600",
                 "metrics_config": ACCURACY_METRICS},
                {"baseline_notebook": ("baseline.ipynb",
                                       json.dumps(SCORED_BASELINE_IPYNB).encode())},
                [("labels.parquet", TINY_LABELS, "hidden")])
            wc_tid = data.get("id", "") if code == 201 and isinstance(data, dict) else ""
            check("worker-contract: create task 201", code == 201 and bool(wc_tid))
            code, data = submit_cells(wcomp, wc_tid,
                                    {"selected_cells": [{"id": 0, "type": "code",
                                                         "source": "import time\ntime.sleep(300)\n"}]})
            ksid = data.get("submission_id", "") if code == 202 and isinstance(data, dict) else ""
            check("worker-contract: contract submission 202", code == 202 and bool(ksid))
            attempt_id = ""
            if ksid:
                code, submission_data = api.send("GET", f"/api/submissions/{ksid}")
                attempt_id = (
                    submission_data.get("celery_task_id", "")
                    if code == 200 and isinstance(submission_data, dict)
                    else ""
                )
            auth_token = _sign_worker_token(worker_id, wpriv) if ksid else ""
            check(
                "worker-contract: can sign ed25519 token",
                bool(auth_token) and bool(attempt_id),
            )
            capabilities: dict[str, str] = {}
            if auth_token and attempt_id:
                code, capability_data = api.send(
                    "POST",
                    f"/api/worker/capabilities/{ksid}",
                    {"attempt_id": attempt_id},
                    headers={"X-Worker-Token": auth_token},
                )
                capabilities = (
                    capability_data.get("capabilities", {})
                    if code == 200 and isinstance(capability_data, dict)
                    else {}
                )
                check(
                    "worker-contract: claim scoped capabilities",
                    code == 200 and bool(capabilities),
                    f"got {code}",
                )

            def worker_headers(operation: str) -> dict[str, str]:
                return {
                    "X-Worker-Token": _sign_worker_token(worker_id, wpriv),
                    "X-Worker-Capability": capabilities.get(operation, ""),
                }

            if capabilities:
                code, data = api.send("GET", f"/api/worker/submission-run-content/{ksid}",
                                      headers=worker_headers("submission_run_content"))
                run_cells = data.get("cells") if code == 200 and isinstance(data, dict) else None
                run_folder = data.get("folder") if code == 200 and isinstance(data, dict) else None
                check("run-content fetch returns the cells to run and the task folder",
                      code == 200 and isinstance(run_cells, list)
                      and any("time.sleep" in str(c) for c in run_cells)
                      and isinstance(run_folder, str) and bool(run_folder),
                      f"cells={str(run_cells)[:120]} folder={run_folder}")
                code, data = api.send("GET", f"/api/worker/submission-run-content/{ksid}",
                                      headers=worker_headers("report_submission"))
                check("run-content rejects wrong-scope capability",
                      code == 401 and expect_error(data, "ERR_UNAUTHORIZED"), f"got {code}")
                code, data = api.send("GET", f"/api/worker/submission-run-content/{ksid}")
                check("run-content rejects missing token",
                      code == 401 and expect_error(data, "ERR_UNAUTHORIZED"), f"got {code}")
                code, data = api.send("POST", f"/api/worker/report/{ksid}",
                                      {"status": "running", "execution_time_ms": -5},
                                      headers=worker_headers("report_submission"))
                check("negative execution_time_ms rejected",
                      code == 400 and expect_error(data, "ERR_INVALID_EXECUTION_TIME"), f"got {code}")
                code, data = api.send("POST", f"/api/worker/report/{ksid}",
                                      {"status": "running", "public_score": 0.5},
                                      headers=worker_headers("report_submission"))
                check("report carrying a score → 400 ERR_INVALID_REQUEST_BODY (only the server scores)",
                      code == 400 and expect_error(data, "ERR_INVALID_REQUEST_BODY"), f"got {code}")
                code, data = api.send("POST", f"/api/worker/report/{ksid}",
                                      {"status": "not-a-status"},
                                      headers=worker_headers("report_submission"))
                check("unknown status rejected",
                      code == 400 and expect_error(data, "ERR_INVALID_STATUS"), f"got {code}")
                code, data = api.send("POST", f"/api/worker/report/{ksid}",
                                      {"status": "completed"},
                                      headers=worker_headers("report_submission"))
                check("report status completed → 400 ERR_INVALID_STATUS (only the server completes)",
                      code == 400 and expect_error(data, "ERR_INVALID_STATUS"), f"got {code}")
                code, data = api.send("POST", f"/api/worker/report/{ksid}",
                                      {"status": "running"},
                                      headers=worker_headers("submission_run_content"))
                check("wrong-scope report rejected",
                      code == 409 and expect_error(data, "ERR_STALE_WORKER_ATTEMPT"), f"got {code}")
                code, data = api.send("GET", f"/api/worker/tasks/{wc_tid}/files/labels.parquet",
                                      headers=worker_headers("task_file"))
                check("worker file route keeps labels.parquet on the server → 404 ERR_FILE_NOT_FOUND",
                      code == 404 and expect_error(data, "ERR_FILE_NOT_FOUND"), f"got {code}")
                # Output hand-over probes that leave the run untouched
                output_path = f"/api/worker/submission-output/{ksid}"
                probe = b"not a parquet"
                code, data = api.send("POST", output_path, probe, "application/octet-stream")
                check("submission-output without a worker token → 401 ERR_UNAUTHORIZED",
                      code == 401 and expect_error(data, "ERR_UNAUTHORIZED"), f"got {code}")
                code, data = api.send("POST", output_path, probe, "application/octet-stream",
                                      headers={"X-Worker-Token": _sign_worker_token(worker_id, wpriv)})
                check("submission-output without a capability → 409 ERR_STALE_WORKER_ATTEMPT",
                      code == 409 and expect_error(data, "ERR_STALE_WORKER_ATTEMPT"), f"got {code}")
                code, data = api.send("POST", output_path, probe, "application/octet-stream",
                                      headers={**worker_headers("submission_output"),
                                               "X-Content-SHA256": hashlib.sha256(b"other").hexdigest()})
                check("submission-output body not matching its hash → 400 ERR_UPLOAD_INTERRUPTED",
                      code == 400 and expect_error(data, "ERR_UPLOAD_INTERRUPTED"), f"got {code}")
                notebook_path = f"/api/worker/executed-notebook/{ksid}"
                code, data = api.send("POST", notebook_path, b"{}", "application/octet-stream",
                                      headers={"X-Worker-Token": _sign_worker_token(worker_id, wpriv)})
                check("executed-notebook without a capability → 409 ERR_STALE_WORKER_ATTEMPT",
                      code == 409 and expect_error(data, "ERR_STALE_WORKER_ATTEMPT"), f"got {code}")
                code, data = api.send("POST", notebook_path, b"not a notebook",
                                      "application/octet-stream",
                                      headers={**worker_headers("executed_notebook"),
                                               "X-Content-SHA256":
                                                   hashlib.sha256(b"not a notebook").hexdigest()})
                check("executed-notebook that is not a notebook → 400 ERR_INVALID_REQUEST_BODY",
                      code == 400 and expect_error(data, "ERR_INVALID_REQUEST_BODY"), f"got {code}")
                code, data = api.send("POST", f"/api/worker/report/{ksid}",
                                      {"status": "running", "execution_time_ms": 123},
                                      headers=worker_headers("report_submission"))
                check("worker-contract: valid running report accepted",
                      code == 200, f"got {code}")
                code, data = api.send("POST", f"/api/submissions/{ksid}/kill")
                check("worker-contract: admin kill 200", code == 200 and isinstance(data, dict), f"got {code}")
                code, data = api.send("POST", f"/api/worker/report/{ksid}",
                                      {"status": "running"},
                                      headers=worker_headers("report_submission"))
                check("stale report on killed submission → 409 ERR_SUBMISSION_KILLED",
                      code == 409 and expect_error(data, "ERR_SUBMISSION_KILLED"), f"got {code}")
                code, data = api.send("POST", output_path, probe, "application/octet-stream",
                                      headers={**worker_headers("submission_output"),
                                               "X-Content-SHA256": hashlib.sha256(probe).hexdigest()})
                check("submission-output after the kill → 409 ERR_STALE_WORKER_ATTEMPT",
                      code == 409 and expect_error(data, "ERR_STALE_WORKER_ATTEMPT"), f"got {code}")
                code, data = api.send("POST", f"/api/submissions/{ksid}/kill")
                check("re-kill → 400 ERR_SUBMISSION_NOT_KILLABLE",
                      code == 400 and expect_error(data, "ERR_SUBMISSION_NOT_KILLABLE"), f"got {code}")
    if not NO_WORKERS and wpriv and worker_id:
        # The log endpoint needs only the worker token, so it runs without notebook runs too
        code, data = api.send("POST", "/api/workers/logs",
                              gzip.compress(json.dumps(["line1", "line2"]).encode()),
                              headers={"X-Worker-Token": _sign_worker_token(worker_id, wpriv)})
        check("worker logs gzip payload accepted",
              code == 200, f"got {code}")
        code, data = api.send("POST", "/api/workers/logs",
                              gzip.compress(b"junk lines"),
                              headers={"X-Worker-Token": "not.a.valid.signature"})
        check("worker logs bad signature rejected 401",
              code == 401, f"got {code}")
        code, data = api.send("POST", "/api/workers/logs",
                              gzip.compress(os.urandom(1_100_000)),
                              headers={"X-Worker-Token": _sign_worker_token(worker_id, wpriv)})
        check("oversized log payload rejected (ERR_PAYLOAD_TOO_LARGE)",
              code == 413 and expect_error(data, "ERR_PAYLOAD_TOO_LARGE"), f"got {code}")

    # ── 15f. Oversized-archive resilience (opt-in SMOKE_GUARD_CAPS=1) ──
    if os.environ.get("SMOKE_GUARD_CAPS") == "1":
        section("15f. Oversized-archive resilience")
        try:
            import pandas as pd  # noqa: F401
            import pyarrow  # noqa: F401

            have_pq = True
        except ImportError as e:
            have_pq = False
            warn("15f oversized-archive", f"pandas/pyarrow not importable ({e}) — skipped")
        caps_env = _read_env_file_value(os.environ.get("SMOKE_WORKER_ENV", "worker.env"),
                                        "MAX_EXTRACT_MEMBER_BYTES")
        caps_buf = _read_env_file_value(os.environ.get("SMOKE_WORKER_ENV", "worker.env"),
                                        "MAX_COLLECT_BUFFER_BYTES")
        small_cap = 0
        for raw in (caps_env, caps_buf):
            if raw.isdigit():
                small_cap = min(small_cap, int(raw)) if small_cap else int(raw)
        if not have_pq:
            pass
        elif not small_cap or small_cap > 64 * 1024:
            warn("15f oversized-archive",
                 f"caps not tuned small (extract={caps_env or 'unset'} buffer={caps_buf or 'unset'}) — set "
                 "MAX_EXTRACT_MEMBER_BYTES/MAX_COLLECT_BUFFER_BYTES <= 64KB on the worker to exercise")
        elif not notebook_mode:
            warn("15f oversized-archive", NOTEBOOK_SKIP)
        else:
            oc_cid, oc_user, oc_pass = create_challenge_and_competitor(
                api, args.base, "smoke-oversize-guard", later, future)
            check("15f: create challenge + competitor 201", bool(oc_cid) and bool(oc_user))
            ocomp = Api(args.base)
            code, data = ocomp.send("POST", "/api/auth/login",
                                    {"username": oc_user, "password": oc_pass})
            check("15f: competitor login 200", code == 200 and isinstance(data, dict))
            code, data = ocomp.send("GET", "/api/auth/csrf-token")
            ocomp.csrf = data.get("csrf_token", "") if isinstance(data, dict) else ""
            _code, live = live_cpu_workers(api)
            worker_ok = bool(live)
            if not worker_ok:
                warn("15f oversized-archive",
                     "no CPU worker registered — oversized-collect E2E skipped (needs SMOKE_EVALUATE=1 topology)")
            else:
                ensure_environment(api, oc_cid, "15f: ")
                code, _ = api.send("PUT", f"/api/challenges/{oc_cid}", {"start_time": now})
                check("15f: challenge opens now", code == 200, f"got {code}")
                osv_labels = pd.DataFrame({"id": [1], "label": [0]})
                osv_nb = {
                    "cells": [{"cell_type": "code", "execution_count": None, "metadata": {},
                               "outputs": [],
                               "source": ["import pandas as pd\n",
                                          "pd.DataFrame({'id': [1], 'prediction': [0]})"
                                          ".to_parquet('submission.parquet')\n"]}],
                    "metadata": {"kernelspec": {"display_name": "Python 3", "language": "python",
                                                "name": "python3"}},
                    "nbformat": 4, "nbformat_minor": 5,
                }
                code, data = api.create_task(
                    oc_cid,
                    {"title": "smoke-oversize-task", "time_limit_sec": "60",
                     "metrics_config": json.dumps({"accuracy": {"weight": 1.0, "higher_is_better": True}}),
                     "public_eval_percentage": "50"},
                    {"baseline_notebook": ("baseline.ipynb", json.dumps(osv_nb).encode())},
                    [("labels.parquet", io.BytesIO(
                         osv_labels.to_parquet(index=False)).getvalue(), "hidden")])
                os_tid = data.get("id", "") if code == 201 and isinstance(data, dict) else ""
                check("15f: create oversized task 201", code == 201 and bool(os_tid))
                if os_tid:
                    code, data = submit_cells(ocomp, os_tid,
                                            {"selected_cells": [{"id": 0, "type": "code",
                                                                 "source": "open('submission.parquet','wb').write(b'A' * (2 * 1024 * 1024))\n"}]})
                    os_sid = data.get("submission_id", "") if code == 202 and isinstance(data, dict) else ""
                    check("15f: oversized submission 202", code == 202 and bool(os_sid))
                    if os_sid:
                        reached, sub = poll_submission(api, os_sid, poll_timeout=600.0)
                        logs_l = str(sub.get("logs", "")).lower() if isinstance(sub, dict) else ""
                        check("15f: oversized collect fails gracefully (no hang, run failed)",
                              reached and sub.get("status") == "failed",
                              f"status={sub.get('status')}")
                        check("15f: parquet-missing error surfaced in logs",
                              reached and "submission.parquet" in logs_l, logs_l[:160])
                        code, data = api.send("GET", "/api/health")
                        check("15f: server stays healthy after oversized collect",
                              code == 200 and isinstance(data, dict) and data.get("status") == "ok")
                    api.send("DELETE", f"/api/tasks/{os_tid}")
                api.send("DELETE", f"/api/challenges/{oc_cid}")

    # ── 16. Cleanup ────────────────────────────────────────────────────
    section("16. Cleanup")
    # Bulk reset returns the new passwords once, in the response (nothing stored on disk)
    if cid and comp_user:
        code, data = api.send("POST", f"/api/admin/challenges/{cid}/reset-all-passwords")
        accounts = data.get("reset_accounts", []) if code == 200 and isinstance(data, dict) else []
        mine = next((a for a in accounts if isinstance(a, dict) and a.get("username") == comp_user), {})
        check("bulk reset returns each competitor's new password once",
              code == 200 and bool(mine.get("password")), f"got {code}, {len(accounts)} accounts")
        if mine.get("password"):
            fresh = Api(args.base)
            code, data = fresh.send("GET", "/api/auth/csrf-token")
            fresh.csrf = data.get("csrf_token", "") if isinstance(data, dict) else ""
            code, _ = fresh.send("POST", "/api/auth/login",
                                 {"username": comp_user, "password": mine["password"]})
            check("competitor logs in with the bulk-reset password", code == 200, f"got {code}")
            code, _ = fresh.send("POST", "/api/auth/login",
                                 {"username": comp_user, "password": comp_pass})
            check("the old password no longer works after bulk reset", code == 401, f"got {code}")
    if wc_cid:
        code, data = api.send("DELETE", f"/api/challenges/{wc_cid}")
        check("worker-contract: DELETE contract challenge 200", code == 200)
    if cid:
        code, data = api.send("DELETE", f"/api/challenges/{cid}")
        check("DELETE challenge 200", code == 200)
    if pipe_cid:
        code, data = api.send("DELETE", f"/api/challenges/{pipe_cid}")
        check("15b: DELETE pipeline challenge 200", code == 200)
    if pipe_uid:
        code, data = api.send("DELETE", f"/api/admin/users/{pipe_uid}")
        check("15b: DELETE pipeline competitor → 404 ERR_USER_NOT_FOUND (challenge cascade)",
              code == 404 and expect_error(data, "ERR_USER_NOT_FOUND"))
    code, data = api.send("DELETE", f"/api/admin/users/{jury_id}")
    check("DELETE jury user → 404 ERR_USER_NOT_FOUND (challenge cascade)",
          code == 404 and expect_error(data, "ERR_USER_NOT_FOUND"))
    code, data = api.send("DELETE", f"/api/admin/users/{comp_id}")
    check("DELETE competitor user → 404 ERR_USER_NOT_FOUND (challenge cascade)",
          code == 404 and expect_error(data, "ERR_USER_NOT_FOUND"))
    code, data = api.send("POST", "/api/auth/logout")
    check("logout 200", code == 200)

    # ── Summary ────────────────────────────────────────────────────────
    _close_section()
    print(f"\n{'=' * 60}\nSection times (slowest first), total {time.monotonic() - _RUN_START:.0f}s:")
    for title, seconds in sorted(SECTION_TIMES, key=lambda item: -item[1])[:8]:
        print(f"  {seconds:6.1f}s  {title}")
    print(f"\n{'=' * 60}\nPASS {len(PASS)}  FAIL {len(FAIL)}  WARN {len(WARN)}")
    for f in FAIL:
        print(f"  FAILED: {f}")
    for w in WARN:
        print(f"  WARN: {w}")
    return 1 if FAIL else 0


def _post_register(api: Api, payload: dict) -> tuple[int, object]:
    """POST register-user with a 65s cooldown retry (rate limiter windows leak across runs)."""
    for attempt in range(2):
        code, data = api.send("POST", "/api/admin/register-user", payload)
        if code != 429 or attempt == 1:
            return code, data
        print("  (admin register budget still cooling down — waiting 65s, retrying)")
        time.sleep(65)
    return code, data


if __name__ == "__main__":
    sys.exit(main())
