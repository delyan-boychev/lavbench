#!/usr/bin/env python3
"""Prepare and seed a throwaway LavBench stack for the submit load test.

  seed.py prepare   throwaway nanoColab API key and webhook secret, copied into the git-ignored
                    secrets/ the stack mounts, and a .env pointing LavBench at the fake nanoColab
  seed.py seed      one competition with a file-mode task in a workspace round, N students,
                    the emergency upload on, and the deadline a few minutes ahead; with
                    LOADTEST_PHASE=start the start is a few minutes ahead instead and the
                    students have no workspace yet (their first launch creates it)

The competition, task and students go through the admin API. The published environment and the
students' workspaces are rows nanoColab's build and launch would create, so they are written
directly, as the UI check writes its crowd. Credentials go to ~/.cache/lavbench-loadtest/ only.
Run from the repository root with the lavbench_backend environment (pandas, pyarrow).
"""

from __future__ import annotations

import argparse
import base64
import csv
import datetime as dt
import io
import json
import os
import secrets
import shutil
import sys
import time
from pathlib import Path

import shared

sys.path.insert(0, str(shared.ROOT / "scripts"))
import api_smoke_test as smoke
from ui_check import seed as ui_seed

API_KEY_NAME = "loadtest_nanocolab_api_key"
WEBHOOK_NAME = "loadtest_nanocolab_webhook_secret"
ENV_LINES = {
    # Plain http only to a local host: fake.sh relays it to the fake on the stack's network
    "NANOCOLAB_API_URL": "http://127.0.0.1:8099",
    "NANOCOLAB_ALLOW_INSECURE_HTTP": "true",
    "NANOCOLAB_API_KEY_FILE": f"/run/secrets/lavbench/{API_KEY_NAME}",
    "NANOCOLAB_WEBHOOK_SECRET_FILE": f"/run/secrets/lavbench/{WEBHOOK_NAME}",
    # The environment sync would only meet the fake's 503s; once a day keeps the logs readable
    "NANOCOLAB_SYNC_INTERVAL_SECONDS": "86400",
}
PHASES = ("deadline", "start")
# A start-phase competition stays open this long after its start
START_PHASE_HOURS = 4
# Rows per CSV import: each password hash takes about 0.3 s on the server
CSV_ROWS = 50
CSV_ATTEMPTS = 20


def prepare(args: argparse.Namespace) -> None:
    """Write the throwaway secrets once, then the .env the stack reads."""
    if not shared.API_KEY_FILE.exists():
        shared.write_private(shared.API_KEY_FILE, f"ncak_loadtest_{secrets.token_hex(24)}\n")
    if not shared.WEBHOOK_SECRET_FILE.exists():
        secret = base64.b64encode(secrets.token_bytes(32)).decode()
        shared.write_private(shared.WEBHOOK_SECRET_FILE, f"whsec_{secret}\n")
    target = shared.ROOT / "secrets"
    target.mkdir(exist_ok=True)
    for source, name in (
        (shared.API_KEY_FILE, API_KEY_NAME),
        (shared.WEBHOOK_SECRET_FILE, WEBHOOK_NAME),
    ):
        shutil.copyfile(source, target / name)
        # The stack runs as nobody; these are throwaway load-test secrets
        os.chmod(target / name, 0o644)
    env = shared.ROOT / ".env"
    wanted = [f"{key}={value}" for key, value in ENV_LINES.items()]
    if env.exists():
        have = env.read_text(encoding="utf-8").splitlines()
        missing = [line for line in wanted if line not in have]
        if missing:
            raise SystemExit(
                f"{env} exists; add these lines and restart the stack:\n" + "\n".join(missing)
            )
    else:
        shared.write_private(env, "\n".join(wanted) + "\n")
    print(f"secrets in {target}, settings in {env}")  # noqa: T201


def _students_csv(first: int, count: int) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["name", "surname", "middle_name", "birth_date", "grade", "school", "city"])
    for i in range(first, first + count):
        writer.writerow(
            ["Load", f"Student{i:05d}", "T", "2009-01-01", "11", "Load School", "Sofia"]
        )
    return buffer.getvalue().encode()


def import_students(api: smoke.Api, cid: str, total: int) -> list[dict[str, str]]:
    """Register the students in CSV batches, waiting out the import's rate limit."""
    students: list[dict[str, str]] = []
    attempts = 0
    while len(students) < total:
        count = min(CSV_ROWS, total - len(students))
        code, data = api.multipart(
            "POST",
            "/api/admin/import-competitors-csv",
            {"challenge_id": cid},
            {"file": ("students.csv", _students_csv(len(students), count))},
            timeout=300,
        )
        if code == 429 and attempts < CSV_ATTEMPTS:
            attempts += 1
            time.sleep(int(api.last_headers.get("Retry-After", "10")))
            continue
        if code != 201 or not isinstance(data, dict):
            raise SystemExit(f"student import failed: HTTP {code} {data}")
        students += [
            {
                "id": row["id"],
                "user": row["generated_username"],
                "password": row["generated_password"],
            }
            for row in data["competitors"]
        ]
        print(f"students: {len(students)}/{total}", flush=True)  # noqa: T201
    return students


def publish_workspaces(
    container: str, cid: str, tid: str, students: list[dict[str, str]]
) -> dict[str, str]:
    """Write the published environment and one workspace per student, as nanoColab would."""
    workspaces = {s["id"]: shared.workspace_id(s["id"]) for s in students}
    script = (
        "import json, uuid\n"
        "from app import create_app\n"
        "from models import Task, db\n"
        "from models.environment import Environment, Workspace\n"
        "from services.environment_service import event_external_id\n"
        "from utils.dates import utcnow\n"
        "with create_app().app_context():\n"
        f"    cid, tid = '{cid}', '{tid}'\n"
        f"    workspaces = json.loads('{json.dumps(workspaces)}')\n"
        "    env = Environment.query.filter_by(challenge_id=cid).first()\n"
        "    env = env or Environment(challenge_id=cid)\n"
        "    digest = 'registry.invalid/loadtest@sha256:' + '0' * 64\n"
        "    env.enabled, env.published_at, env.build_state = True, utcnow(), 'READY'\n"
        "    env.image_id, env.image_digest, env.event_digest = 'loadtest', digest, digest\n"
        "    env.package_state, env.event_id = 'READY', 'loadtest'\n"
        "    db.session.add(env); db.session.flush()\n"
        "    have = {str(w.user_id) for w in Workspace.query.filter_by(environment_id=env.id)}\n"
        "    db.session.add_all(Workspace(environment_id=env.id, user_id=uuid.UUID(user),\n"
        "        workspace_id=workspace) for user, workspace in workspaces.items()\n"
        "        if user not in have)\n"
        "    db.session.commit()\n"
        "    print(json.dumps({'folder': db.session.get(Task, tid).folder_name,\n"
        "        'event_external_id': event_external_id(None, cid)}))\n"
    )
    return json.loads(ui_seed.run_in_backend(container, script)[-1])


def seed(args: argparse.Namespace) -> None:
    phase = os.environ.get("LOADTEST_PHASE", "deadline")
    if phase not in PHASES:
        raise SystemExit(f"LOADTEST_PHASE must be one of {', '.join(PHASES)}")
    user, key = smoke.read_admin_credentials(args.admin_credentials)
    api = ui_seed.login(args.base, user, key)
    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%d-%H%M%S")
    code, ch = api.send(
        "POST",
        "/api/challenges",
        {
            "title": f"Load test {stamp}",
            "description": "Submit load test (scripts/loadtest).",
            # Not started yet: the times stay movable until the start (window_change_blocked)
            "start_time": ui_seed.iso(dt.timedelta(hours=1)),
            "end_time": ui_seed.iso(dt.timedelta(days=1)),
            "timezone": "Europe/Sofia",
            "max_eval_requests": args.daily_limit,
        },
    )
    if code != 201 or not isinstance(ch, dict):
        raise SystemExit(f"challenge create failed: HTTP {code} {ch}")
    cid = ch["id"]
    code, task = api.create_task(
        cid,
        {
            "title": "Load test file task",
            "evaluation_mode": "file",
            "description": "Run your notebook and submit submission.parquet.",
            "metrics_config": json.dumps({"accuracy": {"weight": 1.0, "higher_is_better": True}}),
            "public_eval_percentage": "50",
        },
        {},
        [
            ("labels.parquet", shared.labels_parquet(), "hidden"),
            ("baseline_submission.parquet", shared.baseline_parquet(), "hidden"),
        ],
    )
    if code != 201 or not isinstance(task, dict):
        raise SystemExit(f"task create failed: HTTP {code} {task}")
    tid = task["id"]
    students = import_students(api, cid, args.students)
    ui_seed.wait_for_baseline(api, tid)
    # Both times in one move, before the start and the publish lock them
    now = dt.datetime.now(dt.UTC).replace(microsecond=0)
    at = now + dt.timedelta(minutes=args.minutes)
    if phase == "start":
        start, deadline = at, at + dt.timedelta(hours=START_PHASE_HOURS)
    else:
        start, deadline = now - dt.timedelta(hours=1), at
    code, data = api.send(
        "PUT",
        f"/api/challenges/{cid}",
        {
            "start_time": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end_time": deadline.strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    )
    if code != 200:
        raise SystemExit(f"time move failed: HTTP {code} {data}")
    # At the start nobody has opened a workspace yet
    opened = students if phase == "deadline" else []
    published = publish_workspaces(args.container, cid, tid, opened)
    upload = False
    if not args.no_emergency_upload:
        code, data = api.send(
            "PUT",
            f"/api/tasks/{tid}/emergency-upload",
            {"enabled": True, "reason": "Load test: emergency upload path"},
        )
        upload = code == 200
        if not upload:
            skip = f"emergency upload not enabled (HTTP {code} {data}); its students skip"
            print(skip, flush=True)  # noqa: T201
    shared.write_private(shared.STUDENTS_FILE, json.dumps(students))
    record = {
        "base": args.base,
        "admin_credentials": str(Path(args.admin_credentials).resolve()),
        "challenge_id": cid,
        "task_id": tid,
        "folder": published["folder"],
        "event_external_id": published["event_external_id"],
        "phase": phase,
        "start": start.isoformat(),
        "start_epoch": start.timestamp(),
        "deadline": deadline.isoformat(),
        "deadline_epoch": deadline.timestamp(),
        "daily_limit": args.daily_limit,
        "students": len(students),
        "emergency_upload": upload,
        "artifact_version": shared.artifact_version(),
        # For collect.py in another shell; the environment's own values win there
        "database_url": os.environ.get("LOADTEST_DATABASE_URL"),
        "broker_url": os.environ.get("LOADTEST_BROKER_URL"),
        "seeded_at": time.time(),
    }
    shared.write_private(shared.SEED_FILE, json.dumps(record, indent=2))
    print(json.dumps(record, indent=2))  # noqa: T201


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("prepare")
    seeding = sub.add_parser("seed")
    seeding.add_argument("--base", default="http://localhost:9080")
    seeding.add_argument("--admin-credentials", default=str(shared.ROOT / "admin_credentials.txt"))
    seeding.add_argument("--students", type=int, default=400)
    seeding.add_argument(
        "--minutes",
        type=float,
        default=10,
        help="until the deadline, or the start with LOADTEST_PHASE=start",
    )
    seeding.add_argument("--daily-limit", type=int, default=10)
    seeding.add_argument("--container", default="lavbench_backend")
    seeding.add_argument("--no-emergency-upload", action="store_true")
    args = parser.parse_args()
    prepare(args) if args.command == "prepare" else seed(args)


if __name__ == "__main__":
    main()
