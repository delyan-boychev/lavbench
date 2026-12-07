#!/usr/bin/env python3
"""Sample a load-test run's stack and check its pass criteria afterwards.

  collect.py sample [--interval 5] [--max-minutes 120]   until Ctrl-C or the limit
  collect.py report [--drain-minutes 20]                 writes report.md in the run folder

``sample`` records every few seconds: Postgres connections, lock waits, idle transactions and
dead tuples (pg_stat_activity), the task's submissions by status, broker Redis memory and both
nanoColab breakers, container memory, and the admin system status (queue depths, the oldest
received row, alerts). Each source is read on its own: one that fails is left out of that sample,
with its error in the sample and on stderr. Postgres and the broker are reached by URL, from
LOADTEST_DATABASE_URL and LOADTEST_BROKER_URL only (the load generator never gets them), so the
same code reads local containers and Cloud SQL or Memorystore. Container memory, restarts and OOM
kills need Docker on the machine; restarts are counted from the sampler's start.

``report`` adds the load generator's plan and log (plan-*.json, requests-*.jsonl), the final
database state, a timeline in 10 s buckets around the deadline (or the start) and the log lines
that break a criterion. Logs are read from ``<container>.log`` in the run folder; a missing one is
written from ``docker logs`` when the container is reachable, else that count is not read. A
deadline run is judged by P1-P9, a start run (seed phase ``start``) by S1-S5; a pass needs the
whole planned load, and what was not measured says so.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Iterable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import psycopg2
import redis
import shared

sys.path.insert(0, str(shared.ROOT / "scripts"))
import api_smoke_test as smoke
from ui_check import seed as ui_seed

CONTAINERS = (
    "lavbench_backend",
    "lavbench_fetch",
    "lavbench_score",
    "lavbench_worker",
    "lavbench_worker_long",
    "lavbench_beat",
    "lavbench_db",
    "lavbench_redis",
    "lavbench_redis_cache",
    "lavbench_frontend",
    "lavbench_fake_nanocolab",
)
BREAKERS = ("nanocolab:circuit", "nanocolab:circuit:export")
# Answers that only load causes; none may reach a student (P1)
LOAD_CODES = {"ERR_SERVICE_BUSY", "ERR_QUEUE_FULL", "ERR_SUBMIT_LOCKED", "EXPORTS_BUSY"}
# Refusals a student causes: window, quota, duplicate, size
STUDENT_CODES = {
    "ERR_SUBMISSION_DUPLICATE",
    "ERR_COMPETITION_ENDED",
    "ERR_SUBMISSION_LATE",
    "ERR_STAGE_DEADLINE_PASSED",
    "ERR_DAILY_LIMIT_REACHED",
    "ERR_TASK_LIMIT_REACHED",
    "ERR_FILE_TOO_LARGE",
    "ERR_WORKSPACE_FILE_TOO_LARGE",
    "ERR_PAYLOAD_TOO_LARGE",
}
# Log lines for P5-P7, by the containers that write them; on GCP the Postgres ones come from
# Cloud Logging (README)
LOG_PATTERNS: dict[str, tuple[tuple[str, ...], re.Pattern[str]]] = {
    name: (containers, re.compile(pattern))
    for name, containers, pattern in (
        ("lock_timeout", ("lavbench_db",), "canceling statement due to lock timeout"),
        ("statement_timeout", ("lavbench_db",), "canceling statement due to statement timeout"),
        ("idle_in_transaction_terminated", ("lavbench_db",), "idle-in-transaction timeout"),
        ("too_many_connections", ("lavbench_db",), "too many clients already"),
        # app.py answers each with 503: "Database busy on <method> <path>: <reason>"
        ("busy_pool", ("lavbench_backend",), r"Database busy on \S+ \S+: pool_timeout"),
        ("busy_lock", ("lavbench_backend",), r"Database busy on \S+ \S+: lock_timeout"),
        ("busy_statement", ("lavbench_backend",), r"Database busy on \S+ \S+: statement_timeout"),
        # The workers have no such handler: SQLAlchemy's own pool timeout fails the task
        ("worker_pool_timeout", ("lavbench_fetch", "lavbench_score"), "QueuePool limit"),
        ("breaker_open", ("lavbench_fetch",), "keeps failing; calls are paused"),
        ("fetch_retries", ("lavbench_fetch",), "Retry in"),
    )
}
# A container over this share of its memory limit fails P7 and S5
MEMORY_LIMIT_PERCENT = 90
# Idle-in-transaction sessions above this share of the connections are flagged in P6
IDLE_IN_TX_FLAG = 0.2
# A user who started this late breaks the planned shape
LATE_LIMIT_SECONDS = 5
# P9 is judged only after an induced export outage at least as long as the alert's 15 min
ALERT_OUTAGE_SECONDS = 900
COMMAND_TIMEOUT = 15
CONNECT_TIMEOUT = 5
# Every sampler and report query is read-only and bounded
DB_OPTIONS = "-c statement_timeout=10000 -c default_transaction_read_only=on"
BUCKET_SECONDS = 10
# A quiet stretch of the timeline shows as one row per minute
QUIET_ROW_BUCKETS = 6


def run(command: list[str]) -> str:
    """A bounded docker call; no Docker or an unreachable container gives an empty answer."""
    try:
        done = subprocess.run(  # noqa: S603
            command,
            capture_output=True,
            text=True,
            timeout=COMMAND_TIMEOUT,
            check=False,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return ""
    return done.stdout


def urls() -> tuple[str | None, str | None]:
    """Postgres and broker URLs, from this shell's environment only."""
    return os.environ.get("LOADTEST_DATABASE_URL"), os.environ.get("LOADTEST_BROKER_URL")


def redacted(exc: BaseException) -> str:
    """An error's type and first line, with the URLs' passwords taken out."""
    text = f"{type(exc).__name__}: {(str(exc).splitlines() or [''])[0]}"
    for url in urls():
        secret = urlsplit(url).password if url else None
        if secret:
            text = text.replace(secret, "***")
    return text[:200]


def database(url: str) -> psycopg2.extensions.connection:
    """A read-only connection to the stack's Postgres, a container or Cloud SQL."""
    connection = psycopg2.connect(
        url,
        connect_timeout=CONNECT_TIMEOUT,
        application_name="lavbench-loadtest",
        options=DB_OPTIONS,
    )
    connection.autocommit = True
    return connection


def query(
    connection: psycopg2.extensions.connection, sql: str, **params: str | int
) -> list[tuple[Any, ...]]:
    with connection.cursor() as cursor:
        # Without parameters a % in the SQL stays literal
        cursor.execute(sql, params or None)
        return list(cursor.fetchall())


def broker(url: str) -> redis.Redis:
    """The broker Redis, a container or Memorystore; the client reconnects by itself."""
    return redis.Redis.from_url(
        url,
        socket_timeout=CONNECT_TIMEOUT,
        socket_connect_timeout=CONNECT_TIMEOUT,
        decode_responses=True,
    )


def _seed() -> dict[str, Any]:
    return json.loads(shared.SEED_FILE.read_text(encoding="utf-8"))


def admin_api(seed: dict[str, Any]) -> smoke.Api:
    user, key = smoke.read_admin_credentials(seed["admin_credentials"])
    return ui_seed.login(seed["base"], user, key)


class Postgres:
    """The sampler's one connection, opened again after an error (a restart, a full server)."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.connection: psycopg2.extensions.connection | None = None

    def read(self, task_id: str) -> dict[str, Any]:
        try:
            if self.connection is None:
                self.connection = database(self.url)
            return postgres_sample(self.connection, task_id)
        except psycopg2.Error:
            if self.connection is not None:
                self.connection.close()
            self.connection = None
            raise


def postgres_sample(db: psycopg2.extensions.connection, task_id: str) -> dict[str, Any]:
    # The sampler's own connection is left out
    row = query(
        db,
        "SELECT"
        " (SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend'"
        "  AND pid <> pg_backend_pid()),"
        " (SELECT count(*) FROM pg_stat_activity WHERE state = 'active'"
        "  AND backend_type = 'client backend' AND pid <> pg_backend_pid()),"
        " (SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'),"
        " (SELECT count(*) FROM pg_stat_activity WHERE state LIKE 'idle in transaction%'),"
        " current_setting('max_connections')::int,"
        " (SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'autovacuum worker'),"
        " (SELECT coalesce(max(n_dead_tup), 0) FROM pg_stat_user_tables"
        "  WHERE relname = 'submissions')",
    )[0]
    keys = (
        "connections",
        "active",
        "lock_waits",
        "idle_in_tx",
        "max_connections",
        "autovacuum",
        "dead_tuples",
    )
    statuses = query(
        db,
        "SELECT status, count(*) FROM submissions WHERE NOT is_baseline"
        " AND task_id = %(task)s GROUP BY status",
        task=task_id,
    )
    return {
        "pg": dict(zip(keys, (int(v) for v in row), strict=True)),
        "submissions": dict(statuses),
    }


def broker_sample(queue: redis.Redis) -> dict[str, Any]:
    memory = queue.info("memory")
    return {
        "broker_used": int(memory.get("used_memory", 0)),
        "broker_max": int(memory.get("maxmemory", 0)),
        "breakers_open": {key: bool(queue.hexists(key, "opened")) for key in BREAKERS},
    }


def docker_sample() -> dict[str, Any]:
    """Container memory in percent of its limit; empty without Docker on this machine."""
    stats = {}
    for line in run(
        ["docker", "stats", "--no-stream", "--format", "{{json .}}", *CONTAINERS]
    ).splitlines():
        with contextlib.suppress(ValueError, KeyError):
            item = json.loads(line)
            stats[item["Name"]] = float(item["MemPerc"].rstrip("%"))
    return {"mem_percent": stats}


def api_sample(api: smoke.Api) -> dict[str, Any]:
    code, status = api.send("GET", "/api/admin/system-status", timeout=10)
    if code != 200 or not isinstance(status, dict):
        raise ValueError(
            f"system status answered {code} {status if isinstance(status, str) else ''}"
        )
    return {
        "queues": {q["name"]: q["queued"] for q in status.get("queues", [])},
        "received": status.get("submissions", {}).get("received"),
        "oldest_received_seconds": status.get("submissions", {}).get("oldest_received_seconds"),
        "alerts": sorted({a["code"] for a in status.get("alerts", [])}),
    }


def sample(args: argparse.Namespace) -> None:
    seed = _seed()
    db_url, broker_url = urls()
    if not db_url or not broker_url:
        raise SystemExit("set LOADTEST_DATABASE_URL and LOADTEST_BROKER_URL (README.md)")
    api, queue, db = admin_api(seed), broker(broker_url), Postgres(db_url)
    folder = shared.run_dir()
    out = folder / "samples.jsonl"
    started = time.time()
    if not (folder / "started_at").exists():
        # A sampler started again keeps the run's first start and restart counts
        shared.write_private(folder / "started_at", str(started))
        shared.write_private(folder / "restarts_before.json", json.dumps(restarts()))
    readers = {
        "pg": lambda: db.read(seed["task_id"]),
        "broker": lambda: broker_sample(queue),
        "docker": docker_sample,
        "api": lambda: api_sample(api),
    }
    print(f"sampling into {out}; Ctrl-C stops", flush=True)  # noqa: T201
    with out.open("a", encoding="utf-8") as handle:
        while time.time() - started < args.max_minutes * 60:
            took = time.time()
            row: dict[str, Any] = {"t": took, "errors": {}}
            for source, read in readers.items():
                try:
                    row.update(read())
                except (psycopg2.Error, redis.RedisError, OSError, ValueError) as exc:
                    row["errors"][source] = redacted(exc)
                    print(f"sample {source}: {row['errors'][source]}", file=sys.stderr, flush=True)  # noqa: T201
            handle.write(json.dumps(row) + "\n")
            handle.flush()
            time.sleep(max(0.0, args.interval - (time.time() - took)))


# ── Report ──


def _read_jsonl(paths: list[Path]) -> tuple[list[dict[str, Any]], int]:
    """The rows of JSON-lines files, and how many lines were not JSON (a cut-off write)."""
    rows, malformed = [], 0
    for path in paths:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                malformed += 1
    return rows, malformed


def pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]


def fmt(value: float | None, unit: str = " ms") -> str:
    return "n/a" if value is None else f"{value:.0f}{unit}"


def verdict(ok: bool | None) -> str:
    return {True: "PASS", False: "FAIL", None: "not measured"}[ok]


def log_text(folder: Path, container: str, since: float) -> str | None:
    """A container's log for the run: the saved file, else docker logs saved there, else None."""
    path = folder / f"{container}.log"
    if not path.exists():
        stamp = datetime.fromtimestamp(since, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            done = subprocess.run(  # noqa: S603
                ["docker", "logs", "--since", stamp, container],  # noqa: S607
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError):
            return None
        if done.returncode != 0:
            return None
        path.write_text(done.stdout + done.stderr, encoding="utf-8")
    return path.read_text(encoding="utf-8", errors="replace")


def log_counts(folder: Path, since: float) -> dict[str, int | None]:
    """Each pattern's count of lines, or None when one of its containers' logs is not read."""
    names = {container for containers, _ in LOG_PATTERNS.values() for container in containers}
    lines = {}
    for name in names:
        text = log_text(folder, name, since)
        lines[name] = None if text is None else text.splitlines()
    counts: dict[str, int | None] = {}
    for pattern, (containers, regex) in LOG_PATTERNS.items():
        texts = [lines[container] for container in containers]
        counts[pattern] = (
            None
            if any(text is None for text in texts)
            else sum(bool(regex.search(line)) for text in texts for line in text or [])
        )
    return counts


def restarts() -> dict[str, tuple[int, bool]]:
    """Restart counts and OOM kills of the containers Docker here knows; empty without Docker."""
    out = {}
    for name in CONTAINERS:
        line = run(
            ["docker", "inspect", "-f", "{{.RestartCount}} {{.State.OOMKilled}}", name]
        ).split()
        if len(line) == 2:
            out[name] = (int(line[0]), line[1] == "true")
    return out


def database_state(seed: dict[str, Any]) -> dict[str, Any] | None:
    """The task's rows and the duplicate checks; None when the database is not reachable."""
    task, url = seed["task_id"], urls()[0]
    if not url:
        return None
    try:
        db = database(url)
    except psycopg2.OperationalError:
        return None
    with closing(db):
        rows = query(
            db,
            "SELECT id::text, user_id::text, origin, coalesce(workspace_run_id, ''), status,"
            " coalesce(detailed_status, ''), coalesce(failure_code, ''),"
            " extract(epoch FROM created_at)::float8,"
            " coalesce(extract(epoch FROM queued_at)::float8, 0),"
            " coalesce(extract(epoch FROM finished_at)::float8, 0)"
            " FROM submissions WHERE NOT is_baseline AND task_id = %(task)s",
            task=task,
        )
        duplicates = query(
            db,
            "SELECT count(*) FROM (SELECT 1 FROM submissions"
            " WHERE NOT is_baseline AND task_id = %(task)s AND workspace_run_id IS NOT NULL"
            " GROUP BY user_id, workspace_run_id HAVING count(*) > 1) d",
            task=task,
        )
        # Counted as quota_counted counts: neither a platform failure nor a refused file
        counted_twice = query(
            db,
            "SELECT count(*) FROM (SELECT 1 FROM submissions"
            " WHERE NOT is_baseline AND task_id = %(task)s AND artifact_sha256 IS NOT NULL"
            " AND coalesce(detailed_status, '') NOT IN ('failed_infra', 'refused')"
            " GROUP BY user_id, artifact_sha256 HAVING count(*) > 1) d",
            task=task,
        )
        over_limit = query(
            db,
            "SELECT count(*) FROM (SELECT 1 FROM submissions"
            " WHERE NOT is_baseline AND task_id = %(task)s"
            " AND coalesce(detailed_status, '') NOT IN ('failed_infra', 'refused')"
            " GROUP BY user_id HAVING count(*) > %(limit)s) d",
            task=task,
            limit=seed["daily_limit"],
        )
    keys = (
        "id",
        "user",
        "origin",
        "run_id",
        "status",
        "detail",
        "code",
        "created",
        "queued",
        "finished",
    )
    return {
        "rows": [dict(zip(keys, row, strict=True)) for row in rows],
        "duplicate_runs": duplicates[0][0],
        "counted_twice": counted_twice[0][0],
        "over_limit": over_limit[0][0],
    }


def runs_left_check(seed: dict[str, Any], db: dict[str, Any], sample_size: int) -> tuple[int, int]:
    """Students whose my-status disagrees with their counted rows, out of those checked."""
    counted: Counter[str] = Counter(
        r["user"] for r in db["rows"] if r["detail"] not in ("failed_infra", "refused")
    )
    students = json.loads(shared.STUDENTS_FILE.read_text(encoding="utf-8"))[:sample_size]
    wrong = 0
    for student in students:
        api = ui_seed.login(seed["base"], student["user"], student["password"])
        code, data = api.send("GET", f"/api/challenges/{seed['challenge_id']}/my-status")
        rows = data.get("tasks", []) if code == 200 and isinstance(data, dict) else []
        mine = next((t for t in rows if t["task_id"] == seed["task_id"]), None)
        used = counted.get(student["id"], 0)
        if (
            mine is None
            or mine["runs_used_today"] != used
            or mine["runs_left_today"] != max(0, mine["daily_limit"] - used)
        ):
            wrong += 1
    return wrong, len(students)


Result = tuple[str, bool | None, str]
NO_DATABASE = "not measured: the database is not reachable (LOADTEST_DATABASE_URL)"


def shown(count: int | None) -> str:
    return "not read" if count is None else str(count)


def busy(event: dict[str, Any]) -> bool:
    """A load refusal that names when to try again."""
    status = event["status"]
    return (
        event.get("code") in LOAD_CODES
        or status == 429
        or (status == 503 and event.get("retry_after") is not None)
    )


def failed(event: dict[str, Any]) -> bool:
    """Busy, a server error or no answer: what load causes."""
    return busy(event) or event["status"] == 0 or event["status"] >= 500


def accepted_ms(events: Iterable[dict[str, Any]]) -> list[float]:
    return [e["ms"] for e in events if e["status"] in (200, 202)]


def deadline_results(
    args: argparse.Namespace,
    seed: dict[str, Any],
    events: list[dict[str, Any]],
    samples: list[dict[str, Any]],
    logs: dict[str, int | None],
    chaos: list[tuple[float, str]],
    before: dict[str, list[Any]] | None,
) -> tuple[list[Result], list[str]]:
    """P1-P9 of the deadline burst, and the tables behind them."""
    results: list[Result] = []
    lines: list[str] = []

    # P1: answers to submits
    submits = [e for e in events if e["kind"] == "submit"]
    load = [e for e in submits if failed(e)]
    other = [
        e
        for e in submits
        if e["status"] not in (200, 202) and not failed(e) and e["code"] not in STUDENT_CODES
    ]
    before = [e for e in submits if e["t"] <= seed["deadline_epoch"]]
    by_answer = Counter(f"{e['path']} {e['status']} {e['code'] or ''}".strip() for e in submits)
    refused_to_student = [e for e in events if e["kind"] == "jupyter_refused"]
    results.append(
        (
            "P1",
            not load and not other,
            f"{len(submits)} submit calls ({len(before)} before the deadline); load answers "
            f"(503/5xx/timeouts/busy codes) {len(load)}; other refusals {len(other)}; one-click "
            f"submits JupyterLab would show as refused {len(refused_to_student)}",
        )
    )
    lines += ["## Answers by path", "", "| path status code | count |", "|---|---|"]
    lines += [f"| {key} | {count} |" for key, count in sorted(by_answer.items())]
    lines.append("")

    # P2: accept latency per path, retries included; a replay (200) answers from the stored row,
    # so only first accepts (202) measure a one-click submit
    hook = [
        e["ms"]
        for e in submits
        if e["path"].startswith("oneclick") and "button" not in e["path"] and e["status"] == 202
    ]
    button = accepted_ms(e for e in submits if "button" in e["path"])
    upload = accepted_ms(e for e in submits if e["path"].startswith("upload"))
    jupyter = [e["ms"] for e in events if e["kind"] == "jupyter_submitted"]
    p2 = (
        bool(hook)
        and (pct(hook, 0.95) or 0) < 300
        and (pct(hook, 0.99) or 0) < 1000
        and (pct(jupyter, 0.95) or 0) < 2000
        and (not button or (pct(button, 0.95) or 0) < 3000)
    )
    results.append(
        (
            "P2",
            p2,
            f"one-click first accept (202) p95 {fmt(pct(hook, 0.95))} p99 "
            f"{fmt(pct(hook, 0.99))}; JupyterLab "
            f"'Submitted' p95 {fmt(pct(jupyter, 0.95))} (LavBench side only, no Hub hops); button "
            f"p95 {fmt(pct(button, 0.95))}; upload p95 {fmt(pct(upload, 0.95))}",
        )
    )

    db = database_state(seed)
    p3 = p4 = None
    rows: list[dict[str, Any]] = db["rows"] if db else []
    finished = [r["finished"] for r in rows if r["finished"]]
    if db is None:
        results += [("P3", None, NO_DATABASE), ("P4", None, NO_DATABASE)]
    else:
        # P3: rows equal unique runs plus button presses plus uploads, nothing counted twice
        accepted = [e for e in submits if e["status"] in (200, 202) and e.get("submission_id")]
        expected = {e["submission_id"] for e in accepted}
        stored = {r["id"] for r in rows}
        runs = {(e["user"], e["run_id"]) for e in accepted if e["run_id"]}
        missing = expected - stored
        wrong, checked = runs_left_check(seed, db, args.runs_left_sample)
        p3 = (
            not missing
            and len(stored) == len(expected)
            and db["duplicate_runs"] == 0
            and db["counted_twice"] == 0
            and db["over_limit"] == 0
            and wrong == 0
        )
        results.append(
            (
                "P3",
                p3,
                f"rows {len(stored)}, accepted submission ids {len(expected)} ({len(runs)} "
                f"unique one-click runs), accepted but not stored {len(missing)}, duplicate run "
                f"rows {db['duplicate_runs']}, same Parquet counted twice {db['counted_twice']}, "
                f"students over the limit {db['over_limit']}, runs_left wrong for {wrong} of "
                f"{checked} checked",
            )
        )

        # P4: every row terminal within the drain limit; drain time W
        active = [r for r in rows if r["status"] in ("received", "queued", "running")]
        last_accept = max((r["created"] for r in rows), default=0.0)
        drain = (max(finished) - last_accept) if finished and last_accept else None
        per_row = [r["finished"] - r["created"] for r in rows if r["finished"]]
        fetch = [r["queued"] - r["created"] for r in rows if r["queued"] and r["run_id"]]
        counted = [s for s in samples if "submissions" in s]
        received_late = [
            s
            for s in counted
            if s["submissions"].get("received") and s["t"] > last_accept + args.drain_minutes * 60
        ]
        # Without row counts from the sampler a stuck received row could go unseen
        p4 = (
            not active
            and drain is not None
            and drain <= args.drain_minutes * 60
            and not received_late
            if counted
            else None
        )
        results.append(
            (
                "P4",
                p4,
                f"{'' if counted else 'not measured, no sample counted the rows; '}"
                f"active rows now {len(active)}; drain W {fmt(drain, ' s')} after the last "
                f"accept; per submission p50 {fmt(pct(per_row, 0.5), ' s')} p95 "
                f"{fmt(pct(per_row, 0.95), ' s')} max {fmt(max(per_row, default=None), ' s')}; "
                f"fetch (received to queued) p95 {fmt(pct(fetch, 0.95), ' s')}; twice the drain "
                f"{fmt(2 * drain if drain else None, ' s')}",
            )
        )
        outcomes = Counter(f"{r['status']} {r['detail']} {r['code']}".strip() for r in rows)
        lines += ["## Final rows", "", "| status detail code | rows |", "|---|---|"]
        lines += [f"| {key} | {count} |" for key, count in sorted(outcomes.items())]
        lines.append("")

    # P5: chaos events, judged by P3 and P4 of the same run
    results.append(
        (
            "P5",
            (p3 and p4) if chaos else None,
            f"{len(chaos)} chaos events (chaos.log); fetch retries logged "
            f"{shown(logs['fetch_retries'])}; judge with P3 and P4 (drain limit 35 min for this "
            "run)",
        )
    )
    results.append(("P6", *postgres(samples, logs)))
    results.append(("P7", *containers(samples, before)))

    # P8: SSE and leaderboard during scoring
    evicted = [e for e in events if e["kind"] == "sse_evicted"]
    first_accept = min((r["created"] for r in rows), default=0.0)
    scoring_end = max(finished, default=0.0)
    board = [
        e["ms"]
        for e in events
        if e["kind"] == "leaderboard_get" and first_accept <= e["t"] <= scoring_end
    ]
    pages = len({e["user"] for e in events if e["kind"] == "page_start"})
    results.append(
        (
            "P8",
            (not evicted and (pct(board, 0.95) or 0) < 300) if board else None,
            f"SSE evictions {len(evicted)} over {pages} pages; leaderboard GET during scoring p95 "
            f"{fmt(pct(board, 0.95))} ({len(board)} GETs)",
        )
    )

    # P9: the oldest-received alert, judged only when an outage long enough to raise it was induced
    api = [s for s in samples if "alerts" in s]
    fired = [s["t"] for s in api if "FILES_NOT_COLLECTED" in s["alerts"]]
    cleared = bool(fired) and not any("FILES_NOT_COLLECTED" in s["alerts"] for s in api[-3:])
    oldest = max((s.get("oldest_received_seconds") or 0 for s in api), default=0)
    outage = max(
        (int(m[1]) for _, text in chaos if (m := re.match(r"nanocolab-503 for (\d+)s", text))),
        default=0,
    )
    long_outage = outage >= ALERT_OUTAGE_SECONDS and bool(api)
    results.append(
        (
            "P9",
            (bool(fired) and cleared) if long_outage else None,
            f"{'' if long_outage else 'informational, no export outage of 15 min was induced; '}"
            f"FILES_NOT_COLLECTED seen in {len(fired)} of {len(api)} status samples, cleared at "
            f"the end: {cleared}; oldest received max {oldest} s",
        )
    )
    return results, lines


def start_results(
    events: list[dict[str, Any]],
    samples: list[dict[str, Any]],
    logs: dict[str, int | None],
    before: dict[str, list[Any]] | None,
    planned: set[str],
) -> list[Result]:
    """S1-S5 of the contest start: logins, launches, Postgres and the containers."""
    logins = [e for e in events if e["kind"] == "login"]
    launches = [e for e in events if e["kind"] == "launch"]
    launched = {e["user"] for e in launches if e["status"] == 200}
    refused = [e for e in logins + launches if busy(e)]
    broken = [e for e in logins + launches if failed(e) and not busy(e)]
    login_ms, launch_ms = accepted_ms(logins), accepted_ms(launches)
    return [
        (
            "S1",
            bool(planned) and launched >= planned and not broken,
            f"{len(launched & planned)} of {len(planned)} planned students got a launch token; "
            f"busy answers with Retry-After {len(refused)} (pressed again); timeouts and other "
            f"5xx {len(broken)}",
        ),
        (
            "S2",
            bool(login_ms)
            and (pct(login_ms, 0.95) or 0) < 2000
            and (pct(login_ms, 0.99) or 0) < 5000,
            f"login p95 {fmt(pct(login_ms, 0.95))} p99 {fmt(pct(login_ms, 0.99))} "
            f"({len(logins)} attempts)",
        ),
        (
            "S3",
            bool(launch_ms)
            and (pct(launch_ms, 0.95) or 0) < 2000
            and (pct(launch_ms, 0.99) or 0) < 5000,
            f"launch p95 {fmt(pct(launch_ms, 0.95))} p99 {fmt(pct(launch_ms, 0.99))} "
            f"({len(launches)} attempts, nanoColab's latency included)",
        ),
        ("S4", *postgres(samples, logs)),
        ("S5", *containers(samples, before)),
    ]


def postgres(samples: list[dict[str, Any]], logs: dict[str, int | None]) -> tuple[bool | None, str]:
    """Connections under 80% of max_connections, none refused, and no pool, lock or idle
    timeouts (P6, S4); lock waits and idle transactions are flagged, not judged."""
    pg = [s["pg"] for s in samples if "pg" in s]
    full = sum("too many clients" in s.get("errors", {}).get("pg", "") for s in samples)
    max_conn = max((p["connections"] for p in pg), default=0)
    limit = max((p["max_connections"] for p in pg), default=0)
    judged = (
        "too_many_connections",
        "lock_timeout",
        "idle_in_transaction_terminated",
        "busy_pool",
        "busy_lock",
        "busy_statement",
        "worker_pool_timeout",
    )
    counts = [logs[name] for name in judged]
    # A failure seen stands; a pass needs samples and every log
    broke = (bool(pg) and max_conn >= 0.8 * limit) or bool(full) or any(counts)
    ok = False if broke else None if not pg or None in counts else True
    waits = [p["lock_waits"] for p in pg]
    idle = max(pg, key=lambda p: p["idle_in_tx"], default={"idle_in_tx": 0, "connections": 0})
    idle_share = idle["idle_in_tx"] / idle["connections"] if idle["connections"] else 0
    flags = [
        f"FLAG: lock waits in {sum(1 for w in waits if w)} samples" if any(waits) else "",
        f"FLAG: idle in transaction over {IDLE_IN_TX_FLAG:.0%} of the connections"
        if idle_share > IDLE_IN_TX_FLAG
        else "",
    ]
    return ok, (
        f"connections max {max_conn} of {limit} ({len(pg)} samples); refused as too many "
        f"clients: {full} samples, {shown(logs['too_many_connections'])} log lines; lock waits "
        f"max {max(waits, default=0)}; idle in transaction max {idle['idle_in_tx']} of "
        f"{idle['connections']} ({idle_share:.0%}); Postgres lock timeouts "
        f"{shown(logs['lock_timeout'])}, statement timeouts {shown(logs['statement_timeout'])} "
        f"(shown only), idle terminations {shown(logs['idle_in_transaction_terminated'])}; "
        f"LavBench 503 for a busy database: pool {shown(logs['busy_pool'])}, lock "
        f"{shown(logs['busy_lock'])}, statement {shown(logs['busy_statement'])}; worker pool "
        f"timeouts {shown(logs['worker_pool_timeout'])}; dead tuples max "
        f"{max((p['dead_tuples'] for p in pg), default=0)}"
        + "".join(f"; {flag}" for flag in flags if flag)
    )


def containers(
    samples: list[dict[str, Any]], before: dict[str, list[Any]] | None
) -> tuple[bool | None, str]:
    """No OOM kill during the run, container memory under its limit, broker memory under half
    its maxmemory and no breaker opened (P7, S5); each part needs its own readings."""
    now = restarts()
    restarted = {
        name: count - before[name][0]
        for name, (count, _) in now.items()
        if before and name in before and count > before[name][0]
    }
    # OOMKilled describes the last exit: new if it was clear before or the container restarted
    oom = sorted(
        name
        for name, (_, killed) in now.items()
        if killed and (before is None or not before.get(name, [0, False])[1] or name in restarted)
    )
    memory: dict[str, float] = {}
    for s in samples:
        for name, value in s.get("mem_percent", {}).items():
            memory[name] = max(memory.get(name, 0.0), float(str(value).rstrip("%")))
    high = {name: value for name, value in memory.items() if value >= MEMORY_LIMIT_PERCENT}
    broker_samples = [s for s in samples if "broker_max" in s]
    used = [s["broker_used"] / s["broker_max"] for s in broker_samples if s["broker_max"]]
    opened = sorted({k for s in broker_samples for k, v in s["breakers_open"].items() if v})
    parts = {
        "Docker restarts and OOM kills": bool(now) and before is not None,
        "container memory": bool(memory),
        "broker maxmemory": bool(used),
        "breakers": bool(broker_samples),
    }
    missing = [name for name, read in parts.items() if not read]
    # A failure seen stands; a pass needs every part read
    broke = bool(oom or high or opened) or max(used, default=0) >= 0.5
    ok = False if broke else None if missing else True
    top = max(memory.items(), key=lambda item: item[1], default=("none", 0.0))
    return ok, (
        f"OOM-killed during the run {oom or 'none'}; restarts during the run "
        f"{restarted or 'none'}; container memory max {top[1]:.0f}% ({top[0]}), at or over "
        f"{MEMORY_LIMIT_PERCENT}%: {sorted(high) or 'none'}; broker memory max "
        f"{max(used, default=0):.0%} of maxmemory; breakers opened {opened or 'none'} "
        f"({len(broker_samples)} broker samples)"
        + (f"; not read: {', '.join(missing)}" if missing else "")
    )


def _bucket(t: float, anchor: float) -> int:
    return int((t - anchor) // BUCKET_SECONDS)


def timeline(
    events: list[dict[str, Any]],
    samples: list[dict[str, Any]],
    chaos: list[tuple[float, str]],
    anchor: float,
    key: str,
) -> list[str]:
    """10 s buckets: one row each with a failure, a chaos event or 1% of the key requests;
    the quiet stretches between them collapse into a row per minute with totals and peaks."""
    requests = [e for e in events if "t" in e and "status" in e]
    if not requests:
        return []
    asked: dict[int, list[dict[str, Any]]] = {}
    for e in requests:
        asked.setdefault(_bucket(e["t"], anchor), []).append(e)
    sampled: dict[int, list[dict[str, Any]]] = {}
    for s in samples:
        sampled.setdefault(_bucket(s["t"], anchor), []).append(s)
    marks: dict[int, list[str]] = {}
    for t, text in chaos:
        marks.setdefault(_bucket(t, anchor), []).append(text)
    busiest = max(1, sum(e["kind"] == key for e in requests) // 100)
    first = min(min(asked), min(marks, default=0))
    last = max(max(asked), max(marks, default=0), max(sampled, default=0))

    def row(buckets: list[int], label: str) -> str:
        sent = [e for b in buckets for e in asked.get(b, [])]
        keyed = [e["ms"] for e in sent if e["kind"] == key]
        seen = [s for b in buckets for s in sampled.get(b, [])]

        def peak(*path: str) -> str:
            values = []
            for s in seen:
                value: Any = s
                for part in path:
                    value = value.get(part) if isinstance(value, dict) else None
                if value is not None:
                    values.append(value)
            return str(max(values)) if values else ""

        cells = [
            label,
            str(len(sent)),
            str(len(keyed)),
            fmt(pct(keyed, 0.5), "") if keyed else "",
            fmt(pct(keyed, 0.95), "") if keyed else "",
            fmt(max(keyed), "") if keyed else "",
            str(sum(busy(e) for e in sent)),
            str(sum(e["status"] >= 500 and not busy(e) for e in sent)),
            str(sum(e["status"] == 0 for e in sent)),
            peak("pg", "connections"),
            peak("pg", "lock_waits"),
            peak("submissions", "received"),
            peak("submissions", "queued"),
            peak("oldest_received_seconds"),
            "; ".join(text for b in buckets for text in marks.get(b, [])),
        ]
        return "| " + " | ".join(cells) + " |"

    keys = "launches" if key == "launch" else "submits"
    out = [
        f"| s | requests | {keys} | p50 ms | p95 ms | max ms | busy | 5xx | timeouts | DB conn |"
        " lock waits | received | queued | oldest received s | chaos |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    quiet: list[int] = []

    def flush() -> None:
        start, end = quiet[0] * BUCKET_SECONDS, (quiet[-1] + 1) * BUCKET_SECONDS
        out.append(row(quiet, f"{start:+d} to {end:+d} (quiet)"))
        quiet.clear()

    for b in range(first, last + 1):
        sent = asked.get(b, [])
        keyed = sum(e["kind"] == key for e in sent)
        if b in marks or keyed >= busiest or any(failed(e) for e in sent):
            if quiet:
                flush()
            out.append(row([b], f"{b * BUCKET_SECONDS:+d}"))
            continue
        quiet.append(b)
        if len(quiet) == QUIET_ROW_BUCKETS:
            flush()
    if quiet:
        flush()
    return out


def chaos_events(folder: Path) -> list[tuple[float, str]]:
    """chaos.log as (epoch, text): one ``<ISO time>Z <text>`` line per hook."""
    path = folder / "chaos.log"
    out = []
    for line in path.read_text(encoding="utf-8").splitlines() if path.exists() else []:
        stamp, _, text = line.partition(" ")
        at = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()
        out.append((at, text))
    return out


def planned_load(
    folder: Path, phase: str, events: list[dict[str, Any]], malformed: int
) -> tuple[set[str], list[str], str]:
    """The planned students, the table of planned against sent, and why the generator fell
    short ("" when it ran the whole plan)."""
    plans = [json.loads(path.read_text(encoding="utf-8")) for path in folder.glob("plan-*.json")]
    if not plans:
        reason = "no plan-*.json from the load generator"
        return set(), ["## Planned load", "", f"Not checked: {reason}.", ""], reason
    counts = {plan["processes"] for plan in plans}
    indices = sorted(plan["process"] for plan in plans)
    complete = len(counts) == 1 and indices == list(range(counts.pop()))
    planned = {item["user"]: item for plan in plans for item in plan["planned"]}
    pages = {user for plan in plans for user in plan["pages"]}
    begun = {"submit", "skipped"} if phase == "deadline" else {"login"}
    sent = {e["user"] for e in events if e["kind"] in begun}
    opened = {e["user"] for e in events if e["kind"] == "page_start"}
    late = [e["behind"] for e in events if e["kind"] == "late_start"]
    done = [e for e in events if e["kind"] == "process_done"]
    hot = sum(bool(e["cpu_warning"]) for e in done)
    very_late = sum(behind > LATE_LIMIT_SECONDS for behind in late)
    streams = Counter(
        f"{e['kind']} {e.get('status', e.get('error', ''))}".strip()
        for e in events
        if e["kind"] in ("sse_refused", "sse_error", "sse_evicted")
    )
    reasons = [
        "" if complete else f"plan files of processes {indices}, not 0 to n-1 of one n",
        f"{len(planned.keys() - sent)} planned students never sent"
        if planned.keys() - sent
        else "",
        f"{len(pages - opened)} planned pages never opened" if pages - opened else "",
        f"{very_late} users started over {LATE_LIMIT_SECONDS} s late" if very_late else "",
        f"{hot} Locust processes passed 90% CPU" if hot else "",
        f"{len(plans) - len(done)} Locust processes did not end" if len(done) < len(plans) else "",
    ]
    reason = "; ".join(r for r in reasons if r)
    paths = Counter(item["path"] for item in planned.values())
    lines = [
        "## Planned load",
        "",
        "| | planned | seen |",
        "|---|---|---|",
        f"| Locust processes | {len(plans)} plan files | {len(done)} ended, {hot} with Locust's "
        "CPU usage warning |",
        f"| students | {len(planned)} ({', '.join(f'{k} {v}' for k, v in sorted(paths.items()))})"
        f" | {len(planned.keys() & sent)} sent |",
        f"| task pages | {len(pages)} | {len(pages & opened)} opened |",
        f"| late starts (over 1 s) | 0 | {len(late)}, max {max(late, default=0):.1f} s |",
        f"| stream refusals, errors, evictions | | {dict(streams) or 'none'} |",
        f"| malformed log lines | 0 | {malformed} |",
        "",
        f"The generator fell short: {reason}. A criterion that would pass shows not measured."
        if reason
        else "The generator sent the whole plan.",
        "",
    ]
    return set(planned), lines, reason


def sampler_lines(samples: list[dict[str, Any]], malformed: int) -> list[str]:
    """How many samples each source missed, and why."""
    missed = Counter(
        f"{source}: {error}" for s in samples for source, error in s.get("errors", {}).items()
    )
    lines = ["## Sampler", "", f"{len(samples)} samples, {malformed} malformed lines."]
    if missed:
        lines += ["", "| source: error | samples missed |", "|---|---|"]
        lines += [f"| {key} | {count} |" for key, count in missed.most_common()]
    return [*lines, ""]


def report(args: argparse.Namespace) -> None:
    seed = _seed()
    folder = shared.run_dir()
    started_file = folder / "started_at"
    started = float(started_file.read_text()) if started_file.exists() else seed["seeded_at"]
    events, bad_events = _read_jsonl(sorted(folder.glob("requests-*.jsonl")))
    samples, bad_samples = _read_jsonl(sorted(folder.glob("samples.jsonl")))
    chaos = chaos_events(folder)
    logs = log_counts(folder, started)
    before_file = folder / "restarts_before.json"
    before = json.loads(before_file.read_text(encoding="utf-8")) if before_file.exists() else None
    start = seed["phase"] == "start"
    moment = f"start {seed['start']}" if start else f"deadline {seed['deadline']}"
    planned, plan_lines, short = planned_load(folder, seed["phase"], events, bad_events)
    if start:
        results, details = start_results(events, samples, logs, before, planned), []
    else:
        results, details = deadline_results(args, seed, events, samples, logs, chaos, before)
    if short:
        # A pass needs the planned load; a failure stands whatever the generator did
        results = [
            (name, None, f"not measured, the generator fell short; {detail}")
            if ok
            else (name, ok, detail)
            for name, ok, detail in results
        ]
    lines = [
        f"# Load test report: {folder.name}",
        "",
        f"- Seed: {seed['students']} students, {moment}, emergency upload "
        f"{'on' if seed['emergency_upload'] else 'off'}",
        f"- Generated {datetime.now(UTC).isoformat(timespec='seconds')}",
        "",
        "## Pass criteria",
        "",
        "| # | result | measured |",
        "|---|---|---|",
        *[f"| {name} | {verdict(ok)} | {detail} |" for name, ok, detail in results],
        "",
        *plan_lines,
        f"## Timeline (10 s buckets, seconds from the {moment.split()[0]})",
        "",
        *timeline(events, samples, chaos, shared.anchor(seed), "launch" if start else "submit"),
        "",
        *details,
        *sampler_lines(samples, bad_samples),
        "## Log counts since the run started",
        "",
        *[f"- {name}: {shown(count)}" for name, count in logs.items()],
    ]
    if chaos:
        lines += ["", "## Chaos events", ""]
        lines += [f"- {datetime.fromtimestamp(t, UTC):%H:%M:%S} {text}" for t, text in chaos]
    out = folder / "report.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(out.read_text(encoding="utf-8"))  # noqa: T201


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sampling = sub.add_parser("sample")
    sampling.add_argument("--interval", type=float, default=5)
    sampling.add_argument("--max-minutes", type=float, default=120)
    reporting = sub.add_parser("report")
    reporting.add_argument("--drain-minutes", type=float, default=20)
    reporting.add_argument("--runs-left-sample", type=int, default=100)
    args = parser.parse_args()
    if args.command == "sample":
        with contextlib.suppress(KeyboardInterrupt):
            sample(args)
    else:
        report(args)


if __name__ == "__main__":
    main()
