#!/usr/bin/env python3
"""Screenshot every LavBench page and scenario per role, viewport, language and theme.

Runs inside the official Playwright image (see run.sh), against a stack seeded by seed.py:

    python capture.py PHASE          # main, live, actions, frozen, grace, archived,
                                     # after-grace, ended, final
    python capture.py only:KEY,KEY   # re-capture single scenarios ("role--name")

Every screenshot records console and page errors, horizontal overflow and whether each
scripted step worked; axe-core runs per scenario on desktop in English, in both themes.
Writes /out/shots, /out/sheets (one contact sheet per scenario), /out/report.json and
/out/index.html. Scenario tuples are (role, name, path, steps, options); see README.md.

Screenshots run in UI_CHECK_WORKERS parallel browsers (default 6). Scenarios that change
data run once, one at a time and in order, after the others of their phase.
"""

from __future__ import annotations

import html
import json
import os
import queue
import re
import sys
import threading
import time
from pathlib import Path

from PIL import Image, ImageDraw
from playwright.sync_api import sync_playwright

TOOL = Path(__file__).resolve().parent
OUT = Path("/out")
SHOTS = OUT / "shots"
SHEETS = OUT / "sheets"
PARTS = OUT / "parts"
SEED = json.loads((OUT / "seed.json").read_text())
LOCALES = {
    lang: json.loads((Path("/locales") / lang / "translation.json").read_text())
    for lang in ("en", "bg")
}
BASE = SEED["base"]
C = f"/challenges/{SEED['cid']}"
E = f"/challenges/{SEED['empty_cid']}"

# Screenshots at twice the CSS pixels, so small text and borders stay legible when reviewed
PIXEL_RATIO = 2
VIEWPORTS = {
    "desktop": {"width": 1280, "height": 860},
    "tablet": {"width": 820, "height": 1180},
    "phone": {"width": 390, "height": 844},
}
LANGS = ["en", "bg"]
THEMES = ["dark", "light"]
ALL = [f"{v}-{lang}-{theme}" for v in VIEWPORTS for lang in LANGS for theme in THEMES]
# Scenarios that change data run once; the time-boxed grace window gets four variants
ONE = ["desktop-en-dark"]
QUICK = ["desktop-en-dark", "desktop-bg-light", "phone-en-light", "phone-bg-dark"]
PHONE = [v for v in ALL if v.startswith("phone")]
WORKERS = max(1, int(os.environ.get("UI_CHECK_WORKERS", "6")))
# After the network goes quiet, give transitions and late renders this long to finish
SETTLE_MS = 400

ADMIN_TABS = [
    ("competition-mgmt", "admin.manage_competitions"),
    ("challenge-config", "admin.create_competition"),
    ("competitor-reg", "admin.competitor_registrations"),
    ("backups", "admin.database_backup"),
    ("user-management", "admin.user_management"),
    ("audit-logs", "admin.audit_logs"),
    ("system-status", "admin.system_status"),
    ("submission-queue", "admin.submission_queue.title"),
]
JURY_TABS = {"competition-mgmt", "competitor-reg", "system-status", "submission-queue"}
TASK_TABS = ["general", "evaluation", "sandbox", "environment", "files"]
MGMT = ("button", "admin.manage_competitions")
REG = ("button", "admin.competitor_registrations")
# On the general leaderboard, manual points sit in a row's details
EXPAND_ROW = ("title", "leaderboard.toggle_details_tooltip")
STAGE_FINALIZE = ("button", "admin.stages.finalize")
CHALLENGE_FINALIZE = ("button_last", "admin.finalize_short")
# Environment screens sit low on long pages, so their shots show only the element
WORKSPACES_VIEW = {"element": "[data-testid=workspaces-panel]"}
WORKSPACE_SETTINGS = {"element": "[data-testid=workspace-settings]"}
STAGE_FORM = {"element": "[data-testid=stage-form]"}
WORKSPACE_CARD = {"element": "[data-testid=workspace-card]"}
FILE_SUBMIT = {"element": "[data-testid=file-submit]"}
DIALOG = {"element": "[role=dialog]"}
HF_SECTION = {"element": "[data-testid=hf-data]"}
HF_FOLDERS = {"element": "[data-testid=task-hf-folders]"}
HEADER = {"element": "header"}
NOTEBOOK_SUBMIT = {"element": "[data-testid=notebook-submit]"}
SUBMIT_CLOSED = {"element": "[data-testid=submit-closed]"}
# What the window shows after the steps, to check where a click scrolled to
VIEWPORT = {"element": "viewport"}
_notes: set[str] = set()
# Every competition answer: the admin list, a competition and the competitor views
CHALLENGES_API = r"/api/challenges(\?.*)?$|/api/challenges/[0-9a-f-]{36}(\?.*)?$"
ENVIRONMENTS_API = r"/api/challenges/[0-9a-f-]{36}/environments$"
# Unpublished builds in the states a seeded stack never holds for long
BUILDS = [
    {"state": "BUILDING", "error_code": None, "error": None, "digest": None},
    {
        "state": "FAILED",
        "error_code": "TEST_FAILED",
        "error": "import pyarrow failed: libarrow.so.2200: cannot open shared object file",
        "digest": None,
    },
    {"state": "WAITING", "error_code": None, "error": None, "digest": None},
]


def challenge_dicts(body: object):
    """Every competition in a JSON answer, wherever it is nested."""
    if isinstance(body, dict):
        if "notebook_runs_available" in body:
            yield body
        for value in body.values():
            yield from challenge_dicts(value)
    elif isinstance(body, list):
        for value in body:
            yield from challenge_dicts(value)


def session_ends_in(body: dict, seconds: int) -> None:
    """The session's end moves close, as if the login were a day old."""
    ends = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + seconds))
    body["session_expires_at"] = ends


def build_states(body: dict, show_message: bool = True) -> None:
    """Unpublished builds building, failed and waiting, with the status each one gives."""
    unpublished = [
        row for row in body.get("environments", []) if row.get("id") and not row["published_at"]
    ]
    for row, build in zip(unpublished, BUILDS, strict=False):
        failed = build["state"] == "FAILED"
        # Like the API, only admins read nanoColab's text
        error = build["error"] if show_message else None
        row["build"] = {**build, "error": error}
        if row["status"]["state"] != "off":
            row["status"] = {
                **row["status"],
                "state": "problem" if failed else "preparing",
                "code": "ERR_ENVIRONMENT_BUILD_FAILED" if failed else None,
                "message": error,
            }


def notebook_runs_off(body: object) -> None:
    for challenge in challenge_dicts(body):
        challenge["notebook_runs_available"] = False


def label(lang: str, key: str) -> str:
    node = LOCALES[lang]
    for part in key.split("."):
        node = node[part]
    return re.split(r"\{\{", node)[0].strip()


def note_once(text: str) -> None:
    if text not in _notes:
        _notes.add(text)
        print(text, flush=True)  # noqa: T201


def _set_all(rows, **values) -> None:
    for row in rows:
        row.update(values)


def _tasks(body: dict):
    return (task for challenge in body["items"] for task in challenge.get("tasks") or [])


TEN_METRICS = {
    name: {"weight": 0.1, "higher_is_better": True}
    for name in (
        "accuracy",
        "f1",
        "precision",
        "recall",
        "cohen_kappa",
        "matthews_corrcoef",
        "logloss",
        "brier_score",
        "mae",
        "rmse",
    )
}
# A baseline that no longer fits new labels, with the fields its text is filled from
TASK_PROBLEM_ALERT = {
    "key": "TASK_PROBLEM:ui-check:ERR_BASELINE_SUBMISSION_MISMATCH",
    "severity": "error",
    "code": "TASK_PROBLEM",
    "params": {
        "task": "Iris",
        "challenge": "UI check",
        "problem": "ERR_BASELINE_SUBMISSION_MISMATCH",
        "reason": "ids_mismatch",
        "detail": "1 of the 3 expected ids are missing.",
        "expected_ids": 3,
        "missing_ids": 1,
        "unexpected_ids": 1,
    },
    "since": None,
    "link": {"section": "competition-mgmt", "challenge_id": None, "task_id": None},
}


def _block_every_task(body: dict, code: str, limit: int, **row) -> None:
    """Every task of a my-status answer refused by one quota, as the server reports it."""
    resets_at = None
    if code != "ERR_TOO_MANY_ACTIVE_RUNS":
        resets_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 7200))
    blocked = {"code": code, "limit": limit, "resets_at": resets_at}
    _set_all(body["tasks"], can_submit=False, blocked=blocked, **row)


# ("api_edit", url regex, name, *args) changes a GET answer in place, for states the seed lacks
EDITS = {
    "task_problems": lambda body: _set_all(
        _tasks(body), problem_codes=["ERR_TASK_LABELS_MISSING", "ERR_BASELINE_FAILED"]
    ),
    "ten_metrics": lambda body: _set_all(_tasks(body), metrics_config=TEN_METRICS),
    "anonymous": lambda body: _set_all(
        (u for u in body["items"] if u.get("role") == "competitor"), is_anonymous=True
    ),
    "archived": lambda body: _set_all(body["items"], is_archived=True),
    "final_selection": lambda body: body.update(is_final_selection=True),
    "task_problem_alert": lambda body: body["alerts"].insert(0, TASK_PROBLEM_ALERT),
    "baseline": lambda body: body.update(is_baseline=True),
    "period_blocked": lambda body: _block_every_task(
        body, "ERR_TASK_LIMIT_REACHED", 3, period_limit=3, period_used=3
    ),
    "active_blocked": lambda body: _block_every_task(body, "ERR_TOO_MANY_ACTIVE_RUNS", 2),
    "session_ends_in": session_ends_in,
    "build_states": build_states,
    "notebook_runs_off": notebook_runs_off,
}
MY_STATUS = r"/api/challenges/[^/]+/my-status"
BUSY = {"error": "The server is busy.", "code": "ERR_SERVICE_BUSY"}
ARCHIVED = {
    "message": "Competition has been successfully archived!",
    "challenge": {"is_archived": True},
}


def file_task_scenarios() -> list[tuple]:
    """Evaluation modes: the task form, the file-task submit card and file submissions."""
    s = SEED
    if "file_task_title" not in s:
        note_once("seed.json predates file tasks: re-seed to capture the file-task scenarios")
        return []
    ft, ut, alias = s["file_task_title"], s["upload_task_title"], s["aliases"][0]
    add_file_task = [
        MGMT,
        ("button", "admin.add_task"),
        ("select_label_key", "admin.tasks.mode.label", "admin.tasks.mode.file"),
    ]
    edit_file_task = [MGMT, ("button_in", ft, "admin.edit_config")]
    return [
        ("admin", "task-create-file-mode", "/admin", add_file_task, {}),
        (
            "admin",
            "task-create-file-mode-files",
            "/admin",
            [*add_file_task, ("button", "admin.tasks.tabs.files")],
            {},
        ),
        ("admin", "task-edit-file-task", "/admin", edit_file_task, {}),
        (
            "admin",
            "task-edit-file-task-files",
            "/admin",
            [*edit_file_task, ("button", "admin.tasks.tabs.files")],
            {},
        ),
        # A competitor submitted to this task, so the form shows its mode locked up front
        (
            "admin",
            "task-mode-locked",
            "/admin",
            [MGMT, ("button_in", ut, "admin.edit_config")],
            {},
        ),
        # labels.parquet with a repeated id fails in its upload-list row; the stored labels stay
        (
            "admin",
            "task-labels-invalid",
            "/admin",
            [
                *edit_file_task,
                ("button", "admin.tasks.tabs.files"),
                ("upload_css", "[data-testid=hidden-files] input[type=file]", "dup/labels.parquet"),
                ("button", "admin.stages.save_changes_btn"),
                ("wait", 800),
            ],
            {},
        ),
        ("jury", "task-edit-file-task", "/admin", edit_file_task, {}),
        (
            "jury",
            "task-edit-file-task-files",
            "/admin",
            [*edit_file_task, ("button", "admin.tasks.tabs.files")],
            {},
        ),
        # Without workspaces the card offers the upload alone, with no emergency notice
        ("competitor", "file-task-card", C, [("text", ft)], FILE_SUBMIT),
        (
            "competitor",
            "file-task-blocked-period",
            C,
            [("api_edit", MY_STATUS, "period_blocked"), ("text", ft)],
            FILE_SUBMIT,
        ),
        (
            "competitor",
            "submission-file-receipt",
            f"{C}/submissions",
            [("text", ut), ("sub", s["file_submission"])],
            {},
        ),
        (
            "jury",
            "submission-file-downloads",
            f"{C}/submissions",
            [("text", alias), ("sub", s["file_submission"])],
            {},
        ),
        (
            "admin",
            "submission-file-downloads",
            f"{C}/submissions",
            [("text", alias), ("sub", s["file_submission"])],
            {},
        ),
        (
            "admin",
            "user-register-jury-error",
            "/admin",
            [
                ("button", "admin.user_management"),
                ("select_label_key", "admin.user_mgmt.role_label", "admin.user_mgmt.role_jury"),
                ("fill_label", "admin.competitor_reg.first_name", "Rada"),
                ("fill_label", "admin.competitor_reg.last_name", "Mineva"),
                ("button", "admin.user_mgmt.register_user_btn"),
                ("wait", 800),
            ],
            VIEWPORT,
        ),
    ]


def notebook_task_scenarios() -> list[tuple]:
    """The Files tab of a notebook task, where the baseline solution is picked."""
    files_tab = ("button", "admin.tasks.tabs.files")
    edit_task = [MGMT, ("button_in", SEED["task_title"], "admin.edit_config"), files_tab]
    return [
        (
            "admin",
            "task-create-notebook-files",
            "/admin",
            [MGMT, ("button", "admin.add_task"), files_tab],
            {},
        ),
        ("admin", "task-edit-notebook-files", "/admin", edit_task, {}),
        ("jury", "task-edit-notebook-files", "/admin", edit_task, {}),
    ]


def hf_scenarios() -> list[tuple]:
    """Hugging Face data: the task form section for admin and jury, and the competitor's list."""
    s = SEED
    env_tab = ("button", "admin.tasks.tabs.environment")
    pick_zip = ("upload_css", "[data-testid=hf-data] input[type=file]", "hf/hf-data.zip")
    hf_remove = ("button", "admin.tasks.hf.remove")

    def edit(title: str) -> list:
        return [MGMT, ("button_in", title, "admin.edit_config"), env_tab]

    plain = s["task_title"]
    out = [
        ("admin", "task-hf-empty", "/admin", edit(plain), HF_SECTION),
        # A picked ZIP waits for Save; nothing is uploaded
        ("admin", "task-hf-picked", "/admin", [*edit(plain), pick_zip], HF_SECTION),
        ("jury", "task-hf-empty", "/admin", edit(plain), HF_SECTION),
    ]
    hf_title = s.get("hf_task_title")
    if hf_title:
        out += [
            ("admin", "task-hf-data", "/admin", edit(hf_title), HF_SECTION),
            ("jury", "task-hf-data", "/admin", edit(hf_title), HF_SECTION),
            # Remove only marks the data; Save sends the removal to the upload list
            ("admin", "task-hf-remove-marked", "/admin", [*edit(hf_title), hf_remove], HF_SECTION),
            ("jury", "task-hf-remove-marked", "/admin", [*edit(hf_title), hf_remove], HF_SECTION),
        ]
    else:
        note_once("seed.json has no Hugging Face data: re-seed to capture the HF data scenarios")
    w = s["workspaces"]
    if w.get("hf_task") and w.get("published"):
        wc = f"/challenges/{w['cid']}"
        out += [
            ("admin", "task-hf-locked", "/admin", edit(w["hf_task"]), HF_SECTION),
            ("ws_jury", "task-hf-locked", "/admin", edit(w["hf_task"]), HF_SECTION),
            ("ws_competitor", "task-hf-folders", wc, [("text", w["hf_task"])], HF_FOLDERS),
        ]
    else:
        note_once("the workspace task has no published HF data: no locked HF scenario")
    return out


def workspace_scenarios() -> list[tuple]:
    """nanoColab environment screens of the workspace competitions seed.py adds."""
    w = SEED["workspaces"]
    wc = f"/challenges/{w['cid']}"
    tasks = w["tasks"]

    def view(title: str) -> tuple:
        return ("button_in", title, "environment.view.button")

    def edit(title: str) -> tuple:
        return ("button_in", title, "admin.stages.edit")

    def edit_task(title: str) -> tuple:
        return ("button_in", title, "admin.edit_config")

    trial = view(w["challenge_title"])
    stage_titles = w["stages"]
    out = [
        # The whole edit form of a competition with stages: its fields above the environment
        ("admin", "competition-form-edit", "/admin", [edit(w["challenge_title"])], {}),
        (
            "admin",
            "competition-form-workspaces",
            "/admin",
            [edit(w["challenge_title"])],
            WORKSPACE_SETTINGS,
        ),
        (
            "admin",
            "competition-form-workspaces-error",
            "/admin",
            [
                edit(w["challenge_title"]),
                ("button", "environment.more_options"),
                ("fill_label", "environment.archive_until", "2020-01-01T10:00"),
                ("button", "admin.stages.save_changes_btn"),
            ],
            WORKSPACE_SETTINGS,
        ),
        (
            "admin",
            "competition-form-workspaces-more",
            "/admin",
            [edit(w["challenge_title"]), ("button", "environment.more_options")],
            WORKSPACE_SETTINGS,
        ),
        # Learn more opens the admin guide at its workspaces section
        (
            "admin",
            "competition-form-workspaces-guide",
            "/admin",
            [edit(w["challenge_title"]), ("button", "environment.setting.learn_more")],
            DIALOG,
        ),
        (
            "admin",
            "competition-create-workspaces",
            "/admin",
            [("button", "admin.create_competition"), ("text_key", "environment.setting.enabled")],
            WORKSPACE_SETTINGS,
        ),
        # The environment and compute section above the workspaces, with a build in each state
        (
            "admin",
            "competition-form-environment-states",
            "/admin",
            [
                ("api_edit", ENVIRONMENTS_API, "build_states"),
                edit(w["challenge_title"]),
            ],
            WORKSPACE_SETTINGS,
        ),
        (
            "admin",
            "stage-form-workspace-hint",
            "/admin",
            [edit(stage_titles["next"])],
            STAGE_FORM,
        ),
        # The stage's own environment and compute, filled in with the competition's
        (
            "admin",
            "stage-form-environment-own",
            "/admin",
            [edit(stage_titles["next"]), ("text_key", "admin.stages.environment.use_default")],
            STAGE_FORM,
        ),
        (
            "admin",
            "stage-form-environment-failed",
            "/admin",
            [("api_edit", ENVIRONMENTS_API, "build_states"), edit(stage_titles["next"])],
            STAGE_FORM,
        ),
        # Publishing froze the live stage's environment and compute
        (
            "admin",
            "stage-form-environment-locked",
            "/admin",
            [edit(stage_titles["live"])],
            STAGE_FORM,
        ),
        # The closed stage started without being published, which froze it too
        (
            "admin",
            "stage-form-environment-frozen",
            "/admin",
            [edit(stage_titles["closed"])],
            STAGE_FORM,
        ),
        ("admin", "workspaces-view", "/admin", [trial], WORKSPACES_VIEW),
        (
            "admin",
            "workspaces-view-build-states",
            "/admin",
            [("api_edit", ENVIRONMENTS_API, "build_states"), trial],
            WORKSPACES_VIEW,
        ),
        (
            "admin",
            "workspaces-view-more",
            "/admin",
            [trial, ("button_in", stage_titles["live"], "environment.more_details")],
            WORKSPACES_VIEW,
        ),
        # Edit settings in the view header opens the competition form at its workspace section
        (
            "admin",
            "workspaces-edit-settings",
            "/admin",
            [trial, ("button", "environment.view.edit_settings")],
            WORKSPACE_SETTINGS,
        ),
        (
            "admin",
            "workspaces-publish-confirm",
            "/admin",
            [trial, ("button", "environment.publish")],
            DIALOG,
        ),
        (
            "admin",
            "workspaces-extend-modal",
            "/admin",
            [trial, ("button", "environment.extend")],
            DIALOG,
        ),
        (
            "admin",
            "workspaces-student-list",
            "/admin",
            [trial, ("button_in", stage_titles["live"], "environment.workspaces.show")],
            WORKSPACES_VIEW,
        ),
        (
            "admin",
            "workspaces-competition",
            "/admin",
            [view(w["practice_title"])],
            WORKSPACES_VIEW,
        ),
        ("admin", "workspaces-off", "/admin", [view(w["main_title"])], WORKSPACES_VIEW),
        # Add Task on the card selects that competition, which filters the audit log
        (
            "admin",
            "audit-workspace-launch",
            "/admin",
            [
                ("button_in", w["challenge_title"], "admin.add_task"),
                ("button", "admin.audit_logs"),
            ],
            {},
        ),
        ("ws_jury", "workspaces-view-readonly", "/admin", [trial], WORKSPACES_VIEW),
        (
            "ws_jury",
            "workspaces-view-build-states-readonly",
            "/admin",
            [("api_edit", ENVIRONMENTS_API, "build_states", False), trial],
            WORKSPACES_VIEW,
        ),
        (
            "ws_jury",
            "workspaces-competition-readonly",
            "/admin",
            [view(w["practice_title"])],
            WORKSPACES_VIEW,
        ),
        ("ws_competitor", "challenge-task", wc, [("text", tasks["live"])], {}),
        # A stage with workspaces opens its panel with the numbered submit steps
        (
            "ws_competitor",
            "howto-steps",
            wc,
            [("text", tasks["live"])],
            {"element": "[data-testid=howto-panel]"},
        ),
        (
            "ws_competitor",
            "workspace-card-ready",
            wc,
            [("text", tasks["live"])],
            WORKSPACE_CARD,
        ),
        (
            "ws_competitor",
            "workspace-card-closed",
            wc,
            [("text", tasks["closed"])],
            WORKSPACE_CARD,
        ),
        # Notebook task: one button previews the solution.ipynb that Run and submit prepared
        (
            "ws_competitor",
            "notebook-load-from-workspace",
            wc,
            [("text", tasks["live"]), ("button", "challenge.notebook.load_workspace")],
            {},
        ),
        # Submitting opens My submissions with the new run and its queue place
        (
            "ws_competitor",
            "notebook-submit-from-workspace",
            wc,
            [
                ("text", tasks["live"]),
                ("button", "challenge.notebook.load_workspace"),
                ("button", "challenge.notebook.submit_prepared"),
                ("wait", 1500),
            ],
            {"variants": ONE},
        ),
        # The organisers allowed an upload next to the workspace button
        (
            "ws_competitor",
            "notebook-emergency-upload",
            wc,
            [("text", w["emergency_task"])],
            NOTEBOOK_SUBMIT,
        ),
        # A file task in a workspace round: Submit from the workspace, plus the allowed upload
        (
            "ws_competitor",
            "file-emergency-upload",
            wc,
            [("text", w["emergency_file_task"])],
            FILE_SUBMIT,
        ),
        # Notebook tasks get the outage switch in workspace competitions
        (
            "admin",
            "task-emergency-notebook",
            "/admin",
            [MGMT, edit_task(w["emergency_task"])],
            {"element": "[data-testid=emergency-upload]"},
        ),
        (
            "ws_practice_competitor",
            "workspace-card-not-open",
            f"/challenges/{w['practice_cid']}",
            [],
            WORKSPACE_CARD,
        ),
    ]
    if not w.get("launched"):
        note_once("nanoColab never accepted a launch during the seed: no launch row to show")
    return out


def scoring_scenarios() -> list[tuple]:
    """Server-side scoring: evaluator failures and hashes, the evaluator tab, no workers."""
    out: list[tuple] = [
        (
            "jury",
            "task-edit-evaluation",
            "/admin",
            [MGMT, ("button", "admin.edit_config"), ("button", "admin.tasks.tabs.evaluation")],
            {},
        )
    ]
    if "evaluator_submission" in SEED:
        out.append(
            (
                "competitor",
                "submission-evaluator-error",
                f"{C}/submissions",
                [("sub", SEED["evaluator_submission"])],
                {},
            )
        )
        # The seed scores the uploaded file task with a custom evaluator
        hashes = [("text", SEED["aliases"][0]), ("sub", SEED["file_submission"])]
        integrity = {"element": "[data-testid=submission-integrity]"}
        out += [
            ("admin", "submission-evaluator-hash", f"{C}/submissions", hashes, integrity),
            ("jury", "submission-evaluator-hash", f"{C}/submissions", hashes, integrity),
        ]
        # The staff alert lists the last 15 min only: capture it soon after the seed
        alerts = {"element": "section[aria-labelledby=status-alerts-heading]"}
        status = [("button", "admin.system_status")]
        out += [
            ("admin", "status-evaluator-failing", "/admin", status, alerts),
            ("jury", "status-evaluator-failing", "/admin", status, alerts),
        ]
    else:
        note_once("seed.json predates scoring on the server: re-seed to capture its scenarios")
    # The stack must run NOTEBOOK_RUNNER=none for these (README.md)
    if os.environ.get("NOTEBOOK_RUNNER") == "none":
        out += [
            ("admin", "task-create-no-workers", "/admin", [MGMT, ("button", "admin.add_task")], {}),
            ("competitor", "notebook-runs-unavailable", C, [], NOTEBOOK_SUBMIT),
        ]
    else:
        note_once("NOTEBOOK_RUNNER is not none: the no-workers scenarios are skipped")
    return out


def limit_scenarios() -> list[tuple]:
    """Runs left, the daily limit, the final choice with two scored runs and a tie."""
    lim = SEED.get("limits")
    if not lim:
        note_once("seed.json predates the limits drill: re-seed to capture its scenarios")
        return []
    lc = f"/challenges/{lim['cid']}"
    return [
        ("limit_competitor", "daily-limit-reached", lc, [], NOTEBOOK_SUBMIT),
        (
            "limit_competitor",
            "final-toggle-two-runs",
            f"{lc}/submissions",
            [("sub", lim["submissions"][1])],
            {},
        ),
        ("limit_competitor", "leaderboard-ties", f"{lc}/leaderboard", [], {}),
        ("tied_competitor", "leaderboard-ties", f"{lc}/leaderboard", [], {}),
    ]


def crowd_scenarios() -> list[tuple]:
    """A leaderboard of several pages: the own row pinned from page 2, the jump, staff pages."""
    crowd = SEED.get("crowd")
    if not crowd:
        note_once("seed.json predates the crowd drill: re-seed to capture its scenarios")
        return []
    board = f"/challenges/{crowd['cid']}/leaderboard"
    next_page = [("title", "common.next_page")]
    return [
        ("crowd_competitor", "leaderboard-own-row-other-page", board, [], {}),
        (
            "crowd_competitor",
            "leaderboard-jump-to-own-row",
            board,
            [("button", "leaderboard.jump_to_own_row")],
            VIEWPORT,
        ),
        (
            "crowd_competitor",
            "leaderboard-task-tab-own-row",
            board,
            [("text", crowd["task_title"])],
            {},
        ),
        ("crowd_jury", "leaderboard-pages", board, [], {}),
        ("crowd_jury", "leaderboard-page-2", board, next_page, {}),
        ("admin", "crowd-leaderboard-pages", board, [], {}),
        ("admin", "crowd-leaderboard-page-2", board, next_page, {}),
    ]


def final_choice_scenarios() -> list[tuple]:
    """Choosing the final run, which needs two scored runs on a task (the limits drill)."""
    lim = SEED.get("limits")
    if not lim:
        return []
    return [
        (
            "limit_competitor",
            "final-selection-saved",
            f"/challenges/{lim['cid']}/submissions",
            [("sub", lim["submissions"][0]), ("text_key", "submissions.select_final_label")],
            {"variants": ONE},
        )
    ]


def message_scenarios() -> list[tuple]:
    """Inline notices and status badges, from API answers the check edits or gives itself."""
    s = SEED
    alias, sub = s["aliases"][0], s["submissions"][0]
    paged = r"/api/challenges\?page="
    detail = r"/api/submissions/[0-9a-f-]{36}$"
    edit_task = [MGMT, ("button_in", s["task_title"], "admin.edit_config")]
    docs_down = ("api_answer", r"/api/docs/", 503, BUSY)
    out = []
    for role in ("admin", "jury"):
        out += [
            (
                role,
                "task-problems-list",
                "/admin",
                [
                    ("api_edit", paged, "task_problems"),
                    MGMT,
                    ("button", "admin.task_problems_title"),
                ],
                {},
            ),
            (
                role,
                "task-problems-form",
                "/admin",
                [("api_edit", paged, "task_problems"), *edit_task],
                {},
            ),
            (
                role,
                "task-metric-limit",
                "/admin",
                [
                    ("api_edit", paged, "ten_metrics"),
                    *edit_task,
                    ("button", "admin.tasks.tabs.evaluation"),
                ],
                {},
            ),
            (
                role,
                "competitor-list-anonymous",
                "/admin",
                [("api_edit", r"/api/admin/users\?", "anonymous"), REG],
                {},
            ),
            (role, "competition-archived", C, [("api_edit", r"/api/challenges$", "archived")], {}),
            (
                role,
                "submission-baseline-badge",
                f"{C}/submissions",
                [("api_edit", detail, "baseline"), ("text", alias), ("sub", sub)],
                {},
            ),
            (
                role,
                "submission-final-badge",
                f"{C}/submissions",
                [("api_edit", detail, "final_selection"), ("text", alias), ("sub", sub)],
                {},
            ),
            # Answered by the check, so the seeded competition stays open
            (
                role,
                "competition-archive-toast",
                "/admin",
                [
                    ("api_answer", r"/api/challenges/[^/]+/archive$", 200, ARCHIVED),
                    MGMT,
                    ("button", "admin.archive"),
                ],
                {},
            ),
            (
                role,
                "status-task-problem-reason",
                "/admin",
                [
                    ("api_edit", r"/api/(admin|jury)/system-status", "task_problem_alert"),
                    ("button", "admin.system_status"),
                ],
                {},
            ),
            (
                role,
                "docs-load-error",
                C,
                [docs_down, ("button", "nav.docs"), ("wait", 2500)],
                DIALOG,
            ),
        ]
    reset_one = (
        "api_answer",
        r"/api/admin/users/[^/]+/reset-password$",
        200,
        {"username": "comp_ivo", "password": "Sample-Pass-42"},
    )
    reset_all = (
        "api_answer",
        r"/api/admin/challenges/[^/]+/reset-all-passwords$",
        200,
        {"reset_accounts": [{"username": "comp_ivo", "password": "Sample-Pass-42"}]},
    )
    imported = (
        "api_answer",
        r"/api/admin/import-competitors-csv$",
        200,
        {"competitors": [{"generated_username": "comp_ivo", "generated_password": "Sample-42"}]},
    )
    for role, start in (("admin", "/admin"), ("jury", "/admin"), ("competitor", C)):
        out.append(
            (
                role,
                "auth-unavailable",
                start,
                [("api_answer", r"/api/auth/me$", 503, BUSY), ("reload",)],
                {},
            )
        )
    out += [
        (
            "competitor",
            "submission-final-badge",
            f"{C}/submissions",
            [("api_edit", detail, "final_selection"), ("sub", sub)],
            {},
        ),
        (
            "competitor",
            "docs-load-error",
            C,
            [docs_down, ("button", "nav.docs"), ("wait", 2500)],
            DIALOG,
        ),
        (
            "jury",
            "task-edit-files",
            "/admin",
            [MGMT, ("button", "admin.edit_config"), ("button", "admin.tasks.tabs.files")],
            {},
        ),
        (
            "admin",
            "user-list-anonymous",
            "/admin",
            [("api_edit", r"/api/admin/users\?", "anonymous"), ("button", "admin.user_management")],
            {},
        ),
        # Two column lists missing and a metric the script does not return
        (
            "admin",
            "task-evaluator-invalid",
            "/admin",
            [
                MGMT,
                ("button", "admin.add_task"),
                ("button", "admin.tasks.tabs.evaluation"),
                ("upload_css", "input[accept='.py']", "evaluator"),
            ],
            {},
        ),
        # The resets and the import are answered by the check, so no password or account changes
        (
            "admin",
            "competitor-password-reset",
            "/admin",
            [
                reset_one,
                REG,
                ("button", "admin.competitor_reg.reset_pw_btn"),
                ("button", "common.confirm"),
            ],
            {},
        ),
        (
            "admin",
            "competitor-bulk-reset-done",
            "/admin",
            [
                reset_all,
                REG,
                ("button", "admin.competitor_reg.reset_all_passwords"),
                ("select_label", "admin.confirm.bulk_reset_competition", s["challenge_title"]),
                ("button", "common.continue"),
                ("button", "common.confirm"),
            ],
            {},
        ),
        (
            "admin",
            "csv-import-success",
            "/admin",
            [
                imported,
                REG,
                (
                    "select_label",
                    "admin.competitor_reg.target_competition_challenge",
                    s["challenge_title"],
                ),
                ("upload_css", "input[accept='.csv']", "competitors.csv"),
                ("form_submit", 1),
            ],
            {},
        ),
    ]
    return out


def scenarios(phase: str) -> list[tuple]:
    s = SEED
    alias, alias2 = s["aliases"][0], s["aliases"][1]
    if phase == "live":
        return [
            (
                "competitor2",
                "submission-running-live-logs",
                f"{C}/submissions",
                [
                    ("text", s["live_task_title"]),
                    ("sub", s["running_submission"]),
                    ("wait", 2500),
                ],
                {},
            ),
            (
                "admin",
                "submission-running-kill",
                f"{C}/submissions",
                [
                    ("text", alias2),
                    ("text", s["live_task_title"]),
                    ("sub", s["running_submission"]),
                ],
                {},
            ),
            (
                "admin",
                "submission-kill-confirm",
                f"{C}/submissions",
                [
                    ("text", alias2),
                    ("text", s["live_task_title"]),
                    ("sub", s["running_submission"]),
                    ("button", "submissions.kill"),
                ],
                {},
            ),
            (
                "admin",
                "panel-submission-queue-running",
                "/admin",
                [("button", "admin.submission_queue.title")],
                {},
            ),
        ]
    if phase == "actions":
        return [
            # The new run takes the focus on My submissions, with its place in the queue
            (
                "competitor3",
                "submit-success-queue-position",
                C,
                [
                    ("upload", "notebook"),
                    ("button_key_prefix", "challenge.submit_cells_for_evaluation"),
                    ("wait", 1500),
                ],
                {"variants": ONE},
            ),
            (
                "admin",
                "manual-points-saved",
                f"{C}/leaderboard",
                [
                    ("text", s["task_title"]),
                    ("title", "leaderboard.edit_points_tooltip"),
                    ("fill_placeholder", "leaderboard.points_input_placeholder", "85"),
                    ("button", "common.save"),
                ],
                {"variants": ONE},
            ),
            (
                "admin",
                "backup-created",
                "/admin",
                [
                    ("button", "admin.database_backup"),
                    ("button", "admin.backups.force_now"),
                    ("wait", 6000),
                ],
                {"variants": ONE},
            ),
            (
                "admin",
                "backup-delete-confirm",
                "/admin",
                [("button", "admin.database_backup"), ("title", "admin.backups.delete")],
                {"variants": ONE, **DIALOG},
            ),
            (
                "admin",
                "competitor-registered",
                "/admin",
                [
                    REG,
                    ("fill_label", "admin.competitor_reg.first_name", "Ivo"),
                    ("fill_label", "admin.competitor_reg.last_name", "Georgiev"),
                    ("fill_label", "admin.competitor_reg.middle_name", "P"),
                    ("fill_label", "admin.competitor_reg.birth_date", "2009-04-12"),
                    ("fill_label", "admin.competitor_reg.grade", "10"),
                    ("fill_label", "admin.competitor_reg.school", "Sofia High School"),
                    ("fill_label", "admin.competitor_reg.city", "Sofia"),
                    (
                        "select_label",
                        "admin.competitor_reg.assign_competition",
                        s["challenge_title"],
                    ),
                    ("form_submit", 0),
                ],
                {"variants": ONE},
            ),
            (
                "admin",
                "csv-import-done",
                "/admin",
                [
                    REG,
                    (
                        "select_label",
                        "admin.competitor_reg.target_competition_challenge",
                        s["challenge_title"],
                    ),
                    ("upload_css", "input[accept='.csv']", "competitors.csv"),
                    ("form_submit", 1),
                    ("wait", 3000),
                ],
                {"variants": ONE},
            ),
            (
                "competitor3",
                "leaderboard-live-update",
                f"{C}/leaderboard",
                [("api_submit", s["tid"]), ("wait", 45000)],
                {"variants": ONE},
            ),
            *final_choice_scenarios(),
        ]
    if phase == "frozen":
        return [
            ("competitor", "challenge-frozen", C, [], {}),
            ("competitor", "header-clock-frozen", C, [], HEADER),
            # The submit card explains the pause instead of offering an upload
            ("competitor", "submit-blocked-frozen", C, [], SUBMIT_CLOSED),
        ]
    if phase == "grace":
        return [
            ("competitor", "grace-timer", C, [], {"variants": QUICK, **HEADER}),
            (
                "competitor",
                "grace-submission-listed",
                f"{C}/submissions",
                [],
                {"variants": QUICK},
            ),
            # The staff list shows the grace badge and offers no Finalize until grace ends
            ("jury", "competition-mgmt-grace", "/admin", [MGMT], {"variants": QUICK}),
        ]
    if phase == "after-grace":
        return [
            (
                "competitor",
                "grace-submission-viewable",
                f"{C}/submissions",
                [("sub", s["grace_submission"])],
                {},
            ),
            # The upload is gone once the deadline and its grace window have passed
            ("competitor", "submission-closed-after-deadline", C, [], {}),
            ("competitor", "results-pending", f"{C}/leaderboard", [], {}),
            # Finalize appears once the stage deadline has passed, for the jury only
            ("jury", "stage-finalize-modal", "/admin", [MGMT, STAGE_FINALIZE], {}),
            ("admin", "panel-competition-mgmt-no-finalize", "/admin", [MGMT], {}),
        ]
    if phase == "ended":
        # Challenge Finalize appears once the challenge window has closed, for the jury only
        return [
            (
                "jury",
                "challenge-finalize-modal",
                "/admin",
                [MGMT, CHALLENGE_FINALIZE],
                {},
            ),
            ("competitor", "challenge-ended", C, [], {}),
            ("competitor", "header-clock-ended", C, [], HEADER),
            (
                "competitor",
                "stage-results-revealed",
                f"{C}/leaderboard",
                [("text", s["stage_title"])],
                {},
            ),
            (
                "jury",
                "stage-final-private-visible",
                f"{C}/leaderboard",
                [("text", s["stage_title"])],
                {},
            ),
            # A revealed stage's points are read-only
            (
                "jury",
                "stage-revealed-points-locked",
                f"{C}/leaderboard",
                [("text", s["stage_title"]), EXPAND_ROW],
                {},
            ),
        ]
    if phase == "archived":
        return [
            (
                "anonymous",
                "login-archived-challenge",
                "/login",
                [("login_as", "empty_competitor")],
                {},
            )
        ]
    if phase == "final":
        return [
            ("competitor", "final-leaderboard", f"{C}/leaderboard", [], {}),
            ("competitor", "header-clock-final", C, [], HEADER),
            ("competitor", "final-submissions", f"{C}/submissions", [], {}),
            ("jury", "final-leaderboard-private-visible", f"{C}/leaderboard", [], {}),
            ("admin", "final-leaderboard", f"{C}/leaderboard", [], {}),
            # Points are read-only once the challenge is final
            (
                "admin",
                "final-manual-points-locked",
                f"{C}/leaderboard",
                [EXPAND_ROW],
                {},
            ),
            # The staff list shows the published results, not a status of its own
            ("jury", "competition-mgmt-final", "/admin", [MGMT], {}),
            ("admin", "competition-mgmt-final", "/admin", [MGMT], {}),
        ]
    out: list[tuple] = [
        ("anonymous", "login", "/login", [], {}),
        ("anonymous", "login-error", "/login", [("login_fail",)], {}),
        ("anonymous", "login-keyboard-focus", "/login", [("press", "Tab", 2)], {}),
        ("anonymous", "login-lockout", "/login", [("login_lockout",)], {}),
        (
            "anonymous",
            "login-show-password",
            "/login",
            [
                ("fill_label", "auth.password", "correct horse battery"),
                ("button", "auth.show_password"),
            ],
            {},
        ),
        ("competitor", "challenges", "/challenges", [], {}),
        ("competitor", "challenge-task", C, [], {}),
        ("competitor", "header-clock", C, [], HEADER),
        # The panel opens on the first visit; after Got it, the "?" in the bar reopens it
        ("competitor", "howto-panel", C, [], {"element": "[data-testid=howto-panel]"}),
        (
            "competitor",
            "howto-reopen",
            C,
            [("button", "challenge.howto.got_it"), ("title", "nav.howto_open")],
            {},
        ),
        # Another student, so its uploads stay within the notebook-parse limit of the others
        ("competitor3", "runs-left", C, [("upload", "notebook")], NOTEBOOK_SUBMIT),
        # The rolling quota is full while daily runs remain; then the active-run limit
        (
            "competitor",
            "submit-blocked-period",
            C,
            [("api_edit", MY_STATUS, "period_blocked")],
            NOTEBOOK_SUBMIT,
        ),
        (
            "competitor",
            "submit-blocked-active-runs",
            C,
            [("api_edit", MY_STATUS, "active_blocked")],
            NOTEBOOK_SUBMIT,
        ),
        ("competitor", "notebook-cell-picker", C, [("upload", "notebook")], {}),
        (
            "competitor",
            "session-expiry-warning",
            C,
            [("api_edit", r"/api/auth/me$", "session_ends_in", 300)],
            HEADER,
        ),
        ("competitor", "notebook-too-large", C, [("upload", "oversized")], {}),
        ("competitor", "submissions", f"{C}/submissions", [], {}),
        # One scored run on the task, so there is no final choice to make
        (
            "competitor",
            "final-toggle-hidden-one-run",
            f"{C}/submissions",
            [("sub", s["submissions"][0])],
            {},
        ),
        (
            "competitor",
            "submission-platform-error",
            f"{C}/submissions",
            [("sub", s["infra_submission"])],
            {},
        ),
        ("competitor", "leaderboard", f"{C}/leaderboard", [], {}),
        # The own row shows the alias the others see
        (
            "competitor",
            "leaderboard-own-row",
            f"{C}/leaderboard",
            [("text", s["task_title"])],
            {},
        ),
        (
            "competitor",
            "leaderboard-stage-tab",
            f"{C}/leaderboard",
            [("text", s["stage_title"])],
            {},
        ),
        ("competitor", "docs-competitor-guide", C, [("button", "nav.docs")], {}),
        # A one-line verdict above the traceback
        (
            "competitor3",
            "failed-run-verdict",
            f"{C}/submissions",
            [("sub", s["submissions"][2])],
            {},
        ),
        ("empty_competitor", "challenge-without-tasks", E, [], {}),
        ("empty_competitor", "submissions-empty", f"{E}/submissions", [], {}),
        ("empty_competitor", "leaderboard-empty", f"{E}/leaderboard", [], {}),
        ("jury", "challenges", "/challenges", [], {}),
        ("jury", "challenge-task", C, [], {}),
        ("jury", "leaderboard-private-hidden", f"{C}/leaderboard", [], {}),
        # Stage sums come from the server; the jury edits points from a row's details
        (
            "jury",
            "leaderboard-stage-tab",
            f"{C}/leaderboard",
            [("text", s["stage_title"]), EXPAND_ROW],
            {},
        ),
        (
            "jury",
            "leaderboard-task-tab",
            f"{C}/leaderboard",
            [("text", s["task_title"])],
            {},
        ),
        ("jury", "submissions", f"{C}/submissions", [], {}),
        ("jury", "submissions-competitor", f"{C}/submissions", [("text", alias)], {}),
        (
            "jury",
            "submission-detail",
            f"{C}/submissions",
            [("text", alias), ("sub", s["submissions"][0])],
            {},
        ),
        (
            "jury",
            "docs-jury-guide",
            C,
            [("button", "nav.docs"), ("button", "nav.doc_jury_guide")],
            {},
        ),
        ("admin", "challenge-task", C, [], {}),
        ("admin", "leaderboard", f"{C}/leaderboard", [], {}),
        (
            "admin",
            "leaderboard-stage-tab",
            f"{C}/leaderboard",
            [("text", s["stage_title"])],
            {},
        ),
        (
            "admin",
            "manual-points-modal",
            f"{C}/leaderboard",
            [("text", s["task_title"]), ("title", "leaderboard.edit_points_tooltip")],
            {},
        ),
        (
            "admin",
            "leaderboard-task-tab",
            f"{C}/leaderboard",
            [("text", s["task_title"])],
            {},
        ),
        ("admin", "submissions-competitor", f"{C}/submissions", [("text", alias)], {}),
        (
            "admin",
            "submission-detail-private",
            f"{C}/submissions",
            [("text", alias), ("sub", s["submissions"][0])],
            {},
        ),
        (
            "admin",
            "docs-admin-guide",
            C,
            [("button", "nav.docs"), ("button", "nav.doc_admin_guide")],
            {},
        ),
    ]
    # Opened from a competition's page, so the panel works on that competition
    admin_tab = ("text_key", "nav.admin_panel_tab")
    out += [
        ("admin", "audit-manual-points", C, [admin_tab, ("button", "admin.audit_logs")], {}),
        (
            "admin",
            "audit-log-page-2",
            "/admin",
            [("button", "admin.audit_logs"), ("title", "common.next_page")],
            {},
        ),
        ("multi_jury", "competitor-list-selected", C, [admin_tab, REG], {}),
        ("multi_jury", "competitor-list-selected-other", E, [admin_tab, REG], {}),
    ]
    for tab, key in ADMIN_TABS:
        out.append(("admin", f"panel-{tab}", "/admin", [("button", key)], {}))
        if tab in JURY_TABS:
            out.append(("jury", f"panel-{tab}", "/admin", [("button", key)], {}))
    for tab in TASK_TABS:
        out.append(
            (
                "admin",
                f"task-create-{tab}",
                "/admin",
                [
                    MGMT,
                    ("button", "admin.add_task"),
                    ("button", f"admin.tasks.tabs.{tab}"),
                ],
                {},
            )
        )
        out.append(
            (
                "admin",
                f"task-edit-{tab}",
                "/admin",
                [
                    MGMT,
                    ("button", "admin.edit_config"),
                    ("button", f"admin.tasks.tabs.{tab}"),
                ],
                {},
            )
        )
    out += [
        # Without nanoColab only file tasks exist, and the mode field says why
        (
            "admin",
            "task-create-notebook-unavailable",
            "/admin",
            [("api_edit", CHALLENGES_API, "notebook_runs_off"), MGMT, ("button", "admin.add_task")],
            {},
        ),
        # Competitors submitted to this task, so its scoring cannot change
        (
            "admin",
            "task-form-scoring-locked",
            "/admin",
            [
                MGMT,
                ("button_in", s["task_title"], "admin.edit_config"),
                ("button", "admin.tasks.tabs.evaluation"),
            ],
            {},
        ),
        (
            "admin",
            "stage-create-modal",
            "/admin",
            [MGMT, ("button", "admin.stages.add_stage")],
            {},
        ),
        # The competition's Edit button uses the same label, so pick the one in the stage row
        (
            "admin",
            "stage-edit-modal",
            "/admin",
            [MGMT, ("button_in", s["stage_title"], "admin.stages.edit")],
            {},
        ),
        (
            "admin",
            "user-edit-modal",
            "/admin",
            [("button", "admin.user_management"), ("button", "common.edit")],
            {},
        ),
        (
            "admin",
            "bulk-reset-prompt",
            "/admin",
            [REG, ("button", "admin.competitor_reg.reset_all_passwords")],
            {},
        ),
        (
            "admin",
            "competition-edit",
            "/admin",
            [MGMT, ("button_in", s["challenge_title"], "admin.stages.edit")],
            {},
        ),
        # The editor replaces the list, so the window shows its top even from far down the list
        (
            "admin",
            "stage-edit-from-scrolled-list",
            "/admin",
            [
                MGMT,
                ("scroll_end",),
                ("button_in", s["stage_title"], "admin.stages.edit"),
                ("wait", 800),
            ],
            VIEWPORT,
        ),
        (
            "admin",
            "unsaved-changes-confirm",
            "/admin",
            [
                MGMT,
                ("button_in", s["stage_title"], "admin.stages.edit"),
                ("fill_label", "admin.stages.stage_title_label", "Changed title"),
                ("button", "common.cancel"),
            ],
            DIALOG,
        ),
        # Saving from the Files tab with no title jumps to the General tab and its field
        (
            "admin",
            "task-save-error-jump",
            "/admin",
            [
                MGMT,
                ("button", "admin.add_task"),
                ("button", "admin.tasks.tabs.files"),
                ("button", "admin.tasks.create_task_btn"),
                ("wait", 800),
            ],
            VIEWPORT,
        ),
        (
            "admin",
            "competitor-edit",
            "/admin",
            [REG, ("button", "admin.competitor_reg.edit")],
            {},
        ),
        (
            "admin",
            "competitor-edit-email-error",
            "/admin",
            [
                REG,
                ("button", "admin.competitor_reg.edit"),
                ("fill_label", "admin.competitor_reg.email_address", "not-an-email"),
                ("button", "admin.stages.save_changes_btn"),
                ("wait", 800),
            ],
            VIEWPORT,
        ),
        (
            "admin",
            "user-register-required",
            "/admin",
            [
                ("button", "admin.user_management"),
                ("button", "admin.user_mgmt.register_user_btn"),
                ("wait", 800),
            ],
            VIEWPORT,
        ),
        (
            "admin",
            "manual-points-error",
            f"{C}/leaderboard",
            [
                ("text", s["task_title"]),
                ("title", "leaderboard.edit_points_tooltip"),
                ("fill_placeholder", "leaderboard.points_input_placeholder", "150"),
                ("button", "common.save"),
            ],
            DIALOG,
        ),
        (
            "admin",
            "panel-tab-picked-phone",
            "/admin",
            [("button", "admin.user_management"), ("wait", 800)],
            {"variants": PHONE, **VIEWPORT},
        ),
        (
            "competitor",
            "challenge-task-picked-phone",
            C,
            [("text", s["live_task_title"]), ("wait", 800)],
            {"variants": PHONE, **VIEWPORT},
        ),
        (
            "competitor",
            "submission-picked-phone",
            f"{C}/submissions",
            [("sub", s["submissions"][0]), ("wait", 800)],
            {"variants": PHONE, **VIEWPORT},
        ),
    ]
    return (
        out
        + file_task_scenarios()
        + notebook_task_scenarios()
        + workspace_scenarios()
        + hf_scenarios()
        + limit_scenarios()
        + crowd_scenarios()
        + message_scenarios()
        + scoring_scenarios()
    )


def creds(role: str) -> dict | None:
    if role == "anonymous":
        return None
    if role.startswith("competitor"):
        index = int(role[len("competitor") :] or 1) - 1
        return SEED["competitors"][index]
    return SEED[role]


def log_in(p, roles: set[str]) -> dict[str, dict]:
    """Log each role in once; every browser context of the phase reuses its cookies."""
    sessions: dict[str, dict] = {}
    for role in sorted(roles):
        c = creds(role)
        if c is None:
            continue
        request = p.request.new_context()
        r = request.post(
            f"{BASE}/api/auth/login",
            data={"username": c["user"], "password": c["password"]},
        )
        if not r.ok:
            raise RuntimeError(f"login {role}: HTTP {r.status}")
        sessions[role] = request.storage_state()
        request.dispose()
    return sessions


class Network:
    """Track the page's open requests, so a step waits for its data instead of a fixed time."""

    def __init__(self, page) -> None:
        self.page = page
        self.pending: set = set()
        self.retry_after = 0
        page.on("request", self._start)
        page.on("response", self._limited)
        page.on("requestfinished", self._end)
        page.on("requestfailed", self._end)

    def _start(self, request) -> None:
        # Event streams stay open for the page's lifetime
        if request.resource_type not in ("eventsource", "websocket"):
            self.pending.add(request)

    def _end(self, request) -> None:
        self.pending.discard(request)

    def _limited(self, response) -> None:
        if response.status == 429 and response.request.method == "GET":
            wait = int(response.headers.get("retry-after", "5"))
            self.retry_after = max(self.retry_after, wait)

    def settle(self, quiet_ms: int = 400, timeout_ms: int = 8000) -> None:
        """Wait until no request has been open for quiet_ms, then SETTLE_MS for rendering."""
        start = time.monotonic()
        idle_since: float | None = None
        while (time.monotonic() - start) * 1000 < timeout_ms:
            self.page.wait_for_timeout(100)
            if self.pending:
                idle_since = None
            elif idle_since is None:
                idle_since = time.monotonic()
            elif (time.monotonic() - idle_since) * 1000 >= quiet_ms:
                break
        self.page.wait_for_timeout(SETTLE_MS)


def fixture(name: str) -> str:
    # The tool's own files; seed.py writes the others to /out
    own = {"notebook": "notebook.ipynb", "evaluator": "evaluator.py"}
    if name in own:
        return str(TOOL / own[name])
    return str(OUT / {"oversized": "oversized.ipynb"}.get(name, name))


def visible_button(page, lang: str, name: str):
    btn = page.get_by_role("button", name=re.compile(rf"^\s*{re.escape(name)}"))
    if not btn.filter(visible=True).count():
        # On phones some actions sit behind the hamburger menu
        menu = page.get_by_role("button", name=label(lang, "nav.open_menu"))
        if menu.count():
            menu.first.click()
            page.wait_for_timeout(600)
    return btn.filter(visible=True)


def run_steps(page, context, net: Network, steps: list, lang: str, variant: str) -> str:
    for step in steps:
        kind = step[0]
        if kind in ("button", "button_last", "button_key_prefix"):
            name = label(lang, step[1])
            btn = visible_button(page, lang, name)
            if not btn.count():
                return f"button '{name}' not found"
            (btn.last if kind == "button_last" else btn.first).click()
        elif kind == "button_in":
            # The button inside the innermost block that also contains the text (a list row)
            name = label(lang, step[2])
            exact = page.get_by_role("button", name=re.compile(rf"^\s*{re.escape(name)}\s*$"))
            row = page.locator("div", has_text=step[1]).filter(has=exact).last
            if not row.count():
                return f"button '{name}' in '{step[1]}' not found"
            row.get_by_role("button", name=re.compile(rf"^\s*{re.escape(name)}\s*$")).first.click()
        elif kind in ("text", "text_key"):
            text = label(lang, step[1]) if kind == "text_key" else step[1]
            loc = page.get_by_text(text, exact=False)
            if not loc.count():
                return f"text '{text}' not found"
            loc.first.click()
        elif kind == "title":
            loc = page.get_by_title(label(lang, step[1]))
            if not loc.count():
                return f"element titled '{label(lang, step[1])}' not found"
            loc.first.click()
        elif kind == "sub":
            # UUIDv7 ids share a time prefix; the random tail identifies the submission
            loc = page.get_by_text(re.compile(re.escape(step[1][-12:])))
            if not loc.count():
                return f"submission ...{step[1][-12:]} not found"
            loc.first.click()
        elif kind == "upload":
            page.set_input_files("input[type=file]", fixture(step[1]))
        elif kind == "upload_css":
            page.set_input_files(step[1], fixture(step[2]))
        elif kind == "fill_label":
            # The whole label first, as a short one ("Име") is a substring of others ("Имейл");
            # spaces stay unescaped, which Playwright's regex selectors cannot parse
            name = label(lang, step[1])
            pattern = re.sub(r"([.*+?^${}()|\[\]\\/])", r"\\\1", name)
            field = page.get_by_label(re.compile(rf"^\s*{pattern}\s*\*?\s*$"))
            (field if field.count() else page.get_by_label(name, exact=False)).first.fill(step[2])
        elif kind in ("select_label", "select_label_key"):
            name = label(lang, step[1])
            wanted = label(lang, step[2]) if kind == "select_label_key" else step[2]
            # ui/SelectField is a combobox button with a listbox, not a native <select>
            combo = page.get_by_role("combobox", name=re.compile(rf"^\s*{re.escape(name)}"))
            if combo.count():
                # The listbox closes on a page scroll; flush the scroll into view before opening it
                combo.first.scroll_into_view_if_needed()
                page.evaluate("new Promise(requestAnimationFrame)")
                combo.first.click()
                # A plain name matches as a substring; an escaped regex trips on "/" in labels
                option = page.get_by_role("option", name=wanted)
                if not option.count():
                    return f"option '{wanted}' not found"
                option.first.click()
            else:
                page.get_by_label(name, exact=False).first.select_option(label=wanted)
        elif kind == "fill_placeholder":
            page.get_by_placeholder(label(lang, step[1])).first.fill(step[2])
        elif kind == "form_submit":
            # Downloads it triggers (the credentials CSV) are accepted by the context
            form = page.locator("form").nth(step[1])
            form.locator("button[type=submit]").click()
            net.settle()
            if form.locator("[aria-invalid=true]").count():
                return "the form was not submitted: a field is invalid"
            continue
        elif kind == "scroll_end":
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            page.wait_for_timeout(300)
            continue
        elif kind == "press":
            for _ in range(step[2]):
                page.keyboard.press(step[1])
        elif kind == "login_fail":
            # One username per variant: ten failures for one name within ten minutes lock it
            page.locator("input").nth(0).fill(f"no_such_user_{variant.replace('-', '_')}")
            page.locator("input[type=password]").fill("wrong-password")
            page.locator("button[type=submit]").click()
        elif kind == "login_lockout":
            # Failures past the limit for one name lock it; a name per variant keeps them apart
            for _ in range(11):
                page.locator("input").nth(0).fill(f"locked_user_{variant.replace('-', '_')}")
                page.locator("input[type=password]").fill("wrong-password")
                page.locator("button[type=submit]").click()
                net.settle()
        elif kind == "api_edit":

            def edit(route, *_request, change=EDITS[step[2]], args=step[3:]) -> None:
                response = route.fetch()
                if route.request.method != "GET" or not response.ok:
                    route.fulfill(response=response)
                    return
                body = response.json()
                change(body, *args)
                route.fulfill(response=response, json=body)

            page.route(re.compile(step[1]), edit)
            page.reload()
        elif kind == "api_answer":
            page.route(
                re.compile(step[1]),
                lambda route, *_request, status=step[2], body=step[3]: route.fulfill(
                    status=status, json=body
                ),
            )
        elif kind == "reload":
            page.reload()
        elif kind == "login_as":
            c = SEED[step[1]]
            page.locator("input").nth(0).fill(c["user"])
            page.locator("input[type=password]").fill(c["password"])
            page.locator("button[type=submit]").click()
        elif kind == "api_submit":
            csrf = context.request.get(f"{BASE}/api/auth/csrf-token").json()["csrf_token"]
            source = (
                "import pandas as pd\npd.DataFrame({'id': list(range(1, 11)), "
                "'label': [0, 1, 0, 1, 0, 1, 1, 0, 0, 1]}).to_parquet('submission.parquet')\n"
            )
            r = context.request.post(
                f"{BASE}/api/tasks/{step[1]}/submit",
                data={"selected_cells": [{"source": source}]},
                headers={"X-CSRF-Token": csrf},
            )
            if r.status != 202:
                return f"api submit HTTP {r.status}"
        elif kind == "wait":
            page.wait_for_timeout(step[1])
            continue
        net.settle()
    return ""


def selected(phase: str) -> list[tuple]:
    if phase.startswith("only:"):
        keys = set(phase[5:].split(","))
        everything = [
            sc
            for ph in (
                "main",
                "live",
                "actions",
                "frozen",
                "grace",
                "after-grace",
                "archived",
                "ended",
                "final",
            )
            for sc in scenarios_safe(ph)
        ]
        return [sc for sc in everything if f"{sc[0]}--{sc[1]}" in keys]
    return scenarios(phase)


def scenarios_safe(phase: str) -> list[tuple]:
    try:
        return scenarios(phase)
    except KeyError:
        return []


def capture_one(browser, axe, sessions: dict, job: tuple) -> dict:
    """Screenshot one scenario in one variant and return its findings."""
    key, role, path, steps, variant, element = job
    vp_name, lang, theme = variant.split("-")
    context = browser.new_context(
        viewport=VIEWPORTS[vp_name],
        device_scale_factor=PIXEL_RATIO,
        locale=lang,
        accept_downloads=True,
        storage_state=sessions.get(role),
    )
    context.add_init_script(
        f"localStorage.setItem('theme', '{theme}');localStorage.setItem('i18nextLng', '{lang}');"
    )
    page = context.new_page()
    net = Network(page)
    errors: list[str] = []
    page.on("console", lambda m: errors.append(m.text[:300]) if m.type == "error" else None)
    page.on("pageerror", lambda exc: errors.append(f"pageerror: {exc}"[:300]))
    result: dict = {"key": key, "variant": variant, "axe": None}
    try:
        page.goto(f"{BASE}{path}", wait_until="networkidle")
        net.settle()
        # The check loads one user's pages faster than a person; wait out a read limit and reload
        for _ in range(3):
            if not net.retry_after:
                break
            page.wait_for_timeout(net.retry_after * 1000 + 500)
            net.retry_after = 0
            errors.clear()
            page.reload(wait_until="networkidle")
            net.settle()
        try:
            problem = run_steps(page, context, net, steps, lang, variant)
        except Exception as exc:
            problem = f"{type(exc).__name__}: {str(exc)[:200]}"
        shot = str(SHOTS / f"{key}--{variant}.png")
        target = page.locator(element).last if element and element != "viewport" else None
        if element == "viewport":
            page.screenshot(path=shot)
        elif target is not None and target.count():
            # A clip of the full page keeps sticky headers at the top instead of over the element
            box = target.bounding_box()
            scroll = page.evaluate("[window.scrollX, window.scrollY]")
            page.screenshot(
                path=shot,
                full_page=True,
                clip={
                    "x": box["x"] + scroll[0],
                    "y": box["y"] + scroll[1],
                    "width": box["width"],
                    "height": box["height"],
                },
            )
        else:
            page.screenshot(path=shot, full_page=True)
            if target is not None and not problem:
                problem = f"element {element} not found"
        split_shot(Path(shot), vp_name)
        overflow = page.evaluate("document.documentElement.scrollWidth > window.innerWidth + 1")
        if vp_name == "desktop" and lang == "en":
            result["axe"] = (
                theme,
                [
                    {
                        "id": v["id"],
                        "impact": v["impact"],
                        "nodes": len(v["nodes"]),
                        "help": v["help"],
                        "targets": [n["target"] for n in v["nodes"][:3]],
                    }
                    for v in axe.run(page).response["violations"]
                ],
            )
    finally:
        context.close()
    result["findings"] = {
        "console_errors": errors,
        "horizontal_overflow": overflow,
        "step_problem": problem,
    }
    return result


def worker(jobs: queue.Queue, results: queue.Queue, sessions: dict) -> None:
    """Run jobs in a browser of this thread's own (Playwright objects are per thread)."""
    from axe_playwright_python.sync_playwright import Axe

    axe = Axe()
    with sync_playwright() as p:
        browser = p.chromium.launch()
        while True:
            try:
                job = jobs.get_nowait()
            except queue.Empty:
                break
            try:
                results.put(capture_one(browser, axe, sessions, job))
            except Exception as exc:
                # A crash still reports the variant, so the scenario completes
                results.put(
                    {
                        "key": job[0],
                        "variant": job[4],
                        "axe": None,
                        "findings": {
                            "console_errors": [],
                            "horizontal_overflow": False,
                            "step_problem": f"capture failed: {type(exc).__name__}: {exc}"[:300],
                        },
                    }
                )
        browser.close()


def run_jobs(jobs: list[tuple], workers: int, sessions: dict, on_result) -> None:
    """Run jobs on `workers` browsers; with one worker they run in the listed order."""
    if not jobs:
        return
    todo: queue.Queue = queue.Queue()
    for job in jobs:
        todo.put(job)
    results: queue.Queue = queue.Queue()
    threads = [
        threading.Thread(target=worker, args=(todo, results, sessions), daemon=True)
        for _ in range(min(workers, len(jobs)))
    ]
    for t in threads:
        t.start()
    for _ in jobs:
        # No job takes 10 minutes; a silent wait means every browser thread died
        on_result(results.get(timeout=600))
    for t in threads:
        t.join()


def main(phase: str) -> None:
    SHOTS.mkdir(parents=True, exist_ok=True)
    SHEETS.mkdir(parents=True, exist_ok=True)
    PARTS.mkdir(parents=True, exist_ok=True)
    report_path = OUT / "report.json"
    report: dict = json.loads(report_path.read_text()) if report_path.exists() else {}
    chosen = selected(phase)
    with sync_playwright() as p:
        sessions = log_in(p, {sc[0] for sc in chosen})

    remaining: dict[str, int] = {}
    parallel_jobs: list[tuple] = []
    serial_jobs: list[tuple] = []
    for role, name, path, steps, opts in chosen:
        key = f"{role}--{name}"
        variants = opts.get("variants", ALL)
        report[key] = {
            # A re-capture keeps the phase the scenario belongs to
            "phase": report.get(key, {}).get("phase", phase),
            "path": path,
            "steps": [list(x) for x in steps],
            "variants": {},
            "axe": {},
        }
        remaining[key] = len(variants)
        target = serial_jobs if variants == ONE else parallel_jobs
        target += [(key, role, path, steps, v, opts.get("element")) for v in variants]

    def on_result(res: dict) -> None:
        key = res["key"]
        entry = report[key]
        entry["variants"][res["variant"]] = res["findings"]
        if res["axe"]:
            entry["axe"][res["axe"][0]] = res["axe"][1]
        remaining[key] -= 1
        if remaining[key] == 0:
            # Keep the variants in the contact sheet's order
            entry["variants"] = {v: entry["variants"][v] for v in ALL if v in entry["variants"]}
            sheet(key, list(entry["variants"]))
            report_path.write_text(json.dumps(report, indent=2))
            print("done", key, flush=True)  # noqa: T201

    start = time.monotonic()
    run_jobs(parallel_jobs, WORKERS, sessions, on_result)
    run_jobs(serial_jobs, 1, sessions, on_result)
    print(f"phase {phase}: {len(chosen)} scenarios in {time.monotonic() - start:.0f} s")  # noqa: T201
    write_index(report)


def split_shot(shot: Path, vp_name: str) -> None:
    """Cut a page taller than one and a half screens into screen-high parts for full-size review."""
    for old in PARTS.glob(f"{shot.stem}--part*.png"):
        old.unlink()
    img = Image.open(shot)
    step = VIEWPORTS[vp_name]["height"] * PIXEL_RATIO
    if img.height <= step * 3 // 2:
        return
    for n, top in enumerate(range(0, img.height, step), start=1):
        part = img.crop((0, top, img.width, min(img.height, top + step)))
        part.save(PARTS / f"{shot.stem}--part{n}.png")


def sheet(key: str, variants: list[str]) -> None:
    """One contact sheet per scenario: a row per viewport, a column per language and theme."""
    rows: dict[str, list] = {}
    for variant in variants:
        vp_name = variant.split("-")[0]
        shot = SHOTS / f"{key}--{variant}.png"
        if not shot.exists():  # The capture failed before its screenshot
            continue
        img = Image.open(shot)
        img = img.crop(
            (
                0,
                0,
                img.width,
                min(
                    img.height,
                    {"desktop": 1200, "tablet": 1500, "phone": 1600}[vp_name] * PIXEL_RATIO,
                ),
            )
        )
        scale = {"desktop": 520, "tablet": 420, "phone": 300}[vp_name] / img.width
        size = (int(img.width * scale), int(img.height * scale))
        rows.setdefault(vp_name, []).append(
            (variant, img.resize(size, Image.Resampling.LANCZOS))
        )
    if not rows:
        return
    width = max(sum(i.width for _, i in r) + 12 * (len(r) + 1) for r in rows.values())
    height = sum(max(i.height for _, i in r) for r in rows.values()) + 34 * len(rows) + 12
    canvas = Image.new("RGB", (width, height), (120, 120, 120))
    draw = ImageDraw.Draw(canvas)
    y = 12
    for r in rows.values():
        x = 12
        for variant, img in r:
            draw.text((x, y), variant, fill=(255, 255, 255))
            canvas.paste(img, (x, y + 18))
            x += img.width + 12
        y += max(i.height for _, i in r) + 34
    canvas.save(SHEETS / f"{key}.png")


def write_index(report: dict) -> None:
    parts = [
        "<!doctype html><meta charset='utf-8'><title>LavBench visual check</title>",
        "<style>body{font-family:system-ui;margin:16px;background:#f4f4f5;color:#111}"
        "section{background:#fff;border-radius:8px;padding:12px;margin:0 0 20px}"
        "img{max-width:100%;border:1px solid #ccc}nav a{display:inline-block;margin:2px 8px 2px 0}"
        ".bad{color:#b91c1c}.ok{color:#15803d}pre{white-space:pre-wrap;font-size:12px}</style>",
        "<h1>LavBench visual check</h1>",
        f"<p>{len(report)} scenarios. Viewports: desktop 1280 px, tablet 820 px, phone 390 px; "
        "languages: English and Bulgarian; themes: dark and light. axe runs on desktop "
        "English.</p><nav>",
    ]
    parts += [f"<a href='#{html.escape(k)}'>{html.escape(k)}</a>" for k in report]
    parts.append("</nav>")
    for key, entry in report.items():
        errs = {v: d["console_errors"] for v, d in entry["variants"].items() if d["console_errors"]}
        over = [v for v, d in entry["variants"].items() if d["horizontal_overflow"]]
        probs = {v: d["step_problem"] for v, d in entry["variants"].items() if d["step_problem"]}
        axe_lines = [
            f"{theme}: {v['impact']} {v['id']} ({v['nodes']}) {html.escape(v['help'])}"
            for theme, vio in entry["axe"].items()
            for v in vio
        ]
        parts.append(
            f"<section id='{html.escape(key)}'><h2>{html.escape(key)}</h2>"
            f"<p>phase <b>{html.escape(entry['phase'])}</b>, "
            f"<code>{html.escape(entry['path'])}</code>, steps "
            f"<code>{html.escape(json.dumps(entry['steps']))}</code></p>"
        )
        parts.append(
            f"<p class='{'bad' if probs else 'ok'}'>Steps: "
            f"{'all worked' if not probs else html.escape(json.dumps(probs))}</p>"
        )
        parts.append(
            f"<p class='{'bad' if errs else 'ok'}'>Console errors: {len(errs)} variant(s)</p>"
        )
        for v, e in errs.items():
            parts.append(f"<pre>{html.escape(v)}: {html.escape(' | '.join(e))}</pre>")
        parts.append(
            f"<p class='{'bad' if over else 'ok'}'>Horizontal overflow: "
            f"{', '.join(over) or 'none'}</p>"
        )
        parts.append(
            f"<p class='{'bad' if axe_lines else 'ok'}'>axe: {len(axe_lines)} violation(s)</p>"
        )
        if axe_lines:
            parts.append("<pre>" + "\n".join(axe_lines) + "</pre>")
        parts.append(f"<img src='sheets/{html.escape(key)}.png' loading='lazy'><p>")
        for v in entry["variants"]:
            pieces = sorted(
                PARTS.glob(f"{key}--{v}--part*.png"), key=lambda f: int(f.stem.rsplit("part", 1)[1])
            )
            links = "".join(
                f" <a href='parts/{html.escape(f.name)}'>{n}</a>" for n, f in enumerate(pieces, 1)
            )
            parts.append(
                f"<a href='shots/{html.escape(key)}--{v}.png'>{v}</a>"
                + (f" (parts:{links})" if links else "")
                + "<br>"
            )
        parts.append("</p></section>")
    (OUT / "index.html").write_text("\n".join(parts))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "main")
