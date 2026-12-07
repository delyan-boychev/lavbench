# UI visual check

Screenshots every LavBench page and interactive scenario on a real stack, for every role,
at desktop (1280 px), tablet (820 px) and phone (390 px) widths, in English and Bulgarian,
in the dark and light themes. Each screenshot also records:

- browser console and page errors;
- horizontal overflow (the page wider than the viewport);
- whether every scripted step worked (a button or row that could not be found is reported).

axe-core accessibility checks run for each scenario on desktop in English, in both themes.

Run it for every pull request that changes the frontend, and review the contact sheets
before asking for review.

## Requirements

- Docker. The capture runs in an image built from `Dockerfile`: the official
  `mcr.microsoft.com/playwright/python:v1.63.0-noble` image (browsers included) plus the
  packages pinned in `requirements.txt`. `run.sh` builds it; later builds come from the cache.
- A Python on the host with `pandas` and `pyarrow` for the seed and state scripts, for example
  `PYTHON="micromamba run -n lavbench_backend python"`.
- A **throwaway** stack with an evaluation worker. `stack.sh` starts one the way the CI
  `docker-build` job does. The check creates challenges, users and submissions, finalises a
  challenge and archives another, so never run it against data you want to keep.
- A nanoColab the stack's backend reaches. Notebook tasks run in environment images that
  nanoColab builds, so without one the seed stops at its first notebook task. Set
  `NANOCOLAB_API_URL` and its key for the backend and `ENVIRONMENT_REGISTRY` for the worker
  before `stack.sh up`.

## Running

```bash
scripts/ui_check/stack.sh up            # build and start; HTTPS_PORT=8443 if 443 is taken
PYTHON=python3 make ui-check            # the full check, about 20 minutes
scripts/ui_check/stack.sh down          # remove the stack and its volumes
```

For a pull request, capture only the screens it adds or changes: add or update their
scenarios in `capture.py`, then run just those keys (`role--name`) for every role that sees
them. Each key is still captured at all three widths, in both languages and both themes. The
first targeted run seeds the stack; later ones reuse `seed.json` (rebuild changed images
first with `stack.sh up`). Scenarios from the `main` phase need only the seed; the others
need the state their phase sets, so run the full check once for those.

```bash
scripts/ui_check/run.sh --only competitor--submission-platform-error,admin--panel-backups
```

Run the full check when a change touches shared layout, navigation or many pages.

The failing-evaluator alert counts the last 15 minutes, so capture it within 15 minutes of
the seed:

```bash
scripts/ui_check/run.sh --only admin--status-evaluator-failing,jury--status-evaluator-failing
```

The screens of a platform without evaluation workers need the seed first, so restart the
seeded stack with `NOTEBOOK_RUNNER=none` (it keeps the data) and capture them with the same
setting:

```bash
NOTEBOOK_RUNNER=none scripts/ui_check/stack.sh up
NOTEBOOK_RUNNER=none scripts/ui_check/run.sh --only admin--task-create-no-workers,competitor--notebook-runs-unavailable
```

Screenshots run in parallel browsers, 6 by default; set `UI_CHECK_WORKERS` to change that
(1 runs them one at a time). Each role logs in once per phase and its windows share the
session. After each step the check waits until the page has had no open request for 400 ms,
plus 400 ms for transitions; event streams are ignored.

Output goes to `ui-check-output/` (git-ignored, override with `UI_CHECK_OUT`):

| Path | Content |
|---|---|
| `index.html` | One section per scenario: step results, console errors, overflow, axe findings and its contact sheet, with links to every full screenshot |
| `sheets/<role>--<scenario>.png` | Contact sheet: a row per viewport, a column per language and theme |
| `shots/<role>--<scenario>--<viewport>-<lang>-<theme>.png` | Full-page screenshots at twice the CSS pixels |
| `parts/<shot>--part<n>.png` | A page taller than one and a half screens, cut into screen-high parts |
| `report.json` | The same results, machine-readable |

The seed gives each competition its environment (exact pins of pandas and pyarrow) and waits
for nanoColab to build the image before the first notebook run. It also adds two competitions
with workspaces (the `ws_competitor`, `ws_practice_competitor` and `ws_jury` roles), publishes
one stage and opens a workspace in it, waiting up to 10 minutes for nanoColab at each of those
steps.

## Phases

`run.sh` seeds the stack (`seed.py`), then alternates state changes (`states.py`) and
capture phases (`capture.py`):

| Phase | State before it | Covers |
|---|---|---|
| `main` | seeded | login and its errors, keyboard focus, every competitor page, the cell picker and an oversized notebook, completed, failed and platform-error submissions, leaderboards and their tabs, a leaderboard of two pages (the own row pinned from page 2, the jump to it, staff paging), the audit log paged, docs per role, empty states, every admin and jury tab, task create and edit (all form tabs, both evaluation modes and the locked mode), the file-task submit card, the invalid-labels refusal in the upload list, the Hugging Face data section (empty, a picked ZIP, stored data, locked after publish) and the competitor's HF folder list, file submissions with their downloads, stage create and edit modals, user edit, bulk reset prompt, manual points modal (on a task tab, where grading happens), a manual-points change in the audit log, a two-competition jury's competitor list for each selected competition, the refused late test stage |
| `live` | a long-running submission | live log streaming, the admin kill button and its confirmation, the queue with a running item |
| `actions` | (runs once each) | final selection saved, manual points saved, backup created, competitor registered, CSV import, leaderboard updating live over SSE |
| `frozen` | emergency freeze on | frozen challenge, submit blocked |
| `grace` | stage deadline just passed, a submission made in grace | the grace timer, the grace submission in the list, and the staff list with the grace badge and no Finalize (jury) |
| `archived` | empty challenge archived (runs while the grace window closes) | login refused for its competitor |
| `after-grace` | grace window over | the grace submission still viewable, submission closed after the deadline, the stage finalize modal (jury; the admin sees no Finalize) |
| `ended` | the jury's points entered, the stage final with results revealed, the challenge ended and its grace over | the challenge finalize modal (jury), the ended challenge, stage results revealed to competitors, private stage scores for the jury |
| `final` | challenge finalised, results revealed | final leaderboards (private scores visible to the jury), locked submissions, read-only manual points, the staff list with the published results (admin, jury) |

## Reviewing

Open `index.html`. For each scenario check, in this order:

1. **Steps:** "all worked". A failed step means the screenshot does not show the intended state.
2. **Console errors:** none, except the expected `401` responses on the login page (the
   session probe and the failed login) and the `413` of the oversized notebook.
3. **Horizontal overflow:** none.
4. **The contact sheet:** an overview only; the state matches the scenario name in every variant.
5. **Each variant at full size:** open its screenshot, or its parts when the page is taller
   than one and a half screens (a tall page shrinks to fit when opened whole). Text fits in both
   languages, both themes are readable, nothing overlaps or is cut off.
6. **axe:** new violations on elements your change added.

## Adding a scenario

Scenarios live in `capture.py` `scenarios()`, per phase, as
`(role, name, path, steps, options)`:

- `role`: `anonymous`, `competitor` (or `competitor2`, `competitor3`), `empty_competitor`,
  `limit_competitor` and `tied_competitor` (the two-runs-a-day drill), `crowd_competitor`
  and `crowd_jury` (a leaderboard of 122 rows, where the competitor ranks last, on page 2),
  `jury` or `admin`;
- `path`: where the browser starts;
- `options`: `{"variants": ONE}` for steps that change data, so they run once. These run
  one at a time, in the listed order, after the phase's other scenarios. `{"element":
  selector}` saves only the last matching element instead of the full page, for screens that
  sit below the contact sheet's crop.

Steps:

| Step | Does |
|---|---|
| `("button", key)` | Click the first visible button whose text starts with the translation of `key`; opens the phone menu if needed (`button_last` takes the last match) |
| `("button_in", text, key)` | Click the button labelled `key` inside the row that contains `text`, for labels shared by several buttons |
| `("text", text)` / `("text_key", key)` | Click the first element containing the text |
| `("title", key)` | Click the element whose `title` is the translation of `key` |
| `("sub", submission_id)` | Click the submission row with that id |
| `("upload", "notebook" \| "oversized")` / `("upload_css", selector, file)` | Set a file input (`"evaluator"` is the tool's invalid evaluator script) |
| `("fill_label", key, value)` / `("fill_placeholder", key, value)` | Fill a form field |
| `("select_label", key, option)` | Open the dropdown labelled `key` (a `ui/SelectField` or a native select) and pick the option whose text contains `option` |
| `("select_label_key", key, option_key)` | The same, with the option given as a translation key, for options whose text differs by language |
| `("form_submit", index)` | Submit the n-th form on the page; reported as failed when a field is left invalid |
| `("press", key, times)` | Press a key, for example `Tab` for focus states |
| `("login_fail",)` / `("login_as", seed_key)` | Use the login form |
| `("login_lockout",)` | Fail the login until the name is locked out |
| `("api_submit", task_id)` | Submit a correct solution through the API as the scenario's user |
| `("api_edit", url_regex, edit, *args)` | Pass matching API calls on, change the JSON answer of a successful GET in place with `EDITS[edit]` (given any `args`) and reload, for states the seed does not produce: a task problem, an anonymous competitor, `session_ends_in` (seconds, the expiry warning), `build_states` (unpublished environment builds building, failed and waiting), `notebook_runs_off` (a platform that cannot run notebooks) |
| `("api_answer", url_regex, status, body)` | Answer matching API calls without the server, for errors and for actions that would change seeded accounts |
| `("reload",)` | Reload the page, for example after an `api_answer` for `/api/auth/me` |
| `("wait", ms)` | Wait a fixed time, for example for a log to stream (other steps wait for the network) |

Labels come from the locale files, so a scenario works in both languages. A new seeded object
goes in `seed.py`; a new state change goes in `states.py` and `run.sh`.
