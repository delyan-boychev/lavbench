#!/usr/bin/env python3
"""Sample a load-test run's stack and check the pass criteria P1-P9 afterwards.

  collect.py sample [--interval 5] [--max-minutes 120]   until Ctrl-C or the limit
  collect.py report [--drain-minutes 20]                 writes report.md in the run folder

``sample`` records every few seconds: Postgres connections, lock waits, idle transactions and
dead tuples (pg_stat_activity, through docker exec), the task's submissions by status, broker
Redis memory and both nanoColab breakers, container memory, and the admin system status
(queue depths, the oldest received row, alerts). ``report`` adds the load generator's own
log (requests-*.jsonl), the final database state, container restarts and OOM kills, and
the Postgres and LavBench logs since the run started. Container names are the compose ones.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import subprocess
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import shared

sys.path.insert(0, str(shared.ROOT / "scripts"))
import api_smoke_test as smoke
from ui_check import seed as ui_seed

DB = ("lavbench_db", "lavbench_user", "lavbench_db")
BROKER = "lavbench_redis"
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
# Log lines that break P6 and P7 (Postgres and LavBench logs)
LOG_PATTERNS = {
    "lock_timeout": (DB[0], "canceling statement due to lock timeout"),
    "statement_timeout": (DB[0], "canceling statement due to statement timeout"),
    "idle_in_transaction_terminated": (DB[0], "idle-in-transaction timeout"),
    "too_many_connections": (DB[0], "too many clients already"),
    "pool_timeout": ("lavbench_backend", "QueuePool limit"),
    "breaker_open": ("lavbench_fetch", "keeps failing; calls are paused"),
    "fetch_retries": ("lavbench_fetch", "Retry in"),
}
COMMAND_TIMEOUT = 15


def run(command: list[str], stdin: str | None = None) -> str:
    """A bounded docker call; an unreachable container gives an empty answer."""
    try:
        done = subprocess.run(  # noqa: S603
            command,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=COMMAND_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return ""
    return done.stdout


def psql(sql: str, **variables: str | int) -> list[list[str]]:
    """Rows of a query read from stdin; psql quotes the :'name' variables itself."""
    container, user, database = DB
    command = ["docker", "exec", "-i", container, "psql", "-U", user, "-d", database, "-AtF", "|"]
    for name, value in variables.items():
        command += ["-v", f"{name}={value}"]
    out = run([*command, "-f", "-"], stdin=sql)
    return [line.split("|") for line in out.splitlines() if line]


def redis(*args: str) -> str:
    # The broker container carries its password in REDISCLI_AUTH, as its health check uses it
    return run(["docker", "exec", BROKER, "redis-cli", "--no-auth-warning", *args]).strip()


def _seed() -> dict[str, Any]:
    return json.loads(shared.SEED_FILE.read_text(encoding="utf-8"))


def admin_api(seed: dict[str, Any]) -> smoke.Api:
    user, key = smoke.read_admin_credentials(seed["admin_credentials"])
    return ui_seed.login(seed["base"], user, key)


def sample_once(api: smoke.Api, task_id: str) -> dict[str, Any]:
    now = time.time()
    row = psql(
        "SELECT"
        " (SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend'),"
        " (SELECT count(*) FROM pg_stat_activity WHERE state = 'active'"
        "  AND backend_type = 'client backend'),"
        " (SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'),"
        " (SELECT count(*) FROM pg_stat_activity WHERE state LIKE 'idle in transaction%'),"
        " current_setting('max_connections'),"
        " (SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'autovacuum worker'),"
        " (SELECT n_dead_tup FROM pg_stat_user_tables WHERE relname = 'submissions')"
    )
    pg = dict(
        zip(
            (
                "connections",
                "active",
                "lock_waits",
                "idle_in_tx",
                "max_connections",
                "autovacuum",
                "dead_tuples",
            ),
            (int(v or 0) for v in (row[0] if row else [])),
            strict=False,
        )
    )
    statuses = {
        status: int(count)
        for status, count in psql(
            "SELECT status, count(*) FROM submissions WHERE NOT is_baseline"
            " AND task_id = :'task' GROUP BY status",
            task=task_id,
        )
    }
    memory = dict(
        line.split(":", 1) for line in redis("INFO", "memory").splitlines() if ":" in line
    )
    breakers = {key: redis("HEXISTS", key, "opened") == "1" for key in BREAKERS}
    stats = {}
    for line in run(
        ["docker", "stats", "--no-stream", "--format", "{{json .}}", *CONTAINERS]
    ).splitlines():
        with contextlib.suppress(ValueError, KeyError):
            item = json.loads(line)
            stats[item["Name"]] = item["MemPerc"]
    code, status = api.send("GET", "/api/admin/system-status", timeout=10)
    system = status if code == 200 and isinstance(status, dict) else {}
    return {
        "t": now,
        "pg": pg,
        "submissions": statuses,
        "broker_used": int(memory.get("used_memory", "0").strip() or 0),
        "broker_max": int(memory.get("maxmemory", "0").strip() or 0),
        "breakers_open": breakers,
        "mem_percent": stats,
        "status_code": code,
        "queues": {q["name"]: q["queued"] for q in system.get("queues", [])},
        "received": system.get("submissions", {}).get("received"),
        "oldest_received_seconds": system.get("submissions", {}).get("oldest_received_seconds"),
        "alerts": sorted({a["code"] for a in system.get("alerts", [])}),
    }


def sample(args: argparse.Namespace) -> None:
    seed = _seed()
    api = admin_api(seed)
    out = shared.run_dir() / "samples.jsonl"
    started = time.time()
    (shared.run_dir() / "started_at").write_text(str(started), encoding="utf-8")
    print(f"sampling into {out}; Ctrl-C stops", flush=True)  # noqa: T201
    with out.open("a", encoding="utf-8") as handle:
        while time.time() - started < args.max_minutes * 60:
            took = time.time()
            with contextlib.suppress(Exception):
                handle.write(json.dumps(sample_once(api, seed["task_id"])) + "\n")
                handle.flush()
            time.sleep(max(0.0, args.interval - (time.time() - took)))


# ── Report ──


def _read_jsonl(paths: list[Path]) -> list[dict[str, Any]]:
    rows = []
    for path in paths:
        for line in path.read_text(encoding="utf-8").splitlines():
            with contextlib.suppress(ValueError):
                rows.append(json.loads(line))
    return rows


def pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]


def fmt(value: float | None, unit: str = " ms") -> str:
    return "n/a" if value is None else f"{value:.0f}{unit}"


def verdict(ok: bool | None) -> str:
    return {True: "PASS", False: "FAIL", None: "not measured"}[ok]


def log_counts(since: float) -> dict[str, int]:
    stamp = datetime.fromtimestamp(since, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    counts = {}
    for name, (container, needle) in LOG_PATTERNS.items():
        try:
            done = subprocess.run(  # noqa: S603
                ["docker", "logs", "--since", stamp, container],  # noqa: S607
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            counts[name] = (done.stdout + done.stderr).count(needle)
        except subprocess.TimeoutExpired:
            counts[name] = -1
    return counts


def restarts() -> dict[str, tuple[int, bool]]:
    out = {}
    for name in CONTAINERS:
        line = run(
            ["docker", "inspect", "-f", "{{.RestartCount}} {{.State.OOMKilled}}", name]
        ).split()
        if len(line) == 2:
            out[name] = (int(line[0]), line[1] == "true")
    return out


def database_state(task_id: str, daily_limit: int) -> dict[str, Any]:
    rows = psql(
        "SELECT id, user_id, origin, coalesce(workspace_run_id, ''), status,"
        " coalesce(detailed_status, ''), coalesce(failure_code, ''),"
        " extract(epoch FROM created_at), coalesce(extract(epoch FROM queued_at), 0),"
        " coalesce(extract(epoch FROM finished_at), 0)"
        " FROM submissions WHERE NOT is_baseline AND task_id = :'task'",
        task=task_id,
    )
    duplicates = psql(
        "SELECT count(*) FROM (SELECT 1 FROM submissions"
        " WHERE NOT is_baseline AND task_id = :'task' AND workspace_run_id IS NOT NULL"
        " GROUP BY user_id, workspace_run_id HAVING count(*) > 1) d",
        task=task_id,
    )
    # Counted as quota_counted counts: neither a platform failure nor a refused file
    counted_twice = psql(
        "SELECT count(*) FROM (SELECT 1 FROM submissions"
        " WHERE NOT is_baseline AND task_id = :'task' AND artifact_sha256 IS NOT NULL"
        " AND coalesce(detailed_status, '') NOT IN ('failed_infra', 'refused')"
        " GROUP BY user_id, artifact_sha256 HAVING count(*) > 1) d",
        task=task_id,
    )
    over_limit = psql(
        "SELECT count(*) FROM (SELECT 1 FROM submissions"
        " WHERE NOT is_baseline AND task_id = :'task'"
        " AND coalesce(detailed_status, '') NOT IN ('failed_infra', 'refused')"
        " GROUP BY user_id HAVING count(*) > :limit) d",
        task=task_id,
        limit=daily_limit,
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
        "rows": [dict(zip(keys, row, strict=False)) for row in rows],
        "duplicate_runs": int(duplicates[0][0]) if duplicates else -1,
        "counted_twice": int(counted_twice[0][0]) if counted_twice else -1,
        "over_limit": int(over_limit[0][0]) if over_limit else -1,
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


def report(args: argparse.Namespace) -> None:
    seed = _seed()
    folder = shared.run_dir()
    started_file = folder / "started_at"
    started = float(started_file.read_text()) if started_file.exists() else seed["seeded_at"]
    events = _read_jsonl(sorted(folder.glob("requests-*.jsonl")))
    samples = _read_jsonl([folder / "samples.jsonl"]) if (folder / "samples.jsonl").exists() else []
    db = database_state(seed["task_id"], seed["daily_limit"])
    lines = [f"# Load test report: {folder.name}", ""]
    lines += [
        f"- Seed: {seed['students']} students, deadline {seed['deadline']}, emergency upload "
        f"{'on' if seed['emergency_upload'] else 'off'}",
        f"- Generated {datetime.now(UTC).isoformat(timespec='seconds')}",
        "",
    ]
    results: list[tuple[str, bool | None, str]] = []

    # P1: answers to submits
    submits = [e for e in events if e["kind"] == "submit"]
    deadline = seed["deadline_epoch"]

    def by_load(e: dict[str, Any]) -> bool:
        return e["code"] in LOAD_CODES or e["status"] == 0 or e["status"] >= 500

    load = [e for e in submits if by_load(e)]
    other = [
        e
        for e in submits
        if e["status"] not in (200, 202) and not by_load(e) and e["code"] not in STUDENT_CODES
    ]
    before = [e for e in submits if e["t"] <= deadline]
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

    # P2: accept latency per path
    def ms(kind_filter: Any) -> list[float]:
        return [e["ms"] for e in submits if kind_filter(e["path"]) and e["status"] in (200, 202)]

    hook = ms(lambda p: p.startswith("oneclick") and "button" not in p)
    button = ms(lambda p: "button" in p)
    upload = ms(lambda p: p == "upload")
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
            f"one-click accept p95 {fmt(pct(hook, 0.95))} p99 {fmt(pct(hook, 0.99))}; JupyterLab "
            f"'Submitted' p95 {fmt(pct(jupyter, 0.95))} (LavBench side only, no Hub hops); button "
            f"p95 {fmt(pct(button, 0.95))}; upload p95 {fmt(pct(upload, 0.95))}",
        )
    )

    # P3: rows equal unique runs plus button presses plus uploads, nothing counted twice
    accepted = [e for e in submits if e["status"] in (200, 202) and e.get("submission_id")]
    expected = {e["submission_id"] for e in accepted}
    stored = {r["id"] for r in db["rows"]}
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
            f"rows {len(stored)}, accepted submission ids {len(expected)} ({len(runs)} unique "
            f"one-click runs), accepted but not stored {len(missing)}, duplicate run rows "
            f"{db['duplicate_runs']}, same Parquet counted twice {db['counted_twice']}, students "
            f"over the limit {db['over_limit']}, runs_left wrong for {wrong} of {checked} checked",
        )
    )

    # P4: every row terminal within the drain limit; drain time W
    rows = db["rows"]
    active = [r for r in rows if r["status"] in ("received", "queued", "running")]
    last_accept = max((float(r["created"]) for r in rows), default=0.0)
    finished = [float(r["finished"]) for r in rows if float(r["finished"])]
    drain = (max(finished) - last_accept) if finished and last_accept else None
    per_row = [float(r["finished"]) - float(r["created"]) for r in rows if float(r["finished"])]
    fetch = [
        float(r["queued"]) - float(r["created"]) for r in rows if float(r["queued"]) and r["run_id"]
    ]
    received_late = [
        s
        for s in samples
        if (s.get("submissions") or {}).get("received")
        and s["t"] > last_accept + args.drain_minutes * 60
    ]
    p4 = not active and drain is not None and drain <= args.drain_minutes * 60 and not received_late
    results.append(
        (
            "P4",
            p4,
            f"active rows now {len(active)}; drain W {fmt(drain, ' s')} after the last accept; "
            f"per submission p50 {fmt(pct(per_row, 0.5), ' s')} "
            f"p95 {fmt(pct(per_row, 0.95), ' s')} max {fmt(max(per_row, default=None), ' s')}; "
            f"fetch (received to queued) p95 {fmt(pct(fetch, 0.95), ' s')}; twice the drain "
            f"{fmt(2 * drain if drain else None, ' s')}",
        )
    )
    outcomes = Counter(f"{r['status']} {r['detail']} {r['code']}".strip() for r in rows)
    lines += ["## Final rows", "", "| status detail code | rows |", "|---|---|"]
    lines += [f"| {key} | {count} |" for key, count in sorted(outcomes.items())]
    lines.append("")

    # P5: chaos events, judged by P3 and P4 of the same run
    chaos = folder / "chaos.log"
    chaos_lines = chaos.read_text(encoding="utf-8").splitlines() if chaos.exists() else []
    logs = log_counts(started)
    results.append(
        (
            "P5",
            (p3 and p4) if chaos_lines else None,
            f"{len(chaos_lines)} chaos events (chaos.log); fetch retries logged "
            f"{logs['fetch_retries']}; judge with P3 and P4 (drain limit 35 min for this run)",
        )
    )

    # P6: Postgres
    pg = [s["pg"] for s in samples if s.get("pg")]
    max_conn = max((p.get("connections", 0) for p in pg), default=0)
    limit = max((p.get("max_connections", 0) for p in pg), default=0)
    p6 = (
        bool(pg)
        and max_conn < 0.8 * limit
        and logs["lock_timeout"] == 0
        and logs["idle_in_transaction_terminated"] == 0
        and logs["pool_timeout"] == 0
    )
    results.append(
        (
            "P6",
            p6,
            f"connections max {max_conn} of {limit}; lock waits max "
            f"{max((p.get('lock_waits', 0) for p in pg), default=0)}; idle in transaction max "
            f"{max((p.get('idle_in_tx', 0) for p in pg), default=0)}; lock_timeout errors "
            f"{logs['lock_timeout']}, statement timeouts {logs['statement_timeout']}, idle "
            f"terminations {logs['idle_in_transaction_terminated']}, pool timeouts logged "
            f"{logs['pool_timeout']} (pool wait itself is not exposed); dead tuples max "
            f"{max((p.get('dead_tuples', 0) for p in pg), default=0)}",
        )
    )

    # P7: memory, broker, breakers
    restarted = restarts()
    oom = [name for name, (_, killed) in restarted.items() if killed]
    broker = [s["broker_used"] / s["broker_max"] for s in samples if s.get("broker_max")]
    opened = sorted({k for s in samples for k, v in s.get("breakers_open", {}).items() if v})
    p7 = not oom and (max(broker, default=0) < 0.5) and not opened and logs["breaker_open"] == 0
    results.append(
        (
            "P7",
            p7 if samples else None,
            f"OOM-killed {oom or 'none'}; restarts "
            f"{ {k: v[0] for k, v in restarted.items() if v[0]} or 'none' }; broker memory max "
            f"{max(broker, default=0):.0%} of maxmemory; breakers opened {opened or 'none'}",
        )
    )

    # P8: SSE and leaderboard during scoring
    evicted = [e for e in events if e["kind"] == "sse_evicted"]
    first_accept = min((float(r["created"]) for r in rows), default=0.0)
    scoring_end = max(finished, default=0.0)
    board = [
        e["ms"]
        for e in events
        if e["kind"] == "leaderboard_get" and first_accept <= e["t"] <= scoring_end
    ]
    pages = len({e["user"] for e in events if e["kind"] == "sse_closed"})
    results.append(
        (
            "P8",
            (not evicted and (pct(board, 0.95) or 0) < 300) if board else None,
            f"SSE evictions {len(evicted)} over {pages} pages; leaderboard GET during scoring p95 "
            f"{fmt(pct(board, 0.95))} ({len(board)} GETs)",
        )
    )

    # P9: the oldest-received alert
    fired = [s["t"] for s in samples if "FILES_NOT_COLLECTED" in s.get("alerts", [])]
    cleared = bool(fired) and not any(
        "FILES_NOT_COLLECTED" in s.get("alerts", []) for s in samples[-3:]
    )
    oldest = max((s.get("oldest_received_seconds") or 0 for s in samples), default=0)
    results.append(
        (
            "P9",
            (bool(fired) and cleared) if chaos_lines else None,
            f"FILES_NOT_COLLECTED seen in {len(fired)} samples, cleared at the end: {cleared}; "
            f"oldest received max {oldest} s (the alert needs 15 min, so a 60 s outage alone "
            "does not raise it)",
        )
    )

    # The verdicts go right after the header, before the detail tables
    header = 5
    lines[header:header] = (
        ["## Pass criteria", "", "| # | result | measured |", "|---|---|---|"]
        + [f"| {name} | {verdict(ok)} | {detail} |" for name, ok, detail in results]
        + [""]
    )
    lines += ["## Log counts since the run started", ""]
    lines += [f"- {name}: {count}" for name, count in logs.items()]
    if chaos_lines:
        lines += ["", "## Chaos events", "", *[f"- {line}" for line in chaos_lines]]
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
