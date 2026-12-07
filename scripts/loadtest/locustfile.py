"""Locust load test of LavBench's student paths at a contest deadline or start (design section 10).

The seed's phase (LOADTEST_PHASE when seeding) chooses the users. At the deadline, each submitting
Locust user is one seeded student with one planned submit:
  60%  one-click: the signed webhook nanoColab's API sends (Standard Webhooks v1), with the
       API's 10 s limit, its one resend and the fallback to LavBench's button; 10% of all
       students resend the same run after a lost answer, 5% submit a second run whose Parquet
       duplicates the first
  25%  LavBench's button, as FileSubmit.jsx sends it
  15%  the emergency upload, when the seed turned it on (otherwise these students skip)
A student pressing the button or uploading presses again after a busy or failed answer.
Task pages (one per student) keep the competition's live stream open and refetch on each
update, as useSSEInvalidation does; every fifth one is a leaderboard page instead.

Submit times follow the deadline shape: LOADTEST_SCALE x 2,000 submits, 10% spread over the four
minutes before the last minute, 80% in the last minute with rising density and 10% in its last
second (200 at full scale), all ending 10 s before the deadline.

At the start, LOADTEST_SCALE x 2,000 students log in over the first minute, land on the
competition, open the task and press "Open workspace" (POST .../environment/launch), then keep
the task page open. Every login, launch, submit, refetch and stream event is written to
requests-<pid>.jsonl in the run folder for collect.py.

  LOADTEST_RUN=<name> locust -f scripts/loadtest/locustfile.py --headless --host <base>
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import gevent
import requests
import shared
from locust import HttpUser, LoadTestShape, between, events, task
from locust.clients import HttpSession
from locust.exception import StopUser

sys.path.insert(0, str(shared.ROOT / "backend"))
from utils.webhook_signature import signature

SEED: dict[str, Any] = json.loads(shared.SEED_FILE.read_text(encoding="utf-8"))
STUDENTS: list[dict[str, str]] = json.loads(shared.STUDENTS_FILE.read_text(encoding="utf-8"))
SECRET = shared.WEBHOOK_SECRET_FILE.read_text(encoding="utf-8").strip()
PHASE = SEED["phase"]

SCALE = float(os.environ.get("LOADTEST_SCALE", "0.2"))
# Several Locust processes each take every n-th student
PROCESSES = int(os.environ.get("LOADTEST_PROCESSES", "1"))
FAKE_URL = os.environ.get("LOADTEST_FAKE_URL", "http://127.0.0.1:8099")
# Task pages and leaderboards stay open this long after the deadline, while scoring runs
TAIL_SECONDS = float(os.environ.get("LOADTEST_TAIL_SECONDS", "600"))
SPAWN_RATE = float(os.environ.get("LOADTEST_SPAWN_RATE", "10"))

DEADLINE = float(SEED["deadline_epoch"])
WINDOW_END = DEADLINE - 10
WINDOW_START = WINDOW_END - 60
LEAD_SECONDS = 240
STOP_AT = shared.anchor(SEED) + TAIL_SECONDS
SUBMITTERS = min(len(STUDENTS), round(2000 * SCALE))
PAGES = len(STUDENTS)
# The start phase: every student logs in over the first minute
STARTERS = SUBMITTERS
LOGIN_SECONDS = 60

# The nanoColab side of the one-click call (contract 2.3.1, sections 4 and 6)
API_TIMEOUT = 10.0
MAX_RESEND_PAUSE = 10.0
RESEND_PAUSE = 5.0
FALLBACK_DELAY = (5.0, 15.0)
# A student presses again after a busy or failed answer, once the page allows it
PRESS_TRIES = 3
REACTION = (2.0, 6.0)
# Seconds from landing on the task to pressing "Open workspace"
READ_TASK = (2.0, 20.0)
# A page refetches about 2 s after a signal; a leaderboard spreads it over 10 s
PAGE_REFETCH = (1.4, 2.6)
BOARD_REFETCH = (0.0, 10.0)


@dataclass(frozen=True)
class Plan:
    student: dict[str, str]
    path: str
    at: float
    resend: bool = False
    duplicate: bool = False


def _unit(text: str) -> float:
    """A stable number in [0, 1) for a student and a purpose."""
    return int(hashlib.sha256(text.encode()).hexdigest()[:8], 16) / 2**32


def submit_times(count: int) -> list[float]:
    """The deadline shape: a lead-in, a last minute of rising density and a one-second spike."""
    rng = random.Random(20261207)  # noqa: S311
    spike, lead = round(count * 0.10), round(count * 0.10)
    times = [WINDOW_END - 1 + rng.random() for _ in range(spike)]
    times += [WINDOW_START - LEAD_SECONDS * (1 - rng.random() ** 0.5) for _ in range(lead)]
    # The rising part ends a second early, so the last second holds the spike alone
    times += [WINDOW_START + 59 * rng.random() ** 0.5 for _ in range(count - spike - lead)]
    rng.shuffle(times)
    return times


def starts() -> list[tuple[dict[str, str], float]]:
    """The start shape: each student's login, spread evenly over the first minute."""
    rng = random.Random(20261207)  # noqa: S311
    at = shared.anchor(SEED)
    return [(student, at + LOGIN_SECONDS * rng.random()) for student in STUDENTS[:STARTERS]]


def plans() -> list[Plan]:
    """One plan per submitting student: 12 in 20 one-click, 5 button and 3 upload."""
    out = []
    for index, (student, at) in enumerate(
        zip(STUDENTS[:SUBMITTERS], submit_times(SUBMITTERS), strict=True)
    ):
        slot = index % 20
        path = "oneclick" if slot < 12 else "button" if slot < 17 else "upload"
        if path == "upload" and not SEED["emergency_upload"]:
            path = "skipped"
        # 10% and 5% of all students, all of them on the one-click path
        resend = path == "oneclick" and _unit(f"{student['id']}:resend") < 0.10 / 0.60
        duplicate = path == "oneclick" and _unit(f"{student['id']}:duplicate") < 0.05 / 0.60
        out.append(Plan(student, path, at, resend, duplicate))
    return out


class _Pool:
    """Hands each Locust user of this process the next student of its share."""

    def __init__(self) -> None:
        self.plans: Iterator[Plan] = iter(())
        self.pages: Iterator[tuple[int, dict[str, str]]] = iter(())
        self.starts: Iterator[tuple[dict[str, str], float]] = iter(())

    def start(self, process: int) -> None:
        self.plans = iter(plans()[process::PROCESSES])
        self.pages = iter(list(enumerate(STUDENTS))[process::PROCESSES])
        self.starts = iter(starts()[process::PROCESSES])


POOL = _Pool()
_log = None


def record(kind: str, **fields: Any) -> None:
    """One line per event in this process's log; collect.py reads them all."""
    global _log
    if _log is None:
        _log = open(shared.run_dir() / f"requests-{os.getpid()}.jsonl", "a", encoding="utf-8")  # noqa: SIM115
    _log.write(json.dumps({"kind": kind, **fields}) + "\n")
    _log.flush()


def _answer(response: requests.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def retryable(status: int) -> bool:
    """A busy or failed answer, which a student meets by pressing again."""
    return status in (0, 429) or status >= 500


def send(
    client: HttpSession,
    event: str,
    kind: str,
    user: str,
    path: str,
    run_id: str | None = None,
    **kwargs: Any,
) -> tuple[int, int | None]:
    """POST, log the answer, and return its status (0 for no answer) and Retry-After."""
    sent = time.time()
    with client.post(path, name=kind, catch_response=True, **kwargs) as response:
        body = _answer(response)
        status = response.status_code or 0
        retry = response.headers.get("Retry-After", "")
        retry_after = int(retry) if retry.isdigit() else None
        record(
            event,
            path=kind,
            user=user,
            run_id=run_id,
            t=sent,
            ms=round((time.time() - sent) * 1000),
            status=status,
            code=body.get("code"),
            retry_after=retry_after,
            submission_id=body.get("submission_id"),
            sub_status=body.get("status"),
            runs_left=body.get("runs_left"),
        )
        if status in (200, 202):
            response.success()
        else:
            response.failure(f"{status} {body.get('code')}")
    return status, retry_after


def press(client: HttpSession, event: str, kind: str, user: str, path: str, **kwargs: Any) -> int:
    """A student's press of a button, pressed again after a busy or failed answer."""
    name = kind
    for _ in range(PRESS_TRIES - 1):
        status, retry_after = send(client, event, name, user, path, **kwargs)
        if not retryable(status):
            return status
        # The page keeps the button off until Retry-After; then the student notices
        gevent.sleep((retry_after or 0) + random.uniform(*REACTION))  # noqa: S311
        name = f"{kind}_retry"
    return send(client, event, name, user, path, **kwargs)[0]


def get(client: HttpSession, url: str, name: str) -> None:
    sent = time.time()
    response = client.get(url, name=name, timeout=30)
    record(name, t=sent, ms=round((time.time() - sent) * 1000), status=response.status_code)


def login(client: HttpSession, student: dict[str, str]) -> str:
    """Log a student in as the frontend does; the CSRF token for their posts, "" on failure."""
    client.get("/api/auth/csrf-token", name="csrf")
    credentials = {"username": student["user"], "password": student["password"]}
    if press(client, "login", "login", student["id"], "/api/auth/login", json=credentials) != 200:
        return ""
    return str(_answer(client.get("/api/auth/csrf-token", name="csrf")).get("csrf_token", ""))


@events.init.add_listener
def _init(environment: Any, **_: Any) -> None:
    POOL.start(getattr(environment.runner, "worker_index", 0) or 0)
    try:
        state = requests.get(f"{FAKE_URL}/_control", timeout=5).json()
    except (requests.RequestException, ValueError):
        print(f"fake nanoColab not reachable at {FAKE_URL}; not checked", flush=True)  # noqa: T201
        return
    if state.get("artifact_version") != shared.artifact_version():
        # Every fetch would be refused as files_changed: stop before the run
        raise SystemExit("the fake nanoColab builds other Parquet bytes (pyarrow versions differ)")


class Student(HttpUser):
    """A student with one planned submit at their time in the deadline shape."""

    abstract = PHASE != "deadline"
    host = SEED["base"]
    # Totals across every Locust process; Locust splits them between its workers
    fixed_count = SUBMITTERS
    wait_time = between(30, 60)

    def on_start(self) -> None:
        self.plan = next(POOL.plans, None)
        self.csrf = ""
        # The nanoColab server calls LavBench without the student's cookies
        self.nanocolab = HttpSession(self.host, self.environment.events.request, self)
        # Button and upload students have LavBench open; one-click ones log in only to fall back
        if self.plan is not None and self.plan.path in ("button", "upload"):
            self.csrf = login(self.client, self.plan.student)

    @task
    def submit(self) -> None:
        plan, self.plan = self.plan, None
        if plan is None:
            return
        if plan.path == "skipped":
            record("skipped", user=plan.student["id"], path="upload")
            return
        gevent.sleep(max(0.0, plan.at - time.time()))
        if plan.at < time.time() - 1:
            record("late_start", user=plan.student["id"], behind=time.time() - plan.at)
        if plan.path == "button":
            self.button(plan.student, "button")
        elif plan.path == "upload":
            self.upload(plan.student)
        else:
            self.one_click_flow(plan)

    # ── One-click: what nanoColab's API sends after Run and submit ──

    def one_click_flow(self, plan: Plan) -> None:
        user, folder = plan.student["id"], SEED["folder"]
        run = shared.run(user, folder, shared.latest_run_id(user, folder))
        if not self.jupyter_submit(plan.student, run, "oneclick"):
            return
        if plan.resend:
            # The answer was lost on the way back: the add-on sends the same run again
            gevent.sleep(random.uniform(1, 5))  # noqa: S311
            self.webhook(plan.student, run, "oneclick_resend")
        if plan.duplicate:
            gevent.sleep(min(15.0, max(0.0, WINDOW_END - time.time())))
            again = shared.run(user, folder, shared.run_id(user, folder, 1, same_parquet_as=0))
            self.jupyter_submit(plan.student, again, "oneclick_duplicate")

    def jupyter_submit(self, student: dict[str, str], run: shared.Run, kind: str) -> bool:
        """One submit as JupyterLab sees it: the call, one resend, then the fallback."""
        started = time.time()
        status, retry_after = self.webhook(student, run, kind)
        resend = status in (0, 401) or status >= 500 or status == 429
        if resend and (retry_after or 0) <= MAX_RESEND_PAUSE:
            # The add-on's pause: random from Retry-After (at least 5 s) to 10 s
            low = max(retry_after or 0, RESEND_PAUSE)
            gevent.sleep(random.uniform(low, MAX_RESEND_PAUSE))  # noqa: S311
            status, _ = self.webhook(student, run, f"{kind}_retry")
        accepted = status in (200, 202)
        record(
            "jupyter_submitted" if accepted else "jupyter_refused",
            user=student["id"],
            run_id=run.run_id,
            via=kind,
            ms=round((time.time() - started) * 1000),
            status=status,
        )
        if accepted or status in (400, 403, 404, 409, 410, 413, 422):
            return accepted
        # "Prepared. Submit in LavBench.": the student opens LavBench and presses the button
        gevent.sleep(random.uniform(*FALLBACK_DELAY))  # noqa: S311
        if not self.csrf:
            self.csrf = login(self.client, student)
        return self.button(student, f"{kind}_fallback_button")

    def webhook(
        self, student: dict[str, str], run: shared.Run, kind: str
    ) -> tuple[int, int | None]:
        body = json.dumps(
            {
                "event_external_id": SEED["event_external_id"],
                "external_user_id": student["id"],
                "workspace_id": shared.workspace_id(student["id"]),
                "folder": SEED["folder"],
                "run_id": run.run_id,
                **run.commitment(),
            },
            separators=(",", ":"),
        ).encode()
        msg_id, stamp = f"msg_{run.run_id}", str(int(time.time()))
        headers = {
            "Content-Type": "application/json",
            "webhook-id": msg_id,
            "webhook-timestamp": stamp,
            "webhook-signature": signature(SECRET, msg_id, stamp, body),
        }
        return send(
            self.nanocolab,
            "submit",
            kind,
            student["id"],
            "/api/nanocolab/workspace-submissions",
            run_id=run.run_id,
            data=body,
            headers=headers,
            timeout=API_TIMEOUT,
        )

    # ── LavBench's own pages ──

    def button(self, student: dict[str, str], kind: str) -> bool:
        status = press(
            self.client,
            "submit",
            kind,
            student["id"],
            f"/api/tasks/{SEED['task_id']}/submit-workspace",
            json={},
            headers={"X-CSRF-Token": self.csrf},
            timeout=30,
        )
        return status in (200, 202)

    def upload(self, student: dict[str, str]) -> None:
        user, folder = student["id"], SEED["folder"]
        run = shared.run(user, folder, shared.latest_run_id(user, folder))
        press(
            self.client,
            "submit",
            "upload",
            user,
            f"/api/tasks/{SEED['task_id']}/submit-file",
            files={
                "submission": (shared.SUBMISSION_PARQUET, run.parquet, "application/octet-stream"),
                "notebook": (shared.SOLUTION_NOTEBOOK, run.notebook, "application/x-ipynb+json"),
            },
            headers={"X-CSRF-Token": self.csrf},
            timeout=60,
        )


class TaskPage(HttpUser):
    """An open task page (or leaderboard) that refetches when its live stream signals."""

    abstract = PHASE != "deadline"
    host = SEED["base"]
    fixed_count = PAGES
    # EventSource reconnects a closed stream after a few seconds
    wait_time = between(1, 3)

    def on_start(self) -> None:
        picked = next(POOL.pages, None)
        if picked is None:
            raise StopUser
        index, self.student = picked
        self.board = index % 5 == 0
        login(self.client, self.student)
        self.refetch()

    def refetch(self) -> None:
        cid, tid = SEED["challenge_id"], SEED["task_id"]
        gets = (
            [(f"/api/challenges/{cid}/leaderboard?page=1", "leaderboard_get")]
            if self.board
            else [
                (f"/api/tasks/{tid}/environment", "page_environment_get"),
                (f"/api/tasks/{tid}/submissions?page=1&per_page=10", "page_submissions_get"),
            ]
        )
        for url, name in gets:
            get(self.client, url, name)

    @task
    def keep_open(self) -> None:
        if time.time() > STOP_AT:
            gevent.sleep(30)
            return
        cid = SEED["challenge_id"]
        kind = "leaderboard" if self.board else "environment"
        url = f"/api/challenges/{cid}/{kind}/live"
        pending: gevent.Greenlet | None = None
        name = f"sse_{kind}"
        try:
            with self.client.get(
                url, name=name, stream=True, timeout=(10, 60), catch_response=True
            ) as stream:
                if stream.status_code != 200:
                    stream.failure(f"{stream.status_code}")
                    record("sse_refused", user=self.student["id"], status=stream.status_code)
                    return
                stream.success()
                for line in stream.iter_lines():
                    if time.time() > STOP_AT:
                        break
                    if not line.startswith(b"data:"):
                        continue
                    payload = json.loads(line[5:] or b"{}")
                    if payload.get("event") == "evicted":
                        record("sse_evicted", user=self.student["id"], t=time.time())
                        break
                    if payload.get("event") == "update" and (pending is None or pending.dead):
                        delay = random.uniform(*(BOARD_REFETCH if self.board else PAGE_REFETCH))  # noqa: S311
                        pending = gevent.spawn_later(delay, self.refetch)
        except (requests.RequestException, ValueError) as exc:
            record("sse_error", user=self.student["id"], t=time.time(), error=type(exc).__name__)
        record("sse_closed", user=self.student["id"], t=time.time(), stream=kind)


class Starter(TaskPage):
    """A student at the start: logs in, opens the task and its workspace, keeps the page open."""

    abstract = PHASE != "start"
    fixed_count = STARTERS

    def on_start(self) -> None:
        picked = next(POOL.starts, None)
        if picked is None:
            raise StopUser
        self.student, at = picked
        self.board = False
        gevent.sleep(max(0.0, at - time.time()))
        if at < time.time() - 1:
            record("late_start", user=self.student["id"], behind=time.time() - at)
        csrf = login(self.client, self.student)
        if not csrf:
            return
        # What the app loads after the login, then the task page
        cid, tid = SEED["challenge_id"], SEED["task_id"]
        get(self.client, "/api/auth/me", "start_me_get")
        get(self.client, "/api/challenges", "start_challenges_get")
        get(self.client, f"/api/challenges/{cid}/my-status", "start_my_status_get")
        get(self.client, "/api/status", "start_status_get")
        self.refetch()
        gevent.sleep(random.uniform(*READ_TASK))  # noqa: S311
        press(
            self.client,
            "launch",
            "launch",
            self.student["id"],
            f"/api/tasks/{tid}/environment/launch",
            headers={"X-CSRF-Token": csrf},
            timeout=30,
        )


class PhaseShape(LoadTestShape):
    """Start every user early and keep them until the tail after the deadline or the start."""

    def tick(self) -> tuple[int, float] | None:
        if time.time() > STOP_AT:
            return None
        return (STARTERS if PHASE == "start" else SUBMITTERS + PAGES), SPAWN_RATE
