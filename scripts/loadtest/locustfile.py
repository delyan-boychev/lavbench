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
update, as useSSEInvalidation does; every fifth one is a leaderboard page instead. A closed or
refused stream reconnects, and polls meanwhile, as useSSE and useSSEInvalidation do.

Submit times follow the deadline shape: LOADTEST_SCALE x 2,000 submits, 10% spread over the four
minutes before the last minute, 80% in the last minute with rising density and 10% in its last
second (200 at full scale), all ending 10 s before the deadline.

At the start, LOADTEST_SCALE x 2,000 students log in over the first minute, land on the
competition, open the task and press "Open workspace" (POST .../environment/launch), then keep
the task page open. Every login, launch, submit, refetch and stream event is written to
requests-<pid>.jsonl in the run folder for collect.py, and each process's share of the plan to
plan-<process>.json.

Several processes are independent headless Locust runs, each with LOADTEST_PROCESS (0 to n-1) and
LOADTEST_PROCESSES (n): process i takes every n-th student and page, so each runs exactly once.
Locust's own --processes and --master/--worker are refused, since its dispatcher would not hand
each process the share its users take from the plan.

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
from locust import HttpUser, LoadTestShape, constant, events, task
from locust.clients import HttpSession
from locust.exception import StopUser
from locust.runners import MasterRunner, WorkerRunner

sys.path.insert(0, str(shared.ROOT / "backend"))
from utils.webhook_signature import signature

SEED: dict[str, Any] = json.loads(shared.SEED_FILE.read_text(encoding="utf-8"))
STUDENTS: list[dict[str, str]] = json.loads(shared.STUDENTS_FILE.read_text(encoding="utf-8"))
SECRET = shared.WEBHOOK_SECRET_FILE.read_text(encoding="utf-8").strip()
PHASE = SEED["phase"]

SCALE = float(os.environ.get("LOADTEST_SCALE", "0.2"))
# Independent Locust processes: this one is PROCESS of PROCESSES and takes every n-th student
PROCESSES = int(os.environ.get("LOADTEST_PROCESSES", "1"))
PROCESS = int(os.environ.get("LOADTEST_PROCESS", "0"))
if not 0 <= PROCESS < PROCESSES:
    raise SystemExit("LOADTEST_PROCESS must be 0 to LOADTEST_PROCESSES - 1")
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
# As useSSE and useSSEInvalidation do: the browser reconnects a dropped stream after the server's
# retry (SSE_RETRY_MS 5 s); a refused one backs off 1 s doubling to 30 s for 8 tries, then the
# page waits 60 s before trying again; it polls every 15 s while not connected
STREAM_RETRY = 5.0
BACKOFF_BASE, BACKOFF_MAX, BACKOFF_TRIES = 1.0, 30.0, 8
GIVE_UP_WAIT = 60.0
POLL_SECONDS = 15.0
JITTER = 0.3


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


# This process's share; each Locust user takes the next item of its class's share
MY_PLANS = plans()[PROCESS::PROCESSES] if PHASE == "deadline" else []
MY_PAGES = list(enumerate(STUDENTS))[PROCESS::PROCESSES] if PHASE == "deadline" else []
MY_STARTS = starts()[PROCESS::PROCESSES] if PHASE == "start" else []
NEXT_PLAN: Iterator[Plan] = iter(MY_PLANS)
NEXT_PAGE: Iterator[tuple[int, dict[str, str]]] = iter(MY_PAGES)
NEXT_START: Iterator[tuple[dict[str, str], float]] = iter(MY_STARTS)
_log = None


def write_plan() -> None:
    """This process's share of the plan, which collect.py holds against what was sent."""
    if PHASE == "start":
        planned = [{"user": s["id"], "path": "launch", "at": at} for s, at in MY_STARTS]
        pages = [s["id"] for s, _ in MY_STARTS]
    else:
        planned = [{"user": p.student["id"], "path": p.path, "at": p.at} for p in MY_PLANS]
        pages = [s["id"] for _, s in MY_PAGES]
    record = {"process": PROCESS, "processes": PROCESSES, "planned": planned, "pages": pages}
    shared.write_private(shared.run_dir() / f"plan-{PROCESS}.json", json.dumps(record))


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


def get(client: HttpSession, url: str, name: str, user: str) -> None:
    sent = time.time()
    response = client.get(url, name=name, timeout=30)
    ms = round((time.time() - sent) * 1000)
    record(name, user=user, t=sent, ms=ms, status=response.status_code)


def jittered(seconds: float) -> float:
    """Plus or minus 30%, as the frontend's withJitter."""
    return seconds * random.uniform(1 - JITTER, 1 + JITTER)  # noqa: S311


def login(client: HttpSession, student: dict[str, str]) -> str:
    """Log a student in as the frontend does; the CSRF token for their posts, "" on failure."""
    client.get("/api/auth/csrf-token", name="csrf")
    credentials = {"username": student["user"], "password": student["password"]}
    if press(client, "login", "login", student["id"], "/api/auth/login", json=credentials) != 200:
        return ""
    return str(_answer(client.get("/api/auth/csrf-token", name="csrf")).get("csrf_token", ""))


@events.init.add_listener
def _init(environment: Any, **_: Any) -> None:
    if isinstance(environment.runner, MasterRunner | WorkerRunner):
        raise SystemExit("start independent processes with LOADTEST_PROCESS (README.md)")
    write_plan()
    try:
        state = requests.get(f"{FAKE_URL}/_control", timeout=5).json()
    except (requests.RequestException, ValueError):
        print(f"fake nanoColab not reachable at {FAKE_URL}; not checked", flush=True)  # noqa: T201
        return
    if state.get("artifact_version") != shared.artifact_version():
        # Every fetch would be refused as files_changed: stop before the run
        raise SystemExit("the fake nanoColab builds other Parquet bytes (pyarrow versions differ)")


@events.quitting.add_listener
def _quitting(environment: Any, **_: Any) -> None:
    # Locust warns once when this process's CPU passed 90%: its timings are then not the stack's
    record(
        "process_done",
        process=PROCESS,
        t=time.time(),
        cpu_warning=bool(getattr(environment.runner, "cpu_warning_emitted", False)),
    )


class Student(HttpUser):
    """A student with one planned submit at their time in the deadline shape."""

    abstract = not MY_PLANS
    host = SEED["base"]
    fixed_count = len(MY_PLANS)
    wait_time = constant(60)

    def on_start(self) -> None:
        self.plan = next(NEXT_PLAN, None)
        self.csrf = ""
        # The nanoColab server calls LavBench without the student's cookies
        self.nanocolab = HttpSession(self.host, self.environment.events.request, self)
        if self.plan is None:
            return
        user, folder = self.plan.student["id"], SEED["folder"]
        # Built now, so the burst spends no generator CPU on Parquet bytes
        self.prepared = shared.run(user, folder, shared.latest_run_id(user, folder))
        second = shared.run_id(user, folder, 1, same_parquet_as=0)
        self.second = shared.run(user, folder, second) if self.plan.duplicate else self.prepared
        # Button and upload students have LavBench open; one-click ones log in only to fall back
        if self.plan.path in ("button", "upload"):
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
        if not self.jupyter_submit(plan.student, self.prepared, "oneclick"):
            return
        if plan.resend:
            # The answer was lost on the way back: the add-on sends the same run again
            gevent.sleep(random.uniform(1, 5))  # noqa: S311
            self.webhook(plan.student, self.prepared, "oneclick_resend")
        if plan.duplicate:
            gevent.sleep(min(15.0, max(0.0, WINDOW_END - time.time())))
            self.jupyter_submit(plan.student, self.second, "oneclick_duplicate")

    def jupyter_submit(self, student: dict[str, str], run: shared.Run, kind: str) -> bool:
        """One submit as JupyterLab sees it: the call, one resend, then the fallback."""
        started = time.time()
        status, retry_after = self.webhook(student, run, kind)
        if (retryable(status) or status == 401) and (retry_after or 0) <= MAX_RESEND_PAUSE:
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
        if status in (200, 202):
            self.submitted(student["id"])
        return status in (200, 202)

    def upload(self, student: dict[str, str]) -> None:
        status = press(
            self.client,
            "submit",
            "upload",
            student["id"],
            f"/api/tasks/{SEED['task_id']}/submit-file",
            files={
                "submission": (
                    shared.SUBMISSION_PARQUET,
                    self.prepared.parquet,
                    "application/octet-stream",
                ),
                "notebook": (
                    shared.SOLUTION_NOTEBOOK,
                    self.prepared.notebook,
                    "application/x-ipynb+json",
                ),
            },
            headers={"X-CSRF-Token": self.csrf},
            timeout=60,
        )
        if status in (200, 202):
            self.submitted(student["id"])

    def submitted(self, user: str) -> None:
        """useSubmitted: the lists and runs left refetch, then My submissions opens."""
        cid, tid = SEED["challenge_id"], SEED["task_id"]
        submissions = f"/api/tasks/{tid}/submissions?page=1&per_page=10"
        get(self.client, submissions, "submitted_submissions_get", user)
        get(self.client, f"/api/challenges/{cid}/my-status", "submitted_my_status_get", user)


class TaskPage(HttpUser):
    """An open task page (or leaderboard) that refetches when its live stream signals."""

    abstract = not MY_PAGES
    host = SEED["base"]
    fixed_count = len(MY_PAGES)
    wait_time = constant(30)

    def on_start(self) -> None:
        picked = next(NEXT_PAGE, None)
        if picked is None:
            raise StopUser
        index, student = picked
        self.open_page(student, board=index % 5 == 0)
        if not login(self.client, student):
            raise StopUser
        self.refetch()

    def open_page(self, student: dict[str, str], board: bool) -> None:
        self.student, self.board = student, board
        self.pending: gevent.Greenlet | None = None
        self.opened = False
        record("page_start", user=student["id"], t=time.time())

    def refetch(self) -> None:
        cid, tid, user = SEED["challenge_id"], SEED["task_id"], self.student["id"]
        gets = (
            [(f"/api/challenges/{cid}/leaderboard?page=1", "leaderboard_get")]
            if self.board
            else [
                (f"/api/tasks/{tid}/environment", "page_environment_get"),
                (f"/api/tasks/{tid}/submissions?page=1&per_page=10", "page_submissions_get"),
            ]
        )
        for url, name in gets:
            get(self.client, url, name, user)

    def schedule_refetch(self) -> None:
        """A burst of signals collapses into one refetch about 2 s (a leaderboard 0-10 s) later."""
        if self.pending is None or self.pending.dead:
            delay = random.uniform(*(BOARD_REFETCH if self.board else PAGE_REFETCH))  # noqa: S311
            self.pending = gevent.spawn_later(delay, self.refetch)

    @task
    def keep_open(self) -> None:
        """The live stream until the tail ends, reconnected and polled for as the page does."""
        fails, down_since = 0, time.time()
        while time.time() < STOP_AT:
            outcome = self.stream()
            if outcome in ("dropped", "evicted"):
                fails, down_since = 0, time.time()
            if outcome == "evicted":
                # The frontend ends an evicted stream for good; the page polls from then on
                self.wait_down(STOP_AT, down_since)
                return
            if outcome in ("dropped", "failed"):
                pause = jittered(STREAM_RETRY)
            elif fails < BACKOFF_TRIES:
                pause = jittered(min(BACKOFF_BASE * 2**fails, BACKOFF_MAX))
                fails += 1
            else:
                fails, pause = 0, jittered(GIVE_UP_WAIT)
            self.wait_down(min(STOP_AT, time.time() + pause), down_since)

    def wait_down(self, until: float, down_since: float) -> None:
        """Wait while the stream is not connected; the page's queries poll every 15 s."""
        missed = int((time.time() - down_since) // POLL_SECONDS)
        poll_at = down_since + POLL_SECONDS * (missed + 1)
        while poll_at < until:
            gevent.sleep(max(0.0, poll_at - time.time()))
            self.refetch()
            poll_at += POLL_SECONDS
        gevent.sleep(max(0.0, until - time.time()))

    def stream(self) -> str:
        """One EventSource connection: "dropped" once it was open, "refused" for a non-200
        answer (a fatal close), "failed" without an answer, "evicted" when the server ends it."""
        kind = "leaderboard" if self.board else "environment"
        url = f"/api/challenges/{SEED['challenge_id']}/{kind}/live"
        user, opened = self.student["id"], False
        try:
            with self.client.get(
                url, name=f"sse_{kind}", stream=True, timeout=(10, 60), catch_response=True
            ) as stream:
                if stream.status_code != 200:
                    stream.failure(f"{stream.status_code}")
                    record("sse_refused", user=user, t=time.time(), status=stream.status_code)
                    return "refused" if stream.status_code else "failed"
                stream.success()
                opened = True
                # Updates published while the stream was down were missed
                if self.opened:
                    self.schedule_refetch()
                self.opened = True
                for line in stream.iter_lines():
                    if time.time() > STOP_AT:
                        break
                    if not line.startswith(b"data:"):
                        continue
                    event = json.loads(line[5:] or b"{}").get("event")
                    if event == "evicted":
                        record("sse_evicted", user=user, t=time.time())
                        return "evicted"
                    if event == "update":
                        self.schedule_refetch()
        except (requests.RequestException, ValueError) as exc:
            record("sse_error", user=user, t=time.time(), error=type(exc).__name__)
            return "dropped" if opened else "failed"
        record("sse_closed", user=user, t=time.time(), stream=kind)
        return "dropped"


class Starter(TaskPage):
    """A student at the start: logs in, opens the task and its workspace, keeps the page open."""

    abstract = not MY_STARTS
    fixed_count = len(MY_STARTS)

    def on_start(self) -> None:
        picked = next(NEXT_START, None)
        if picked is None:
            raise StopUser
        student, at = picked
        gevent.sleep(max(0.0, at - time.time()))
        if at < time.time() - 1:
            record("late_start", user=student["id"], behind=time.time() - at)
        self.open_page(student, board=False)
        csrf = login(self.client, student)
        if not csrf:
            raise StopUser
        # What the app loads after the login, then the task page
        cid, tid, user = SEED["challenge_id"], SEED["task_id"], student["id"]
        get(self.client, "/api/auth/me", "start_me_get", user)
        get(self.client, "/api/challenges", "start_challenges_get", user)
        get(self.client, f"/api/challenges/{cid}/my-status", "start_my_status_get", user)
        get(self.client, "/api/status", "start_status_get", user)
        self.refetch()
        gevent.sleep(random.uniform(*READ_TASK))  # noqa: S311
        press(
            self.client,
            "launch",
            "launch",
            user,
            f"/api/tasks/{tid}/environment/launch",
            headers={"X-CSRF-Token": csrf},
            timeout=30,
        )


class PhaseShape(LoadTestShape):
    """Start this process's users early and keep them until the tail after the phase moment."""

    def tick(self) -> tuple[int, float] | None:
        if time.time() > STOP_AT:
            return None
        return len(MY_PLANS) + len(MY_PAGES) + len(MY_STARTS), SPAWN_RATE
