# AGENTS.md — LavBench

Rules, patterns, and practices for working on this project efficiently.

---

## Agent Workflow Rules

### Subagent Delegation

When a task involves **3+ distinct conceptual steps** or requires searching multiple files, **delegate to a subagent**:

| Task type | When | Subagent |
|---|---|---|
| Bulk file edits (5+ files) | Always | `general` |
| Searching patterns across codebase | Always | `explore` |
| Reading multiple files for context | >3 files | `explore` |
| Running test suites / lint checks | Always (in parallel) | — (use `bash` directly) |
| Multi-step refactoring | Touching >2 files | `general` |

**Rules:**
1. Launch subagents **in parallel** when work is independent
2. Give subagents a clear **return contract** — exactly what info to return
3. Never duplicate work after delegating
4. Verify subagent results by running tests/lint after merging
5. For `explore` subagents, specify depth: `"quick"` / `"medium"` / `"very thorough"`
6. Do **NOT** delegate single reads, edits, or greps — do them directly
7. Every implementation brief requires the **Code Quality** section below, and asks for a report of what was checked, simplified and removed

### Commits, branches and pull requests
- One branch per pull request, cut from the current `main`. Never push to `main`; the maintainer merges, agents never merge.
- Conventional commit messages (`fix:`, `feat(scope):`, `docs:`, `test:`, `chore:`), explaining why in the body.
- No AI attribution in commits or pull requests (no `Co-Authored-By` or "Generated with" lines) and no emojis anywhere: commits, pull request descriptions, docs, comments.
- Markdown- or RST-only changes need only the docs build (`make docs`) and, for Bulgarian docs, `translate_gemini.py --check`; the code test suites are not needed.

---

## Project Structure

```
lavbench/
├── AGENTS.md
├── Makefile
├── docker-compose.yml
├── scripts/                           # Deployment & setup scripts
├── backend/
│   ├── app.py                         # Flask factory, blueprint registration, error handlers
│   ├── alembic.ini                    # Alembic configuration (run from backend/)
│   ├── config/                        # Config (__init__), logging (log_config), pytest fixtures (conftest)
│   ├── models/                        # SQLAlchemy models (challenge, task, submission, user, stage...)
│   ├── migrations/                    # Alembic environment and reviewed schema revisions
│   ├── schemas/                       # Pydantic v2 validation schemas
│   │   ├── __init__.py                # _format_validation_error_for_response (spectree before-handler)
│   │   ├── exceptions.py              # SchemaError(code, message)
│   │   ├── responses/                 # Pydantic response models (10 domain files)
│   │   ├── common.py                  # Shared validators (_parse_datetime_strict)
│   │   └── admin.py, auth.py, challenge.py, task.py, submission.py, leaderboard.py, stage.py
│   ├── routes/                        # Flask blueprints
│   ├── services/                      # Business logic
│   │   └── evaluation/                # Parquet evaluation engine (metrics, validation, engine)
│   ├── tasks/                         # Celery app (__init__) + beat schedule
│   │   └── task_modules/              # Submission runner, environment image pull, system
│   ├── utils/                         # Helpers (error_utils, worker_utils, sse_utils, cache_utils, auth_utils, wsgi, spec...)
│   ├── scripts/                       # Migration, lint & maintenance (migrate.py, checks, setup-admin.py)
│   └── tests/                         # pytest (config/conftest.py: client, auth, model fixtures)
├── frontend/
│   ├── src/
│   │   ├── components/, pages/, services/, context/, hooks/
│   │   └── types/api.d.ts             # Auto-generated from OpenAPI
│   ├── scripts/check_translations.py  # i18n key parity checker
│   └── public/locales/{en,bg}/translation.json  # always symmetrical
├── guides/                            # User docs (admin, competitor, jury — en/bg)
├── docs/                              # Sphinx documentation
├── .github/workflows/ci.yml
└── CONTRIBUTING.md
```

---

## Backend Layout & Canonical Imports

The backend is packaged: **no top-level `*_utils.py`, `config.py`, or `task_modules/`**. Every helper lives in a package, and there is exactly one canonical import form for each module.

### Canonical module map

| Concern | Path | Import form |
|---|---|---|
| Flask app factory | `backend/app.py` | `from app import create_app` |
| Config (env vars) | `backend/config/__init__.py` | `from config import Config` |
| Logging setup | `backend/config/log_config.py` | `from config.log_config import setup_logging` |
| Pytest fixtures | `backend/config/conftest.py` | — (auto-loaded; root `backend/conftest.py` shim bootstraps env vars first) |
| Celery app + beat | `backend/tasks/__init__.py` | `from tasks import celery` (task names `tasks.execute_submission`, `tasks.score_submission`, ...) |
| Runner / environment image / system | `backend/tasks/task_modules/` | `from tasks.task_modules.X import ...` |
| API errors | `backend/utils/error_utils.py` | `from utils.error_utils import err` |
| Auth (JWT, cookies, roles) | `backend/utils/auth_utils.py` | `from utils.auth_utils import login_required, role_required` |
| Worker / sandbox helpers | `backend/utils/worker_utils.py` | `from utils.worker_utils import ...` |
| SSE pub/sub | `backend/utils/sse_utils.py` | `from utils.sse_utils import publish_submission_log_batch` |
| Redis cache / locks | `backend/utils/cache_utils.py` | `from utils.cache_utils import ...` |
| WSGI entrypoint | `backend/utils/wsgi.py` | gunicorn target `utils.wsgi:app` |
| OpenAPI spec (spectree) | `backend/utils/spec.py` | `from utils.spec import api` |
| Evaluation engine | `backend/services/evaluation/` | `from services.evaluation import evaluate_predictions` |
| Score step (server-side) | `backend/services/scoring.py` | `from services.scoring import run_score_step, send_score_job` |
| Notebook runner (`NOTEBOOK_RUNNER`) | `backend/services/execution.py` | `from services.execution import notebook_runner` |
| Admin bootstrap | `backend/scripts/setup-admin.py` | `python scripts/setup-admin.py` (or `/app/scripts/setup-admin.py` in Docker) |

`backend/utils/` also holds small helpers: `access.py`, `audit.py`, `cache.py`, `cache_helpers.py`, `client_ip.py`, `competitor.py`, `dates.py`, `files.py`, `image_digest.py` (the digest-pinned image reference), `ipynb.py`, `json_utils.py`, `metadata.py`, `pagination.py`, `request_helpers.py`, `sse.py`, `streaming.py`, `text.py` (transliteration, task folder names, download file names), `version.py`.

### Forbidden legacy patterns

Never reintroduce these (they broke the packaging twice):

- ❌ `backend/error_utils.py` / top-level `*_utils.py` → ✅ `backend/utils/*.py`
- ❌ `from error_utils import err` → ✅ `from utils.error_utils import err`
- ❌ `backend/config.py` / `from config import ...` at top level → ✅ `backend/config/__init__.py` (import stays `from config import Config`)
- ❌ `backend/log_config.py` / `from log_config import ...` → ✅ `from config.log_config import ...`
- ❌ `backend/setup-admin.py` / `python setup-admin.py` → ✅ `python scripts/setup-admin.py`
- ❌ `backend/wsgi.py` / gunicorn `wsgi:app` → ✅ `utils.wsgi:app`
- ❌ `backend/tasks.py` / `tasks.py` at top level → ✅ `backend/tasks/__init__.py`
- ❌ `backend/task_modules/` → ✅ `backend/tasks/task_modules/`
- ❌ test patch targets like `patch("worker_utils.…")` / `patch("sse_utils.…")` → ✅ `patch("utils.worker_utils.…")`, `patch("utils.sse_utils.…")`
- ❌ `import worker_utils as wu` → ✅ `import utils.worker_utils as wu`
- ❌ old paths in CI/Docker: `/app/setup-admin.py`, `wsgi:app` → `/app/scripts/setup-admin.py`, `utils.wsgi:app`
- ❌ `backend/evaluation_engine.py` / `from evaluation_engine import ...` → ✅ `backend/services/evaluation/` / `from services.evaluation import ...`
- ❌ `backend/spec.py` / `from spec import api` → ✅ `backend/utils/spec.py` / `from utils.spec import api`

**Straggler sweep** before committing backend changes:

```bash
cd backend && rg -n "from (error_utils|worker_utils|sse_utils|cache_utils|log_config|version|spec|evaluation_engine) import|import evaluation_engine\b|patch\(\"(error_utils|worker_utils|sse_utils|cache_utils|log_config|version)\." --glob '*.py' .
```

### Database migration policy

- Schema changes require an Alembic revision in `backend/migrations/versions/`; never rely on `db.create_all()` in an application process.
- Run `python scripts/migrate.py` from `backend/` before starting the API or workers; it runs `alembic upgrade head` under an advisory lock. Compose enforces this through its one-shot `migrate` service.
- Application startup verifies the PostgreSQL revision and refuses to serve against an outdated or unversioned schema.
- Revisions are schema-only and linear: nothing is deployed yet, so there are no data migrations or backfills. Keep model and migration changes in the same pull request.
- `tests/test_migrations_pytest.py` upgrades a fresh database to head and compares it with the models (`compare_metadata`); a model change without a revision fails that test. `migrations/env.py` sets `render_as_batch=True`, so autogenerated changes also run on SQLite.

### Running the app

```bash
flask run (via app.py)                 # API server
celery -A tasks.celery worker          # worker
WORKER_ROLE=score celery -A tasks.celery worker -Q score   # score worker (compose: celery_score)
celery -A tasks.celery beat            # beat scheduler
gunicorn "utils.wsgi:app" ...          # production (see backend/Dockerfile)
```

---

## Environment & CI

### Setup
```
micromamba create -n lavbench_backend python=3.12
micromamba run -n lavbench_backend pip install -r backend/requirements.txt -r backend/dev-requirements.txt
cd frontend && npm ci
make dev   # or: flask on :5001 + vite on :5173
```

### CI Checks (run all before pushing)
```
# Backend (pytest needs a Redis; see Testing)
cd backend
ruff check .
ruff format --check .
python scripts/check_error_codes.py
python scripts/check_comments.py
mypy . --no-incremental
micromamba run -n lavbench_backend pytest tests -n auto -q

# Frontend
cd frontend
npm run lint
npm run format:check
npm run test
npm run check-types
python scripts/check_translations.py

# Docs and Bulgarian terminology (when docs, guides or locale files change)
make docs
python3 scripts/translate_gemini.py --check

# Dependencies (when requirements or package.json change)
pip-audit -r backend/requirements.txt
pip-audit -r backend/dev-requirements.txt
pip-audit -r backend/evaluator-requirements.txt
cd frontend && npm run audit:security
```

Depending on the change, also:
- **Endpoints or schemas:** regenerate `frontend/src/types/api.d.ts` and `docs/source/api/spec.json` (see "Add a New Route"); CI fails on drift.
- **Backend behaviour, workers, nginx or compose:** run the full-stack smoke on a throwaway stack: `scripts/ui_check/stack.sh up`, then `SMOKE_EVALUATE=1 python3 scripts/api_smoke_test.py` (the worker-contract section also takes `SMOKE_WORKER_KEY` and `SMOKE_WORKER_ID`, as in the CI `docker-build` job).
- **Frontend:** capture only the screens the change adds or modifies, for every role that sees them, at every viewport, in both languages and both themes: add or update their scenarios in `scripts/ui_check/capture.py`, run `scripts/ui_check/run.sh --only role--scenario[,...]` on that stack and review each variant at full size, from `shots/` or, for a tall page, its screen-high `parts/` (the contact sheets are an overview only; `scripts/ui_check/README.md`). Run the full `make ui-check` (about 20 minutes) only when shared layout, navigation or many pages change.

### CI Pipeline
| Job | What it runs |
|---|---|
| `backend-tests` | `pytest -n auto --timeout=120 --cov`, run from `backend/` so `fail_under = 70` in `backend/pyproject.toml` applies |
| `backend-lint` | `ruff check`, `ruff format --check`, `check_error_codes.py` |
| `comment-style` | `check_comments.py` (advisory — never a required check) |
| `frontend-comment-style` | `npm run lint:comments` (advisory — never a required check) |
| `backend-types` | `mypy backend/ --no-incremental` |
| `dependency-security` | `pip-audit` on the three backend locks (`requirements.txt`, `dev-requirements.txt`, `evaluator-requirements.txt`), `npm run audit:security`, and a Trivy repository scan |
| `frontend-lint` | `npm run lint` |
| `frontend-format` | `npm run format:check` |
| `frontend-tests` | `npm run test:coverage` |
| `translations-check` | `json.tool` + `check_translations.py` |
| `frontend-types` | `npm run check-types` (tsc --noEmit) |
| `docker-build` | Image builds with Trivy scans, `docker compose up`, an evaluation worker, `scripts/api_smoke_test.py` with evaluation, then the `api.d.ts` and `docs/source/api` drift gates |
| `docs-build` | Sphinx `make html` |
| `nanocolab-contract` | Fails when `backend/tests/contracts/nanocolab-v1.openapi.json` differs from the contract on nanoColab's `dev` (`check_nanocolab_contract.py`, order-insensitive); skips with a notice without the `NANOCOLAB_CONTRACT_TOKEN` secret (CONTRIBUTING.md); advisory, never a required check |
| `workflow-security` | `zizmor` on the workflows and `dependabot.yml`; actions are pinned by commit SHA with the version as a comment, and every workflow starts from `permissions: contents: read` |

### Pre-commit hooks
`.pre-commit-config.yaml` runs `ruff check`, `ruff format --check` and `mypy` from `backend/` through the `lavbench_backend` micromamba env, and `prettier --write` on staged frontend files. The hooks need that env; CI runs the same checks.

---

## Pydantic Schema Validation

### Request Validation — spectree `@api.validate`
```python
from utils.spec import api
from schemas.challenge import CreateChallengeSchema
from schemas.responses.challenge import ChallengeResponse

@api.validate(json=CreateChallengeSchema, resp=Response(HTTP_201=ChallengeResponse))
def create_challenge(json: CreateChallengeSchema):
    ...
```

### Response Validation (always on)
spectree 2.0.1 **always validates responses** when `resp=` is specified — no opt-out flag exists. Every route with `resp=Response(...)` validates at runtime.

### Key Rules
- Request body → `json: SomeSchema` parameter (validated model object, access fields directly)
- Query params → `query: QueryModel` parameter
- Validation failure returns `422` with specific error code (e.g. `ERR_INVALID_TIMEZONE`)
- `_format_validation_error_for_response` in `schemas/__init__.py` extracts `SchemaError` from Pydantic's `ctx["error"]`; falls back to `ERR_VALIDATION`
- `SchemaError(code, message)` base class is `ValueError` — raise in `@field_validator` and `@model_validator`

### SchemaError
```python
# schemas/exceptions.py
class SchemaError(ValueError):
    def __init__(self, code: str, message: str = ""): ...
```

### Form Data Coercion
Form fields arrive as strings. Each schema defines `@field_validator(mode="before")` helpers:
```python
@field_validator("ban_magic_commands", mode="before")
@classmethod
def _coerce_bool(cls, v):
    if isinstance(v, str):
        return v.lower() in ("true", "1", "yes")
    return v

@field_validator("time_limit_sec", mode="before")
@classmethod
def _coerce_int(cls, v):
    if v is None or v == "":
        return None
    return int(v)
```

### Fully Parsed Fields (routes receive native types, not strings)
- `start_time`, `end_time` → `datetime` (via `_parse_datetime_strict` in `schemas/common.py`)
- `hf_datasets`, `hf_models` → `list[str]` (via `_validate_hf_json_list` in `schemas/task.py`)
- `metrics_config` → `dict` (via `_validate_metrics_config` in `schemas/task.py`)
- Route handlers never parse these again (no `datetime.fromisoformat()` or `json.loads()`)

---

## Route Patterns

### CREATE
```python
@challenges_bp.route("", methods=["POST"])
@role_required(["admin"])
@api.validate(json=CreateChallengeSchema, resp=Response(HTTP_201=ChallengeResponse))
def create_challenge(json: CreateChallengeSchema):
    challenge = Challenge(title=json.title, description=json.description)
    db.session.add(challenge)
    db.session.commit()
    return challenge.to_dict(), 201
```

### PATCH (use `model_fields_set`)
```python
@challenges_bp.route("/<uuid:challenge_id>", methods=["PUT"])
@role_required(["admin"])
@api.validate(json=UpdateChallengeSchema, resp=Response(HTTP_200=ChallengeResponse))
def update_challenge(challenge_id, json: UpdateChallengeSchema):
    challenge = db.get_or_404(Challenge, challenge_id)
    fields = json.model_fields_set
    if "title" in fields:
        challenge.title = json.title
    if "description" in fields:
        challenge.description = json.description
    db.session.commit()
    return challenge.to_dict()
```

### Auth Decorator Order
```python
@login_required                            # JWT cookie required
@role_required(["admin", "jury"])          # Role check
@rate_limit(max_requests=10, window_seconds=60)
@api.validate(json=SomeSchema, resp=Response(HTTP_200=SomeResponse))
def handler(json: SomeSchema): ...
```

---

## Error Handling

### Route Errors — use `err()`
```python
from utils.error_utils import err
return err("ERR_SOME_CODE", 400)                        # Default message
return err("ERR_SOME_CODE", 403, message="Custom msg")  # Override
```
Response: `{"error": "<message>", "code": "ERR_*"}` (no `key` field). Frontend does `t('api.' + data.code, data.error)`.

### Schema Validator Errors — use `SchemaError`
```python
# In a @field_validator or @model_validator
raise SchemaError("ERR_SPECIFIC_CODE", "Human-readable message")
```
This produces the same `{"error": "...", "code": "ERR_SPECIFIC_CODE"}` response shape via `_validation_error`.

### Status codes and extra fields
- **Too large:** 413, with the real limit in the message and a `limit` field, e.g. `err("ERR_FILE_TOO_LARGE", 413, message=f"... {format_size(limit)} ...", limit=format_size(limit))`. The locale text uses `{{limit}}`, which `useApiError` fills in.
- **Rate limits:** 429 with a `Retry-After` header: `with_retry_after(err("ERR_RATE_LIMITED", 429), seconds)`.
- **Reasons, not English:** a refusal whose explanation the server writes in English sends a machine `reason` (plus values such as `file`, `rows`, `count`) next to the English `detail`; the locale text uses `{{reason}}`, and `useApiError` fills it from `api_reasons.<reason>` in both locales. `detail` stays for logs and as a fallback.
- **Frontend:** show API errors only through the `useApiError` hook (`showApiError(data, fallbackKey)`), never a local `t('api.' + code)` copy, so extra fields are interpolated everywhere.

### Error Code Rules (enforced by `check_error_codes.py`)
1. Every `ERR_*` must be defined in `DEFAULT_ERROR_MESSAGES` in `utils/error_utils.py`
2. Every code must be referenced by ≥1 `err()` or `SchemaError()` call
3. Every code must have `api.ERR_*` translation key in both `en` and `bg` locale files
4. No orphaned `api.ERR_*` keys in translation files
5. No `jsonify({"error": ...})` — must use `err()` or `SchemaError`
6. `err()` first arg must be a string literal `ERR_[A-Z0-9_]+`
7. `check_error_codes.py` scans `routes`, `schemas`, `services`, `utils`, `tasks/task_modules` and `scripts` recursively, for `err()`, `SchemaError()` and `_validate_hf_json_list(err_code=...)`

---

## Testing

### Backend
```bash
# All tests in parallel
micromamba run -n lavbench_backend pytest tests -n auto -q

# Single test
micromamba run -n lavbench_backend pytest tests/test_auth_routes_pytest.py -v
micromamba run -n lavbench_backend pytest tests/test_exceptions_pytest.py::TestClass::test_method -x --tb=long
```

**Key fixtures** from `config/conftest.py`: `app`, `client`, `db_session`, `redis_flush`, `auth_headers` (a helper: `auth_headers(token)`), `csrf_headers`, `create_user`, `tokens` (`tokens.admin`, `tokens.competitor`, `tokens.other`; create a jury user with `create_user(role="jury")` and `generate_token`), `sample_challenge`, `sample_future_challenge`, `archived_challenge`, `sample_task`, `sample_stage`, `sample_competitor`, `sample_other_competitor`, `sample_admin`, `sample_submission`

**Conventions:**
- One test file per route module (`test_X_routes_pytest.py`)
- Assert status code + error code: `assert resp.status_code == 422` / `assert resp.get_json()["code"] == "ERR_VALIDATION"`
- `selected_cells` must be `list[dict]`: `[{"source": "print(1)"}]`, not `["print(1)"]`
- An uploaded evaluator runs its self-test (`CUSTOM_EVALUATOR_PYTHON` is the test interpreter), so fixtures need a working `def evaluate(submission, labels, options): return {...}`; file submissions dispatch through `tasks.score_submission.apply_async`, notebooks through `tasks.execute_submission.apply_async`
- The database is `sqlite:///:memory:`, but the suite needs a **Redis** at `CELERY_BROKER_URL` (each xdist worker uses its own database index). Without one, cache- and lock-dependent tests pass vacuously or fail. Redis has 16 databases and workers `gw0`-`gw14` get databases 1-15, so keep `-n` at 15 or below; more workers share database 15 and flake.

### Frontend
```bash
npm run test                # vitest
npm run test:coverage
npm run check-types         # tsc --noEmit
```

- Render with `renderWithProviders` from `src/test-utils.jsx` (query client, theme, notifications and challenges providers).
- Tests mock the service modules with `vi.mock`. The MSW server in `setupTests.js` only serves the English locale file; there are no API request handlers to keep in step with the routes.
- `react-i18next` is mocked in `setupTests.js` to resolve keys from the English locale file (including `_one` / `_other` plurals), so assert on English text.
- To assert on toasts, mock the context while keeping its provider: `vi.mock('.../context/NotificationsContext', async (importOriginal) => ({ ...(await importOriginal()), useNotifications: () => ({ showToast: mockShowToast, confirm: vi.fn() }) }))`.

---

## Linting

### Ruff (backend)
```
line-length: 100
Rules: E, F, I, N, W, UP, B, SIM, S, A, T, C4, RUF, PERF, LOG
Per-file: tests/** and conftest.py → S101, S105-S108, T201, PERF; check scripts → T201; utils/text.py → RUF001 (intentional Cyrillic→Latin transliteration)
```

### Frontend
```
npm run format          # Prettier write
npm run format:check    # Prettier check
npm run lint            # ESLint
npm run lint:comments   # Advisory comment-style checks (eslint.comments.config.js)
```

### Comment style (`check_comments.py`)
`backend/scripts/check_comments.py` enforces the comment conventions below (exit 1 on violations, warnings exit 0):
- Module docstring required in every `.py` module (first statement, one-line summary)
- `# ` space after the hash; no decorative divider banners (`# ===`, `# ═══`, ...) — use `# ── Title ──`
- No commented-out code; no bare `# noqa` (always `# noqa: CODE`); `# TODO: <imperative> ...` format
- Warnings: comments should start with a capital letter and not end with a period
- Run: `python scripts/check_comments.py` (defaults to the whole backend, or pass explicit files)

---

## Code Quality

Every change meets these rules. Before opening a pull request, read the whole diff once as a reviewer against them.

### Efficiency
- Size every path for a contest of about 2,000 students acting at once.
- No N+1 queries: load related rows in one query (`selectinload`, a join or an `IN` list), never one per row in a loop.
- One batched call instead of one per item to the database, Redis, nanoColab or Docker; every read, loop and page has a bound.
- Work that does not change per request (clients, compiled patterns, parsed settings) is done once, not on every call.
- Polling multiplies by every open page: live views use the signal-only SSE and refetch pattern, not new timers.

### Simplicity
- The smallest design that solves the whole problem; prefer deleting code to adding it.
- No new layer, flag, setting, abstraction or fallback without a present need. A setting exists only when deployments really differ.
- Short functions that do one thing, and names that say what a thing is. A boolean parameter that switches a function between two behaviours becomes two functions.
- Use the established standard or a library feature before inventing a mechanism.

### Design
- One owner per concern: one module or class owns each rule, state and side effect behind a small interface, and everything else calls it (see the "One ..." rules in Important Gotchas).
- A class where it owns state and behaviour (a client with its connection pool, a model); plain functions for stateless logic. No god-functions.
- Routes stay thin: validate, check access, call a service, shape the response. Business rules live in `services/`.

### No dead code
- A change deletes everything it replaces in the same pull request: code paths, settings and their `.env.example` lines, `ERR_*` codes with their locale keys, translation keys, tests, docs and scripts.
- Nothing is deployed yet, so no compatibility shims, unused parameters or code kept for later.
- Before a pull request, check for leftovers: ruff flags unused imports and variables, `check_error_codes.py` unused `ERR_*` codes and `check_translations.py` orphaned keys; for every function, class, component, setting or file the change replaced, search for its remaining references (`rg -w <name>`).

### Fixes
- Fix the root cause. No sleeps, extra retries, broad `except`, special cases or hidden UI that mask a problem; a retry is only for a genuinely transient failure, bounded and logged.
- A bug fix comes with a test that fails without it, and its commit body says what was wrong and why the fix belongs where it is.
- A fix that needs a product or design decision stops and asks the maintainer, with options and a recommendation.

---

## Code Style & Conventions

### Comments & docstrings
- **Every module needs a one-line summary docstring** as its first statement (`"""Describe the module."""`); skip only for empty `__init__.py` files
- Function docstrings: optional one-liner (`"""Short summary."""`); no argument lists unless they add value
- Inline comments explain **why**, not what — `# ` + capitalized sentence, no trailing period
- Section dividers: `# ── Title ──` (U+2500 `─`, at least 3 dashes on each side). Forbidden styles: `# ===`, `# ---`, `# ═══`, `# ░░`, `# ██`, `# ****`, and box banners
- Never leave commented-out code in the tree
- Lint pragmas keep their codes: `# noqa: CODE`, `# type: ignore[code]`; bare `# noqa` is forbidden
- TODOs must be actionable: `# TODO: <imperative> ...` (e.g. `# TODO: add pagination to this endpoint`)
- Security comments (e.g. about key derivation, sandbox flags) stay — they document intent
- Never duplicate translation keys/values in comments

### Naming
- Python: `snake_case` functions/vars, `PascalCase` classes, `UPPER_SNAKE_CASE` constants, `_private` for internals
- Modules `snake_case`; test files `test_<module>_pytest.py`
- SQLAlchemy models: singular `PascalCase` (in `backend/models/`)
- Blueprints: `<name>_bp`; Pydantic schemas: `<Verb>Schema` for requests, `<Domain>Response` for responses

### General
- `from __future__ import annotations` at the top of every file **except** `backend/models/*` (PEP 563 breaks Annotated Declarative Table)
- Full type annotations — `mypy --strict` must pass with 0 errors
- No bare `except:`; no `print()` in source (use `logger`; tests/scripts add `# noqa: T201`)
- f-strings over `%`; timestamps via `utils.dates.utcnow()`
- Errors only via `err()` or `SchemaError` (see Error Handling); import sorting per ruff `I` rules
- Formatting: line length 100, double quotes, 4-space indent (ruff format enforces)
- Logging: `logger.info("... %s", value)` — never f-strings in log format strings

### Frontend components (reuse first)
- **Use the shared primitives in `frontend/src/components/ui/`** before writing markup: `Button`, `Badge` (every status label), `FormView` (every create or edit form), `Modal`, `InputField`, `SelectField`, `ToggleField`, `Pagination`, `Notice` (every inline info, warning or error box), `EmptyState`, `QueryErrorState`, `LoadingIndicator`, `Skeleton`, `FileDropZone` / `FileUploader` (every file pick or drop), `MarkdownComponents`.
- **One form pattern:** a create or edit form with two or more fields renders through `FormView`, which takes the place of the list in the content area (never below it, never in a `Modal`). It scrolls to its top and focuses the first field, focuses the first invalid field on a failed save (pass server and client field errors as `errors`, from `useFieldErrors`), asks before discarding when `dirty` (also on admin tab switches and page unload) and returns the focus to the trigger marked `data-return-id`. Always-open forms use it with `showBack={false}`. `Modal` and `confirm()` are only for confirmations and single choices. Shared field groups live in `components/admin/`: `PersonFields` (a person's name, school details, competition and anonymity) and `CompetitionFields` (a competition's settings).
- **Content that appears away from its trigger** (a viewer below a list, details below a sidebar on one column) is brought into view with `useReveal` / `utils/reveal.js`, not ad-hoc `scrollIntoView` calls.
- **Extract on the second copy:** when the same markup or logic appears a second time, move it into `components/ui/` (markup), `hooks/` (stateful logic, e.g. `useApiError`) or `utils/` (pure helpers, e.g. `credentialsCsv`, `download`), and switch the first copy to it in the same change.
- **One rule, one place:** a business rule the backend enforces (score visibility, quotas, deadlines) is not re-implemented in components; render what the API returns, and keep any unavoidable client-side check in one helper.
- **Styling:** reuse the existing Tailwind classes and `index.css` component classes, which the light theme overrides; never hard-code new colours that have no light-theme override.
- **Every new component** comes with a test in its `__tests__/` folder, and every new string with keys in both locales.
- **See it rendered:** capture the added or changed screens with the UI check (`run.sh --only`, see CI Checks) for every role that sees them, every viewport, language and theme, and review them at full size.

---

## Documentation

Behaviour changes update the docs in the same pull request, in English and Bulgarian. One home per topic:

| Topic | Home |
|---|---|
| Admin, jury and competitor flows | `guides/{en,bg}/*_guide.md` |
| Architecture, pipeline, sandbox, workers | `docs/source/architecture.md` (bg: `docs/source/bg/architecture.md`) |
| Environment variables | `.env.example` (README lists only the required secrets) |
| nanoColab integration contract | `docs/source/ops/nanocolab-integration.md` (English only) |
| Contributor workflow | `CONTRIBUTING.md`; agent rules here in `AGENTS.md` |
| Visual check | `scripts/ui_check/README.md` |
| API reference | generated: `docs/source/api/spec.json`, `frontend/src/types/api.d.ts` |

---

## Translation System (i18n)

- `frontend/public/locales/{en,bg}/translation.json` — **always symmetrical** (same keys in both)
- Dot-notation keys: `section.subsection.key`
- Backend `ERR_*` codes under `api.ERR_*` namespace
- Frontend: `t('key')` or `t('key', 'fallback')`; dynamic: `t('api.' + errorCode)`
- Plurals use i18next suffixes: define `key_one` / `key_other` (both locales) and call `t('key', { count })`; `check_translations.py` treats a plural variant as used when its base key is used
- `check_translations.py` lists orphaned keys as a warning; a key quoted anywhere in `src/` (for example a `showApiError` fallback) counts as used

### Bulgarian Translations (`scripts/translate_gemini.py`)
- Produce Bulgarian UI strings, guides and docs with `python3 scripts/translate_gemini.py` (add `--docs` for `docs/source`), run in the `lavbench_backend` env (it calls the Gemini Interactions API through the `google-genai` SDK from `backend/dev-requirements.txt`, always with `store=false`; `--check` and `--dry-run` need no SDK). The default model is `gemini-4-carbon` at its lowest thinking level (`--flex` uses the Flex tier, calls may take minutes); the key lives in the git-ignored `.gemini-api-key`
- `SYSTEM_PROMPT` in the script is the **single source of Bulgarian terminology** for the UI and every document (for example worker = работен възел, backup = резервно копие, sandbox = изолирана среда, grace period = гратисен период). To change a term, edit it there and re-run with `--force`
- Documents automatically receive the real Bulgarian UI labels for the interface elements they mention, so guides match the app
- The run ends with a consistency gate that fails on banned variants (`BANNED_TERMS`) and warns about untranslated English; run it alone with `--check`
- Only what changed since the Bulgarian copy was last committed is sent: new or changed UI keys, and the changed paragraphs, list items, table rows or headings of a document (the rest of the Bulgarian is kept). A section whose old English and Bulgarian do not line up block by block is sent whole, and a reply that does not match its English block by block is retried once as whole sections, else the file is left unchanged. Run it before committing, since a commit that changes English and Bulgarian together counts as translated. `--dry-run` lists every unit with an estimate of the tokens; `--max-tokens N` refuses a run estimated above N; `--force` re-translates everything and is costly
- Every run prints the tokens the API reports (input, cached, output, thinking) per document and in total
- Always review the Bulgarian diff before committing

### Adding a New Translation Key
1. Add key + value to **both** `en/translation.json` and `bg/translation.json` (for counts, add `_one` / `_other` variants instead of a single key)
2. If it's an `ERR_*` code, also add to `DEFAULT_ERROR_MESSAGES` in `backend/utils/error_utils.py`
3. Run both checkers: `python backend/scripts/check_error_codes.py && python frontend/scripts/check_translations.py`

---

## Common Task Procedures

### Add a New Route
1. Create Pydantic schema in `backend/schemas/` (if validation needed)
2. Add route to appropriate `backend/routes/*.py`, decorate with `@role_required` + `@api.validate`
3. Register blueprint in `backend/app.py` (if new file)
4. Add `err()` code to `DEFAULT_ERROR_MESSAGES` in `utils/error_utils.py` (or raise `SchemaError` in validators)
5. Add `api.ERR_*` translation keys to both locale files
6. Write tests in `backend/tests/`
7. Regenerate the API types and the docs snapshot from a running backend: `cd frontend && npm run generate-api-types` and `make -C docs fetch-spec` (CI fails when `api.d.ts` or `docs/source/api/spec.json` drift)

### Add a New Schema Validator
```python
from schemas.exceptions import SchemaError

@field_validator("some_field", mode="before")
@classmethod
def _validate_some_field(cls, v):
    if isinstance(v, str) and not MY_REGEX.match(v):
        raise SchemaError("ERR_SPECIFIC_CODE", "Description of what's wrong")
    return v
```

### Add a New Test
```python
def test_something(client, db_session, tokens, auth_headers, sample_challenge):
    res = client.get(
        f"/api/challenges/{sample_challenge.id}",
        headers=auth_headers(tokens.admin),
    )
    assert res.status_code == 200
    assert res.get_json()["id"] == str(sample_challenge.id)
```

---

## Security Model (must preserve)

| Layer | Mechanism |
|---|---|
| Auth | httpOnly cookie + JWT (24h, jti revocation) |
| AuthZ | Role-based: `@role_required(["admin", "jury", "competitor"])` |
| CSRF | JWT csrf token in non-GET requests |
| Rate limiting | Per-user per-endpoint Lua atomic counters (fails closed: a request Redis cannot count gets 503 `ERR_SERVICE_BUSY` with `Retry-After`) |
| PII | Fernet-encrypted at rest |
| Sandbox | `--network none --cap-drop ALL --read-only --security-opt no-new-privileges --pids-limit 256 --ulimit nofile=1024`, no swap, tmpfs /tmp; the pids limit counts threads, and an IPython kernel with its driver starts about 18 before any thread pool, so 64 was too tight |
| Ground truth | Labels, the evaluator and the split secret stay on the server; workers never receive them |
| Custom evaluators | Admin-only upload with a self-test; run on the server in a sandboxed subprocess (`utils/limited_launcher.py`: rlimits, no-new-privs, Landlock, seccomp, clean env) |
| HF keys | Fetched on-demand via API, never stored in Redis |

---

## Type Annotations & Mypy

### Conventions
- All source files (non-test, non-script) must pass `mypy --strict` with 0 errors
- Use `from __future__ import annotations` at the top of every file (except SQLAlchemy model files in `models/` — PEP 563 breaks `Annotated Declarative Table`)
- Use modern Python 3.12+ syntax: `list[X]` not `List[X]`, `dict[str, X]` not `Dict[str, X]`, `X | None` not `Optional[X]`
- Import from `collections.abc` instead of `typing` for `Callable`, `Generator`, `Iterator` (UP035 rule)

### Pattern-specific types
| Pattern | Type |
|---|---|
| Flask route handler (spectree) | `tuple[Response, int]` |
| Cookie route (auth) | `tuple[FlaskResponse, int]` |
| SSE streaming route | `tuple[FlaskResponse \| Response, int, dict[str, str]]` |
| `err()` calls | `-> tuple[Response, int]` |
| `send_file` / bytes response | `tuple[bytes, int, dict[str, str]]` |
| Pydantic validator (mode="before") | `def _validate(cls, v: Any) -> Any` |
| Pydantic validator (mode="after") | `def _validate(cls, v: SomeType) -> SomeType` |
| Decorators (login_required, etc.) | `Callable[..., Any]` (simplified wrapper type) |
| SQLAlchemy model internal attrs | Use `ClassVar[X]` + `# type: ignore[misc]` on instance assignments |
| Dynamic dicts | `dict[str, Any]` (not bare `dict`) |

### Route annotation guidelines
Routes have `disallow_untyped_defs = false` and `disallow_untyped_calls = false`, so helper functions can skip annotations. But **route handlers** (those with `@*.route()` or `@api.validate`) should always have full return type annotations.

### Running locally
```
cd backend && micromamba run -n lavbench_backend mypy . --no-incremental
```

---

## Important Gotchas

- **`selected_cells` must be `list[dict]`** — tests send `[{"source": "..."}]`, not `["..."]`
- **`model_fields_set`** for PATCH — not `"key" in data`
- **Form data arrives as strings** — use `mode="before"` validators with `_coerce_bool`/`_coerce_int`
- **spectree `@api.validate` shadows `json` stdlib** — use `import json as jsonlib` in route bodies
- **NEVER `jsonify({"error": ...})`** — use `err()` or raise `SchemaError`
- **Removing error codes** requires cleanup in 3 places: `utils/error_utils.py`, `en/translation.json`, `bg/translation.json`
- **RUF001 in utils/text.py** is intentional (Bulgarian→Latin transliteration) — ignore via per-file-ignores
- **Tests need a Redis, not Docker** — the database is `sqlite:///:memory:`; see Testing
- **One submission path** — every submission (cells, baselines, later file and workspace uploads) is created by `services.submission_service.create_submission`, which applies registration, the window and readiness gates, the AST rules and the quotas. Never insert a `Submission` from a route
- **Every score on the server** — workers only execute notebooks and upload the Parquet to `POST /api/worker/submission-output/<id>`; `services.scoring.run_score_step` (queue `score`, `celery_score`) scores both modes. Never accept a score from a worker
- **`NOTEBOOK_RUNNER`** (`workers` or `none`) — notebook dispatch goes only through `services.execution.notebook_runner()`; with `none`, notebook tasks and submits are refused with `ERR_NOTEBOOK_RUNS_UNAVAILABLE`
- **Quota rules** — a rejected notebook creates no row; baselines and `detailed_status="failed_infra"` (platform failures: enqueue, never picked up, lost worker, sync, GPU, Docker, environment image pull, Celery soft limit, a failing evaluator with `failure_code="evaluator_error"`) never count, nor do files refused by the score step (`detailed_status="refused"`, checked only there, never in the request); the daily limit resets at midnight in the challenge timezone (`utils.dates.local_day_start_utc`)
- **One home for result rules** — deadlines with the grace, the run that counts, the final-selection window and when finalising is possible live only in `services/contest_rules.py`; routes, queries and the frontend use it (or the values the API sends) and never re-implement them
- **One status writer** — submission statuses and the final selection change only through `services.submission_status` (`transition`, `select_final`): a conditional UPDATE against the transition table that returns whether it applied; never assign `Submission.status` in a writer
- **One score-visibility rule** — whether a viewer may see private scores comes only from `utils.score_visibility.can_view_private_scores` (admins always, jury once final, competitors once final and revealed); responses null what may not be seen, and the frontend follows the data
- **One environment rule** — notebook runs use their stage's (or competition's) nanoColab-built image and compute from `services.notebook_mode.execution_environment`; whether notebook mode exists at all (a notebook runner and nanoColab) comes only from `notebook_mode_available()`
- **One window rule** — whether a competition, stage or task is not started, open, in grace, frozen or closed, and its `changes_at`, come only from `services.contest_rules.window_state`; clients render the `window` the API sends and never derive it from their own clock
- **One ranking key** — every leaderboard, the official ranking and the scores CSV order rows with `contest_rules.ranking_key` and rank them with `assign_overall_ranks`: equal values share a rank and list alphabetically by the shown name; runtime never breaks ties
- **Leaderboard bytes are per audience** — the cached board holds no per-student data; build and page it only through `leaderboard_service.leaderboard_audience` and `leaderboard_page` (a competitor's `own_row` is added per request, never stored), and add any new visibility input to the audience
- **Maintenance goes to the broadcast queue** — per-host jobs route to `host_maintenance` (a Celery `Broadcast`), never to `cpu_queue`, `gpu_queue` or `score`, which carry only notebook runs and score jobs
- **No Celery `inspect` in web code** — worker and queue status come from worker heartbeats (`worker_spec:*`, refreshed every `WORKER_HEARTBEAT_SECONDS`) and markers through `GET /api/status`, `GET /api/admin/system-status` and `GET /api/jury/system-status`
- **SSE events are signal-only** — streams send `{"event": "update"}` and the client refetches the REST endpoint; release the DB session before streaming and never query the DB inside a generator (log lines are the only data stream)
- **End the transaction before reading a large request body** — the web engine sets `idle_in_transaction_session_timeout`, so commit or remove the session after the auth checks in upload routes
- **`cache_lock` returns whether the lock was acquired** — always write `with cache_lock(key) as got:` and act on `got`
