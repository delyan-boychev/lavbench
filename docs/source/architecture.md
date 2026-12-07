# LavBench System Architecture & Infrastructure

## 1. System Overview

```text
Browser (React SPA) ──> Nginx (Port 80 / 443, HTTP(S) / SSE Reverse Proxy)
                            ├── Flask API Server (Port 5001, Gunicorn + gevent)
                            │     ├── PostgreSQL 15 (Primary Database)
                            │     ├── Redis (Celery Broker + Coordination: SSE pub/sub fan-out, worker_spec registry, submission fallback key, versioned leaderboard invalidations, dead-letter queue, GPU locks)
                            │     ├── Redis Cache (Private, server-only: leaderboard caches, locks, rate-limit counters, JWT blacklist — CACHE_REDIS_URL never given to external workers)
                            │     ├── Celery Beat (Periodic Scheduler: Backups, Watchdog)
                            │     ├── Internal Celery Worker (Short system tasks, inside Docker Compose, -Q celery,internal)
                            │     ├── Long-job Celery Worker (Backups and nanoColab syncs, inside Docker Compose, -Q internal_long)
                            │     └── Score Celery Worker (Scores every submission, custom evaluators in a sandboxed subprocess, inside Docker Compose, -Q score)
                            └── Remote Execution Workers (Celery notebook-run workers, only with NOTEBOOK_RUNNER=workers: Docker container or host, consume cpu_queue and host_maintenance, plus gpu_queue on GPU hosts)
                                  └── Sibling Sandbox Containers (--network none, --read-only, --cap-drop ALL)
```

---

## 2. Component Technology Stack

| Component | Technology | Role & Key Responsibilities |
| :--- | :--- | :--- |
| **Frontend** | React 19 + Vite + Vanilla/Tailwind CSS | SPA with SSE live updates, i18n (en/bg), JSDoc `@type` validation (`tsc --noEmit`). |
| **API Server** | Flask 3.1 + Gunicorn + gevent + spectree | REST API endpoints, Pydantic v2 request/response validation, SSE event streaming. |
| **Primary Database** | PostgreSQL 15 | Users, challenges, stages, tasks, submissions, audit logs (`AuditLog`). |
| **Cache & Broker** | Redis | Celery task broker + **coordination client** for all cross-machine shared state: SSE pub/sub fan-out, worker spec registry (`worker_spec:<hostname>`), submission fallback key, versioned leaderboard invalidations, dead-letter queue, GPU locks, distributed locks (submit, leaderboard), rate-limit counters, login failures, JWT revocations, leaderboard versions and the status markers (section 11). AOF persistence and `noeviction` protect queued work and these guarantees. |
| **Dedicated Cache** | Redis (DB 1, `volatile-lru`, no persistence) | Private, server-only cache for recomputable data: leaderboard rows and per-audience leaderboard boards, the status snapshot, queue positions, SSE log replay lists and submission status (`CACHE_REDIS_URL`). When full it evicts the least recently used keys that have a TTL, so nothing stored here may be needed for correctness. Internal container — no host port; external workers never receive this URL. |
| **Task Queue** | Celery 5.4 | Asynchronous job execution (notebook runs, scoring, nanoColab syncs, database backups). |
| **Scheduler** | Celery Beat | Periodic tasks (watchdog for stuck submissions, automated backup schedule). |
| **Score Worker** | Celery (`celery_score`, `WORKER_ROLE=score`) | Consumes only `score`: checks and scores every submission and baseline with the built-in metrics and the custom evaluator, on the server (section 4, "Scoring on the server"). |
| **Worker Nodes** | Celery Evaluation Worker | **Notebook-run** workers consuming `cpu_queue` (with the `host_maintenance` broadcast), and also `gpu_queue` on hosts with a GPU; run competitor notebooks in sibling Docker sandbox containers and hand the Parquet they write to the server, never scoring it (`deploy-worker.sh` / `worker.env`). A platform with `NOTEBOOK_RUNNER=none` has none. |

### Database Migration Lifecycle

In Docker Compose, the one-shot `migrate` service waits for healthy PostgreSQL and runs
`python scripts/migrate.py`. The API, the internal workers and the score worker start only after that service exits
successfully; a migration failure prevents them from starting. Standalone deployments must run
`cd backend && python scripts/migrate.py` before the API or workers. The runner upgrades the
database to the latest revision and verifies that the expected head was reached.
The API independently checks the PostgreSQL revision at startup and fails closed on a mismatch.

---

## 3. Authentication & Authorization Flow

```text
1. User → POST /api/auth/login (username + password over TLS; the server checks it against the salted hash with Werkzeug check_password_hash)
2. API Server → verifies credentials → generates JWT with unique jti → sets httpOnly 'auth_token' cookie
3. Browser → subsequent API requests automatically transmit httpOnly cookie
4. Server → verify_token() middleware → checks Redis jti revocation blacklist → DB role lookup → authorizes
5. Logout → POST /api/auth/logout → clears cookie + blacklists jti in Redis (TTL = remaining token lifetime)
```

- **Workspace session at logout.** A workspace launch leaves a JupyterHub login cookie in the browser, which outlives LavBench's session. The launch stores JupyterHub's standard logout URL, `/hub/logout` next to the `launch_url` nanoColab returns (with or without its trailing slash), in the browser's `localStorage`, and only an http(s) URL is stored or followed; LavBench's logout then navigates to it once, so the next person at a shared computer cannot open the previous student's workspace. JupyterHub then redirects to its login URL, nanoColab's `/hub/launch`, which answers a GET with its "open JupyterLab from your competition page" message. A browser that never launched a workspace stores nothing and stays on LavBench.

- **Login throttling.** Only failed logins count (OWASP, NIST SP 800-63B). 10 failures for one username from any address within 10 minutes lock that username for 5 minutes, and 500 failures from one client address within 10 minutes lock the address, a limit sized for a whole school behind one NAT address (429 `ERR_RATE_LIMIT_EXCEEDED`). Both locks are checked before the password, so a locked login costs no PBKDF2 hash and tries no password. `Retry-After`, and `retry_after` in the body, give the seconds until the lock ends (for the address, until the oldest counted failure leaves its window), so the login form can count down the exact time. Successful logins are never limited, so a whole school behind one address can log in at once; a success clears its username's failures but not the address's. When Redis cannot count, the login is refused with `ERR_SERVICE_BUSY` (503) instead of skipping the limit. Behind a load balancer or proxy every login comes from the proxy's address: before deploying behind one, set `set_real_ip_from` and `real_ip_header` for it in `frontend/nginx.conf` (the commented block there), or the address limit counts the whole site as one client. The PBKDF2 check runs in gevent's native threadpool (`utils.threadpool.run_blocking`): `hashlib` releases the GIL while hashing, so other requests on the same worker keep being served, and the pool size bounds how many hashes run at once.
- **Jury scoping.** `jury_access_required` takes the competition from the object the URL names (task, stage, submission, user) and refuses an object with no competition, or one from another competition than the URL's `challenge_id`; a `challenge_id` the caller sends never authorises an object. Only routes that name no object (registering a competitor) read it from the JSON body.
- **One admin.** A partial unique index (`uq_users_single_admin`) allows one `admin` row; the API never creates, grants, removes or deletes the admin, and `scripts/setup-admin.py` replaces that account's credentials in place.
- **Password resets.** `utils.access.password_reset_refusal` is the one rule: the admin resets any account but their own, a jury member only competitors of an assigned competition before it starts. `GET /api/admin/users` sends it per row as `can_reset_password`, which drives the UI.
- **Finalising.** A stage's `is_finalized` and `reveal_results` change only through `POST .../finalize` and `PUT .../reveal-results`; the stage update refuses both fields. Finalise errors name competitors by alias only. When finalising is possible is a result rule (see "Result rules" below).
- **Sessions.** A login lasts `SESSION_LIFETIME_SECONDS` (default 86400, 24 h): the JWT `exp` and the cookie's max-age use the same value, and no request extends it. `POST /api/auth/login` and `GET /api/auth/me` return `session_expires_at`, and the client warns 10 and 2 minutes before it.
- **Identity.** `utils/identity.py` is the one double-blind rule for every view that names a competitor (users, submissions, the leaderboard, the queue, workspaces, file names, the CSV, finalise errors). `identity_view` returns `names` or `alias`. Admins and the competitor themself always get names. The jury gets names without `alias_id` before a double-blind competition starts, and from the start until the scores are final only the alias, with the user id null, so it cannot link an alias to a name it saw earlier. Lists of competitors are ordered by what their viewer is shown (the user list and the workspace list by username, or by alias where the jury judges by alias), so a row's position before the start cannot be matched to the same position after it. Competitors see others by alias while the competition is double-blind or the other competitor is anonymous. Routes that take a competitor key read the alias while the jury judges by alias (`resolve_competitor`), else the user id.

### Result rules (`services/contest_rules.py`)

Every rule that decides a result lives in this one module, and every route, query and service calls it; score visibility stays in `utils/score_visibility.py`.

- **Window.** `window_state(challenge, stage, now)` is the one window rule. `state` is `closed` for an archived or inactive competition, `frozen` while it is frozen, `closed` once its scores are final, and otherwise `not_started` before the start, `open` until the end, `grace` until the end plus `DEADLINE_GRACE_PERIOD_SECONDS`, and `closed` after that. The window also carries `opens_at`, `ends_at` (the published end), `closes_at` (the end plus the grace), `grace_seconds`, `results` (`pending`, `final` or `published`) and `changes_at`, the next start, end or end plus grace (null when nothing changes by time). Competitors never get `final`: finalised but not revealed reads `pending` for them. A challenge payload carries `window`, and each of its stages and tasks carries its own; the leaderboard carries them too. A competitor's challenge `window` follows the current regular stage, else the next one, else the last one, and the competition's own window when it has no regular stage. The submit gate (`validate_submission_allowed`) uses the same function. Clients render `window` and never derive it: they refetch at `changes_at`, measured on the server clock. The client takes that clock from `server_time` in `GET /api/status` by Cristian's algorithm (the server time minus the midpoint of the request), keeps the sample with the shortest round trip of the last 3, and refreshes it every 5 minutes and on window focus.
- **Deadline.** A task's submissions end at its stage's end (else the competition's end) plus `DEADLINE_GRACE_PERIOD_SECONDS`; a run sent later never counts. Task responses carry it as `submission_deadline`.
- **Times.** Before a stage's or competition's start its times change freely. Once the start has passed or its workspaces are published (`environment_service.started_or_published`), its start and end are fixed (`ERR_TIMES_LOCKED`, 409), and a stage cannot be deleted (`ERR_STAGE_LOCKED`, 409). The end then moves only later, through an extension with a reason of 8 to 2000 characters: `POST /api/challenges/<id>/extension` (admin) and `POST /api/challenges/<id>/stages/<id>/extension` (admin and the competition's jury), with or without workspaces. `extend_end` refuses an extension once the workspaces' close has passed (`ERR_EXTENSION_TOO_LATE`), an end that is not later (`ERR_INVALID_DATE_RANGE`), a stage end after the competition's end (`ERR_STAGE_OUT_OF_COMPETITION_BOUNDS`; extend the competition first) and an overlap of enabled environments; it moves a stored close and a picked archive date by the same amount, sends the published event its new end (section 12), and is audited as `extend` on the stage or competition with `old_end`, `new_end` and the reason. The staff payload of `GET /api/challenges/<id>` carries `times_locked` and `can_extend` (locked and before the close) for the competition and each stage, from the server clock, so the forms grey out the times and Delete and show Extend from those flags.
- **The run that counts.** The selected final submission; without one, the best public score, then the faster run, then the earlier submission. Private scores never decide which run counts, before or after they are revealed; after the reveal the counted run's private score is shown. One ordering serves the Python choice (`counted_run`) and the SQL window of the leaderboard rebuild (`counted_run_order`), and a test checks they agree.
- **Final selection.** A competitor may change the selection of a task until 5 minutes after the deadline, or after their last run sent before it finished (`finished_at`, when its result was first shown), whichever is later; it stays open while such a run is still waiting or running, so a run longer than the window never closes it before its result is known. Only the competitor selects, and only their own run: administrators and the jury are refused (`ERR_ROLE_REQUIRED`, 403), and nobody selects once the stage (`ERR_SELECTION_WINDOW_CLOSED`) or the competition (`ERR_COMPETITION_FINALIZED`) is finalized. Only a completed run that is not a baseline can be selected (`ERR_SUBMISSION_NOT_SELECTABLE`, 400), and one UPDATE sets the flag on all of the competitor's runs of the task, so two selections that race leave exactly one. `GET /api/tasks/<id>/submissions` sends competitors this window and the counted run as `final_selection`, so the page computes neither.
- **Finalising.** A stage or a competition can be finalised once the deadline and its grace are over, no competitor run on its tasks is waiting or running (staff test runs and baselines do not count), and every competitor's final-selection window has closed. Otherwise the finalise routes answer 409 with the first condition not met: `ERR_STAGE_NOT_ENDED` or `ERR_COMPETITION_NOT_ENDED` and `ERR_FINAL_SELECTION_OPEN` with `available_at`, `ERR_EVALUATIONS_PENDING` with `count`. `GET /api/challenges/<id>/finalize-status` reports the same for the competition and each stage, and the finalise dialog shows it and disables Finalize until then.
- **Ranking.** `ranking_key(entry, by_points, display_name)` orders every leaderboard, the official ranking and the scores CSV: by total points once the ranking is by points, else by public score, highest first; unscored rows last; equal values in alphabetical order of the name the viewer sees (casefolded), then the user id. `assign_overall_ranks` gives equal values the same rank, and the next rank skips (two rows at 1, then 3). A stage tab ranks the stage's own totals and goes by points once that stage is final, for competitors once it is also revealed (`contest_rules.ranked_by_points`), so it matches the stage's official ranking. Runtime and submission time never order rows; they only choose a competitor's counted run.
- **Official ranking.** Finalising a stage or the competition appends a row to `result_snapshots` in the same transaction: the ranking by points from `leaderboard_service.build_official_ranking`, with per row the user id, rank, total points, public and private totals, and per task the points and scores. It holds no names; readers join the users. A points change while the results are finalised but not revealed appends a new snapshot for each finalised stage it touches and for the finalised competition. The scores CSV reads the latest snapshot of the competition. The live leaderboard keeps computing live.

---

## 4. Submission Pipeline & Sandbox Isolation Security

```text
1. User uploads .ipynb → POST /api/challenges/<id>/parse-notebook
2. User selects code cells → POST /api/tasks/<id>/submit
3. Server: every route creates submissions through one function, `services.submission_service.create_submission`: registration, window and readiness gates, then pre-execution AST validation (IPython magic stripping, banned_imports check). Rejected code returns diagnostics without creating a Submission or consuming quota; accepted code passes the quota checks (the daily limit per task, which resets at midnight in the challenge timezone, then the task's rolling quota; baselines and `failed_infra` platform failures never count) and the limit of active runs per competitor → creates the Submission → sends the execute job (`tasks.execute_submission`, `cpu_queue` or `gpu_queue`) at its fair-share priority (see "Evaluation queue" below; an enqueue failure marks it `failed_infra`)
4. Worker Node: picks up job → pulls the stage's environment image by the digest recorded at dispatch, if it is not on the host yet (section 5) → seeds `/workspace/<folder>/` (solution.ipynb with the cells to run + copies of the task's public files) into the sandbox via put_archive, and mounts the public files read-only at `/competition/<folder>/`
5. Hardened Sandbox Container: launches the notebook driver with zero-trust security parameters
6. Competitor Code: the cells run in order in one IPython kernel, in `/workspace/<folder>/` → writes submission.parquet output (pulled back via get_archive, with the executed notebook)
7. Worker Node: reports its logs and run time → uploads the executed notebook to POST /api/worker/executed-notebook/<id> → uploads submission.parquet to POST /api/worker/submission-output/<id> → the server stores it with the submission and sends the score job (`tasks.score_submission`, queue `score`)
8. Score Worker (celery_score): checks the Parquet → scores it against labels.parquet (built-in metrics and evaluator.py) → updates Submission status & scores → publishes SSE event → invalidates leaderboard cache
```

**Submit paths.** `submission_service.submit_paths(task, env, role)` is the one rule for how a viewer may submit, a subset of `["workspace", "upload"]`, sent on every task as `submit_paths`; the submit routes check the same function. `env` is the environment of the task's owner (its stage, or the competition without stages), and `environment_service.workspaces_on(env)` says whether that owner has workspaces: nanoColab is configured and the environment is enabled. Lists load the environments of all their tasks in one query (`task_environments`). Without workspaces everyone gets `upload`, for notebook and file tasks alike. When the owner has workspaces, staff get `workspace` and `upload`, and a competitor gets `workspace`, plus `upload` only while the task's emergency upload is on. Workspace submits read only `<folder>/.submission/`, which the nanoColab **Run and submit** button fills after a run in which every cell succeeded (`environment_package.SUBMIT_FOLDER`; the event's `export_paths` name only those files). The button normally submits at once: JupyterLab asks nanoColab, which makes the one signed call to LavBench, `POST /api/nanocolab/workspace-submissions` (Standard Webhooks v1, `NANOCOLAB_WEBHOOK_SECRET_FILE`; the integration note has the contract). LavBench's own **Submit from workspace** stays as the fallback, and both run `services.workspace_submit.submit_from_workspace`. Run and submit copies each run into its own read-only folder, `<folder>/.submission/<run_id>/`, and names the newest one in `<folder>/.submission/latest.json` (`run_id`, `prepared_at` and the commitment: the size and sha256 of the Parquet and the notebook); every export names the run, so what LavBench reads is the run that was submitted, whatever the student does afterwards. The `run_id` is the idempotency key: a submission stores it (`workspace_run_id`; the partial unique index `uq_submission_workspace_run` allows one per student and task, leaving out `failed_infra` rows, so a platform failure frees its run for a new try), and the same run submitted again from either place answers 200 with the first submission and `Idempotent-Replayed: true`, using no run, a refused one with its refusal. On LavBench's button a notebook task takes two steps: `POST /api/tasks/<id>/workspace-notebook` reads `latest.json` and returns the code cells of that run's `solution.ipynb` with the text of their saved outputs (shortened to 2,000 characters), its `run_id` and `prepared_at`, for a read-only preview, and `POST /api/tasks/<id>/submit-workspace` sends that `run_id`. The server reads that run's notebook again, refuses a request without a `run_id` (`ERR_WORKSPACE_NOTEBOOK_CHANGED`, 409) and creates the submission from every code cell, with origin `workspace`; one such submit per student and task runs at a time (`ERR_SUBMIT_LOCKED`, 429, with `Retry-After`). It keeps no review state and ignores any cell selection in the request. Both submit answers carry the runs left (`runs_left`, `runs_limit`, `resets_at`: the tighter of the daily limit and the task's rolling quota). Both steps refuse a notebook without the button's `metadata.lavbench_submission` record (`ERR_SUBMISSION_NOT_PREPARED`, 409). A competitor's upload (`/submit` or `/submit-file`) to a task whose owner has workspaces is refused (`ERR_EMERGENCY_UPLOAD_DISABLED`, 403) unless the emergency upload is on, and then has origin `emergency_upload`; every other upload has origin `upload` (`submission_service.upload_origin`, next to `submit_paths`). The emergency switch exists only for tasks whose owner has workspaces; without them every task already takes uploads, so turning it on is refused (`ERR_EMERGENCY_NOT_APPLICABLE`, 409), while turning it off stays allowed. `submission_service.clear_emergency_uploads` turns the switch off, with an audit entry naming the admin and the change, for every task left without workspaces: `environment_service.apply_workspace_setting` calls it after the workspace setting or a stage changes, and a task moved to a stage without workspaces goes through `clear_emergency_upload_without_workspaces`. A switch left on without workspaces (nanoColab removed from the platform) has no effect, and the task editor keeps showing it until it is turned off.

**Scoring lock.** Once a competitor has submitted to a task (baselines and staff runs do not count), `services/task_locks.py` refuses every change to how runs are scored: `metrics_config`, `public_eval_percentage`, the evaluator script (upload or delete) and `labels.parquet` (upload or delete) get `ERR_TASK_SCORING_LOCKED` (409) with `field` and `reason: "rescore_required"`. It is the same `EXISTS` probe as the mode lock. The time limit and the import rules stay editable, because they change which later runs succeed, not how a run is scored. Staff task views carry `scoring_locked` so the task form can disable those fields. Rescoring comes in a later release.

**File tasks.** A task's `evaluation_mode` is `notebook` (the pipeline above) or `file`; it can change until a competitor has submitted to the task (`ERR_TASK_MODE_LOCKED`, 409). A file task runs no student code:

1. The student submits from the workspace: Run and submit in JupyterLab (the signed call) or LavBench's button (`POST /api/tasks/<id>/submit-workspace`). The request makes no nanoColab call and waits for nothing: it is one database transaction that applies the gates at the postmark (`received_at`, the moment LavBench held the whole request, which becomes `created_at`), locks the student's `users` row (`SELECT ... FOR NO KEY UPDATE`), so two submits of one student are counted one after the other, runs the duplicate and quota checks and stores the submission as `received`. JupyterLab's call carries the run and its commitment, so its duplicate check uses the committed Parquet hash; LavBench's button names no run. After the commit the fetch job goes to the `fetch` queue, and the answer is 202 with `status: "received"`. A submit received before the deadline (plus the grace period) is scored whenever its files arrive.
   The fetch worker (`celery_fetch`, `WORKER_ROLE=fetch`, `tasks.fetch_submission`, `services/submission_fetch.py`) collects the files. For a button submission it first reads `latest.json` (at most 4 KiB, checked member by member against the contract) and records its run and commitment under the same user row lock, refusing a run or a Parquet hash that was already submitted. It then streams `submission.parquet` and `solution.ipynb` of that run with the raw export, refuses a file whose `Content-Length` or `Repr-Digest` differs from the commitment before reading its body, caps each at `NANOCOLAB_EXPORT_MAX_BYTES` (20 MiB), moves both into place and moves the row to `queued` on the `score` queue. The workspace and the folder come from the server (the student's workspace row and `Task.folder_name`), never from the request. The fetch refuses, without counting (`failed` / `refused`): `not_prepared` (no valid `latest.json`), `files_missing` (the run's files are gone), `files_changed` (they differ from the commitment), `file_too_large` and `duplicate`. Transient failures (no answer, any 5xx or 429, a broken transfer, a problem with `Retry-After`, `ARCHIVE_NOT_READY` and the other retryable codes of the contract) are retried by the task itself with full-jitter exponential backoff from 5 to 120 seconds, at least the `Retry-After` nanoColab sends, at most 6 times; a refusal only an operator can fix (a missing scope or declared path, a purged workspace) is logged as an error and flags the system status (`FETCH_PLATFORM_ERROR`). Neither ever fails the row: it stays `received`, and the watchdog sends a fetch again, once per cycle, when no delivery claimed it for 10 minutes and its message is not in the broker. A fetch has soft and hard limits of 240 and 300 seconds, `acks_late` and `reject_on_worker_lost`, and each delivery refreshes its claim; `celery_fetch` gets a 330-second stop grace period and `FETCH_WORKER_CONCURRENCY` slots (default 16). A `received` row ended before its files arrived is never counted: staff who end it record a platform failure (`failed_infra`), and the student's own stop ends it `refused` with `failure_code` `withdrawn`, shown as **Stopped**. The fetch's transitions from `received` then find nothing to change. The system status counts the received rows and the age of the oldest, and alerts (`FILES_NOT_COLLECTED`) once it passes 15 minutes. In a competition without workspaces students upload the same two files to `POST /api/tasks/<id>/submit-file`; in a competition with workspaces they may do so only while an admin has turned on the task's emergency upload for a nanoColab outage (`PUT /api/tasks/<id>/emergency-upload`, with a reason, audited). nginx buffers that body, so a slow client never holds a backend connection or the submit lock, and caps it at twice `NANOCOLAB_EXPORT_MAX_BYTES` plus 1 MiB of multipart framing (41 MiB by default); the backend refuses a larger body before reading it (one without `Content-Length` included), and caps each file at `NANOCOLAB_EXPORT_MAX_BYTES` while saving it. Both refusals are 413 `ERR_WORKSPACE_FILE_TOO_LARGE` with the per-file limit in `limit`: a body over twice the file limit holds a file over it, and that is the limit the student can act on. Flask sets `Request.max_content_length` per request for this route, and Werkzeug raises `RequestEntityTooLarge` (413) when a body without `Content-Length` runs past it while the form is parsed, which the handler tells apart by the exhausted stream. Werkzeug's other 413s on this route, the form's memory and part-count limits, stay `ERR_PAYLOAD_TOO_LARGE`.
2. The request checks only the transport: the size of each file (413 with `limit`), its name and the multipart shape. Every check of the content runs in the score step on `celery_score` (`scoring._checked_cells`), never on the web, so a burst of submits is never refused while files are checked, and a request never waits for a check. The score step parses the notebook (`file_submission.read_notebook`), keeps its code cells, checks a workspace submission's Run and submit record (step 3), and then checks the Parquet against the labels, entirely in a short-lived child process (`services/parquet_check_child.py` under `utils/limited_process.py`): no server process reads a submitted Parquet before it passed (only the evaluator self-test reads the task's own labels and baseline sample). The child runs in the evaluators' sandbox (section 6): it reads only the submitted file and the task's cached label ids, or the labels while it builds that cache, and writes only its result and the two staged cache files, which the server then moves into the cache. It gets a clean environment, CPU-time and wall-clock limits (`SUBMISSION_CHECK_TIME_LIMIT_SECONDS`) and a memory limit sized from the labels' ids, from `SUBMISSION_CHECK_MEMORY_MB` up to the ceiling `SUBMISSION_CHECK_MAX_MEMORY_MB`; the score worker's concurrency bounds how many run at once. A limit hit refuses the file (`too_complex`); any other failure of the check is a platform failure (`failed_infra`) that is logged and uses no quota. The child first reads the footer: the evaluation size limits, id columns of a plain type (integer, float, string, bool, timestamp or date), and the id and prediction columns the metrics or the custom evaluator need. Every column must hold plain values (numbers, text, bytes, booleans or times), a list of them, or a list of records of plain values (`nested_column` otherwise): deeper nesting grows far past its size on disk once scoring turns it into Python objects. It then applies three bounds taken from the labels, so a decompression bomb is refused before anything expands. The row count must equal the number of label ids. The id column may hold at most the labels' plain size (ids times the longest id plus 4 bytes, or 8 bytes for numbers) plus an eighth, the bit-packed dictionary index of every row and 64 KiB, and is read with its dictionary kept, so a repeated value stays one entry. No id may be longer than the longest label id, and the ids must be unique. Retrieval runs skip the size and length bounds for `doc_id`, because a run lists documents that are not relevant; `MAX_PARQUET_ROWS` bounds them. Only then does the child read every column in batches of 1024 rows under `MAX_PARQUET_DECODED_BYTES`, twice: as Arrow decodes it (`decoded_too_large`), and as the memory its nested values take once scoring builds an object per list, record and record field (`too_complex`); it then compares the exact id set with Arrow. The label ids and their statistics are built once per labels version, when the labels are uploaded, and cached under `UPLOAD_FOLDER/label_ids/v<format>/<labels sha256>`, so a cache written in an older format is ignored and rebuilt; the cache is pruned when no task uses those labels any more. Labels that would need more memory than the ceiling are refused at upload (`ERR_LABELS_TOO_LARGE`, 413, with `limit`). A file that fails any of these checks ends `failed` with the detailed status `refused` (`submission_status.REFUSED`) and the failure code `invalid_file`, or `not_prepared` for the record; like `failed_infra`, a refused submission never counts toward a quota (`submission_service.quota_counted`) and does not block sending the same Parquet again. Every refusal of the child carries a machine `reason` (for example `row_count` with `rows` and `ids`, or `ids_mismatch` with `expected_ids`, `missing_ids` and `unexpected_ids`) next to the English message in the log; the submission sends them as `refusal` (stored in `workspace_meta`), and the client shows the text of `api_reasons.<reason>` filled with those values, so a translated message never contains English. The same holds for the API errors `ERR_BASELINE_SUBMISSION_INVALID`, `ERR_BASELINE_SUBMISSION_MISMATCH`, `ERR_HF_ZIP_INVALID` and `ERR_ENVIRONMENT_PACKAGE_TOO_LARGE`; the baseline and labels checks still run when an admin uploads those files, and a failure of the check itself there is `ERR_SUBMISSION_CHECK_FAILED` (503, with `Retry-After`).
3. The notebook's `metadata.lavbench_submission.parquet_sha256`, which the **Run and submit** button writes when it prepares the pair, must equal the exported Parquet's sha256, and its `run_id` the submission's (`file_submission.prepared_record`, the one reader of the record for both modes; a notebook task, which exports no Parquet, needs only the record). The workspace request reads the record to name the run, and refuses a missing record or another hash, for example from an export during the button's swap or from hand-edited files, with `ERR_SUBMISSION_NOT_PREPARED` (409), with no row and no quota used; the score step checks the stored files against it again and ends a mismatch `refused` / `not_prepared`. `prepared_at` from the record is kept in `workspace_meta`, and its `run_id` on the submission. An upload has no such check.
4. `create_submission` applies the same gates as for cells. Under the user row lock it refuses a Parquet whose sha256 the student already sent to the task (`ERR_SUBMISSION_DUPLICATE`, 409), unless that earlier submission failed on the platform (`failed_infra`) or was refused; for LavBench's button, which names no run, the fetch makes the same check once `latest.json` names the run (`duplicate`). Before that, `services/workspace_submit.py` answers a run that was already submitted with its first submission (200, `Idempotent-Replayed: true`), a refused run included, also after the window closed, and a unique-index conflict on insert, from two calls of one run at once, is answered the same way. The files move to `UPLOAD_FOLDER/submission_files/<submission id>/`, and the submission records `artifact_path`, `artifact_sha256`, `artifact_size`, `notebook_path`, `notebook_sha256`, `origin` and `workspace_meta`; a failure after the files moved removes them with the row that was never written. The score step stores the notebook's code cells, with the text of their saved outputs, as `code_cells`, so the jury can read and re-run the code that made the file; they are not run, so neither the AST rules nor the cell limits apply to them, only the notebook's file size limit. Code cells are stored and measured as compact UTF-8 JSON (`utils.json_utils.compact_json`). A notebook that cannot be read or has no code cell is refused there (`invalid_file`, reason `invalid_notebook` or `no_code_cells`); a notebook task's cells are refused at submit (`ERR_NO_CODE_CELLS`, 400). Every route states the `origin` it creates: `upload` for an upload outside a workspace round (or by staff), `workspace`, `emergency_upload`, and `baseline` for baseline runs.
5. File tasks never reach a worker: the fetch, or `create_submission` for an upload, sends the score job itself (see "Scoring on the server" below).

### Scoring on the server (`services/scoring.py`)

Every score is computed on the server; evaluation workers only run notebooks. The labels, the custom evaluator and `EVALUATION_SPLIT_SECRET` stay with the web server and the score worker, `celery_score`.

| Job | Queue | Consumer | What it does |
| :--- | :--- | :--- | :--- |
| `tasks.execute_submission` (`run_notebook_submission`) | `cpu_queue`, `gpu_queue` | Evaluation workers (`WORKER_ROLE=eval`) | Runs the notebook of a notebook submission or baseline in the sandbox and hands its Parquet to the server |
| `tasks.score_submission` (`run_score_step`) | `score` | `celery_score` (`WORKER_ROLE=score`) | Checks and scores every submission and baseline, in either mode |

- **File tasks.** The submission or the file baseline goes straight to the score job (`services.scoring.send_score_job`); no worker is involved.
- **Notebook tasks.** The execute job runs the notebook. When it wrote `submission.parquet`, the worker reports `running` / `evaluating` with its logs and run time, then posts the file to `POST /api/worker/submission-output/<id>` with the `submission_output` capability of its attempt and the headers `X-Content-SHA256` and `Content-Length`. The route answers 401 without a worker token, 409 `ERR_STALE_WORKER_ATTEMPT` for a stale attempt or a run that is no longer running, 400 `ERR_INVALID_REQUEST_BODY` without a valid hash, 411 `ERR_UPLOAD_LENGTH_REQUIRED` without a length, 413 `ERR_FILE_TOO_LARGE` above `MAX_PARQUET_FILE_BYTES` (the run then ends `failed` with `invalid_output` and counts) 400 `ERR_UPLOAD_INTERRUPTED` when the body does not match its hash or length or the connection broke while it was read, which the worker sends again, and 507 `ERR_UPLOAD_NO_SPACE` with `limit` only when the upload disk or its quota is full (`ENOSPC`, `EDQUOT`), which the worker retries like an unreachable server; any other storage error is a 500. `accept_executed_output` moves the file to `UPLOAD_FOLDER/submission_files/<id>/submission.parquet`, records `artifact_path`, `artifact_sha256` and `artifact_size`, gives the row a new attempt id (`score_<ms>_<id>`) and the queue `score`, marks the execute attempt ended and sends the score job. The upload is idempotent per attempt, so the worker retries any other answer or a connection failure with capped exponential backoff for up to `HANDOFF_SECONDS` (120 s) before it ends the run as `failed_infra`; a short API restart therefore loses no finished run. Because the Parquet is stored, rescoring never runs the notebook again.
- **What a worker may report.** A worker reports progress and the failures of the run only: `timeout`, `memory`, `runtime_error` or `missing_output` (`WORKER_FAILURE_CODES`). The report route refuses any score field and the status `completed` (400), and a row in the score phase (`queue_name` `score`) answers 409 to its report and capability routes. Worker metadata carries no labels, metrics configuration, public percentage, split key or evaluator; it lists only public task files, and the worker file route answers 404 for hidden files. File-mode metadata that reaches a worker ends the run as `failed_infra`. Results a worker stored as a fallback (see "Submission statuses") are always written as `failed`, never with scores.
- **The score step.** `run_score_step` claims the attempt (`running` / `evaluating`). For a file task it first checks the notebook, the Run and submit record and the Parquet (steps 2 to 4 above) and stores the code cells; for a notebook's output it runs the same Parquet check (the limited child of step 2). It then reads the Parquet and the labels, decoded in batches of 1024 rows up to `MAX_PARQUET_DECODED_BYTES`, splits them with the task's secret key and its stored `public_eval_percentage` (set when the task is created, 30 unless the form gives another, or imported, and never null) and scores both splits with the built-in metrics and the custom evaluator in one step (one evaluator process per distinct metric options). It writes `completed` with the scores, the metric payloads, `evaluation_time_ms` and, when a custom evaluator ran, `evaluator_sha256` (the sha256 of the evaluator source) and `evaluator_env_sha256`. The two hashes and `evaluation_time_ms` are shown to admins and the jury only, and the time is never used for ranking. Each scoring process keeps the label frames of the last 4 labels files, keyed by their sha256, and the public id sets of the last 4 combinations of label ids, task key and percentage, because the HMAC ordering of every id was most of the scoring time.
- **Failure classes** (`services.scoring.classify`):

  | Class | Causes | Result | Counts |
  | :--- | :--- | :--- | :--- |
  | Refused file | A file task's notebook, Run and submit record or Parquet fails its check (steps 2 to 4 above) | `failed` / `refused`, `failure_code` `invalid_file` or `not_prepared`, with `refusal` | No |
  | Invalid submission | A notebook's output fails the Parquet check, the schema, the ids, a metric that cannot be computed, a `ParticipantVisibleError` raised by the evaluator | `failed`, `failure_code` `invalid_output` or `metric_missing` | Yes |
  | Evaluator error | The evaluator crashes, times out, returns invalid output or misses a configured metric | `failed` / `failed_infra`, `failure_code` `evaluator_error` | No |
  | Scoring error | Any other error while scoring a file the check passed, for example an unexpected error in a built-in metric | `failed` / `failed_infra`, `failure_code` `scoring_error` | No |
  | Platform failure | The labels or the Parquet missing on the server, the evaluator environment missing, the sandbox unavailable, the score job's soft time limit, a crash of the score job, a lost or repeatedly redelivered score job | `failed` / `failed_infra`, verdict `platform` | No |

  The message of a `ParticipantVisibleError` (Kaggle's convention), cut to 1000 characters, reaches the student's log. For an evaluator error the student's log names only the error code, because the evaluator's output could quote labels; the output goes to the server log. A baseline that ends with `evaluator_error` is not retried, since every run would fail the same way until the evaluator is replaced. The status pages report these runs per task as `EVALUATOR_FAILING`, never as platform failures (section 11). Any other error while scoring is the platform's, because the check already passed the file: the run ends with `scoring_error`, the student's log says only that the platform could not score it, the server log keeps the traceback, and the status pages count it as a platform failure. A baseline that ends with `scoring_error` is not retried either, since a new run fails the same way until the scoring code is fixed. The score job's soft time limit is not such an error: it reaches the job, which ends the run as a `[TIMEOUT]` platform failure.
- **Time limits and the watchdog.** A score job's Celery limits are `SCORE_SOFT_TIME_LIMIT` (900 s) and `SCORE_TIME_LIMIT` (960 s). For a task with a custom evaluator the soft limit rises to the task's scoring budget when that is larger, 120 seconds plus `CUSTOM_EVALUATOR_TIME_LIMIT_SECONDS` per distinct options set, and the hard limit stays at least 60 seconds above it. Deliveries are counted as for execute jobs, and past `EVALUATION_MAX_DELIVERIES` the run ends as `failed_infra`. An unclaimed score job whose message is lost (see "Scored after the deadline" below) is sent again under a new attempt, since scoring is deterministic and the file stays on the server; after two re-sends (`MAX_SCORE_RESENDS`), or when Redis cannot count them, the run fails as `failed_infra`. A re-send is counted only once the run has moved to its new attempt. A claimed job past its hard limit plus 5 minutes would only overrun again, so it is not sent again: the run ends at once as `failed_infra`, which does not count. A database error during a score job (an outage or failover) retries the same attempt up to four times with backoff instead of ending the run. Compose gives `celery_score` a stop grace period of `SCORE_TIME_LIMIT`, so a restart lets running score jobs finish. A task's scoring budget has no upper bound, so a job with a longer hard limit (a custom evaluator with three or more distinct options sets at the default limits) is cut by a restart, and its run ends as `failed_infra` once the watchdog finds it past its limit; restart `celery_score` outside contest hours, or raise `SCORE_TIME_LIMIT` to that task's hard limit. The execute phase of a notebook run gets 1.5 times its time limit plus a 120-second hand-off (`HANDOFF_SECONDS`). Dispatch resolves that limit once, with `utils.metadata.resolved_time_limit` (the task's `time_limit_sec`, else the competition's, else `DEFAULT_TIME_LIMIT_SEC`), stores it as `time_limit_snapshot` and sends it to the worker as `time_limit`; the runner and the watchdog read only that value, so a later edit changes neither, and a running row without a snapshot is ended as `failed_infra` and logged as an error. The task payload sends the same value as `effective_time_limit_sec` (null for a file task), which the task page shows.
- **Who runs notebooks (`NOTEBOOK_RUNNER`).** `make setup` and `make edit` ask the same question (`scripts/notebook-runner.sh`) and write `workers` (the default) or `none`; any other value stops the app at startup. With `none`, creating a notebook task or switching a task to notebook mode is refused (409 `ERR_NOTEBOOK_RUNS_UNAVAILABLE`, shown on `evaluation_mode`), an existing notebook task shows the same code as a readiness problem, notebook submits are refused (409, no row), notebook baselines are not queued, and the status pages stop watching for workers (section 11). Challenge payloads carry `notebook_runs_available` (also false without nanoColab, section 5), which the task form and the student's task page follow. `services/execution.py` is the one interface of the execute step: a `NotebookRunner` (`queue_for`, `dispatch`), today only `WorkerRunner`. Another runner, for example nanoColab running the notebook, would be one more entry; scoring would not change.

### Submission statuses (`services/submission_status.py`)

A submission's `status` is one of `received`, `queued`, `running`, `completed` and `failed` (`received`: a workspace file submission whose files the fetch has not collected yet); `building_env`, `running_inference` and `evaluating` are only ever `detailed_status` values, and so are the three failure reasons the server writes, `killed`, `failed_infra` and `refused`, which go only with `failed`. The module holds this vocabulary and the one table of allowed transitions:

| From | To |
| :--- | :--- |
| `received` | `received`, `queued`, `failed` |
| `queued` | `queued`, `running`, `failed` |
| `running` | `running`, `completed`, `failed` |
| `completed`, `failed` | nothing (terminal) |

Every writer changes a status only through `transition(submission_id, to_status, from_statuses=..., ...)`: one `UPDATE ... WHERE id = :id AND status IN (:from_statuses)` (and the attempt id where the writer has one) that sets the status, the detailed status, its fields and, for a terminal status, `finished_at`. It returns whether it applied, and a writer that lost the race does nothing more: no log line, no signal, no revoke and no quota give-back. The writers are the worker's claim and report routes, the output route (`/api/worker/submission-output`), the score step, kill, the admin queue clear, the watchdog (stored fallback results, lost messages, lost workers and score jobs), the Celery soft-limit and delivery-bound failures, the enqueue failure and the runner's direct database path. So a kill, a queue clear or a watchdog pass never overwrites a run its worker has just completed and scored, and `failed_infra` (which uses no quota) is written only onto a run that was still active. A worker report without `status` updates only an active run (409 `ERR_STALE_WORKER_ATTEMPT` on a terminal one), and a report may not pair `killed` or `failed_infra` with any status but `failed` (400). The final selection goes through `select_final` in the same module (see "Result rules").

A failed run also carries `failure_code`, one of 18 codes for a one-line verdict: `timeout`, `memory`, `runtime_error` and `missing_output` are reported by the worker (`WORKER_FAILURE_CODES`), and `gpu_unavailable` too, only with `failed_infra`, when the worker could not lock a GPU device (`worker_may_report`; the report route refuses any other value or pairing, and any code on a run that is not `failed`); `invalid_output`, `metric_missing`, `evaluator_error` and `scoring_error` are written by the score step, and with `refused` also `invalid_file` and `not_prepared`, and by the fetch `files_missing`, `files_changed`, `file_too_large` and `duplicate` (with `refused`), and `withdrawn` (with `refused`) by a student's own stop of a `received` row (`invalid_output` also by the output route for an oversized file); `killed` and `platform` are derived from `detailed_status` (`killed`, `failed_infra`) and never stored. A `failed_infra` run with the stored code `evaluator_error`, `scoring_error` or `gpu_unavailable` keeps that verdict instead of `platform`, so students and staff see which step failed. A run without a code shows no verdict.

### Evaluation queue (fair share)

The same rules hold for notebook and file tasks; `services.submission_service` holds them in one place.

- **No refusal for load.** Nothing is refused because the queue is long. Only the broker's safety ceiling, `EVALUATION_QUEUE_CEILING` pending messages per queue (default 5000), refuses a notebook run (`ERR_QUEUE_FULL`, 503, with `Retry-After`); it protects Redis, not the workers. File submissions are never refused for load.
- **Active runs per competitor.** A competitor has at most `MAX_ACTIVE_RUNS_PER_USER` notebook runs queued or running (default 2), counted across all tasks and every competition. A further notebook submit is refused with `ERR_TOO_MANY_ACTIVE_RUNS` (429, with `limit`): no row and no quota. The limit protects the execution workers, so file submissions neither take a slot nor need one. `create_submission` checks it under the user row lock, next to the quota. Baselines and admin and jury test runs have no such limit.
- **Priority.** Each run gets a broker priority at dispatch, the same for notebook and file runs and for the watchdog's baseline retries:

  | Priority | Runs |
  | :--- | :--- |
  | 0 | Baselines and admin and jury test runs |
  | 1 | Competitors who sent nothing today to that task |
  | 2 | Competitors who sent 1-2 today to that task |
  | 3 | Competitors who sent 3-5 today to that task |
  | 4 | Competitors who sent 6 or more today to that task |

  "Sent today" counts the runs that count toward the quota (no baselines, no `failed_infra`) and the competitor's `refused` files except `duplicate` (a run sent again), since midnight in the competition's time zone, like the daily limit. Refused files use no run, but without them in the count a student could send refused files all day and keep the first place in the queue. Workers take lower priorities first and keep submission order within one priority; the `score` queue uses the same priorities, and a notebook run's score job keeps the priority of its run. Celery's Redis transport keeps one list per priority step; the app sets `priority_steps` to `0..4` and `queue_order_strategy` to `priority` (kombu's default steps `0, 3, 6, 9` would put priorities 0 and 1 in the same list). Every worker must run the same code, because a worker consumes only the lists of its own steps.
- **Scored after the deadline.** Everything sent before the deadline (plus `DEADLINE_GRACE_PERIOD_SECONDS`) is scored, however long the queues take to drain: execute and score messages never expire, and a run never times out while its message waits. The claim of a worker or the score worker records the claim time of the attempt, again at every delivery, so a retried or redelivered job gets its whole time limit. The watchdog fails a waiting run (`failed_infra`, no quota) only when, 10 minutes after it was sent, its attempt is neither claimed nor in the broker (a scan of the `cpu_queue`, `gpu_queue` and `score` lists and of the unacknowledged messages; Kombu moves a message from its list to the unacknowledged hash in two steps, so a run missing from the scan is looked up once more in the broker and then in the claims), so a lost message, a delivery that failed before its claim or a crash before the send frees its student's slot within minutes. A claimed run whose container has not started within its Celery hard limit plus 5 minutes is failed as a lost worker. Finalising waits for the queue (see "Result rules").
- **Quotas.** Two task-level limits apply, both counting only runs that count toward the quota. The daily limit, `Challenge.max_eval_requests`, is per task per day: each task has its own allowance, which resets at midnight in the competition's time zone (`ERR_DAILY_LIMIT_REACHED`, 429, with `limit`, `resets_at` and `Retry-After` until that midnight). The task's rolling quota, `max_submissions_per_period` runs in `submission_period_hours`, is checked after it (`ERR_TASK_LIMIT_REACHED`, 429, with `limit`, `resets_at` and `Retry-After` until the oldest counted run leaves the period).
- **Runs left and queue position.** `GET /api/challenges/<id>/my-status` (competitors only; staff get `ERR_ACCESS_DENIED`) returns `server_time`, `active_runs` and `max_active_runs`, `final_selection_window_seconds`, `grace_seconds`, per visible task the runs used and left today with `resets_at`, the rolling quota in use, `can_submit` with `blocked` (`code`, `limit` and `resets_at` of the first quota a new run would exceed, from the same `quota_block` the submit gate uses, so the client never re-derives the quota rule), `scored_runs` and `submit_paths`, and the competitor's queued runs with their `queue_position`. Dispatch stores each run's `queue_name` and `queue_priority`; `queue_positions()` numbers every queued run in one query (`row_number()` per queue, by priority, then creation time, then id) and caches the result in the cache Redis for 5 seconds, computed by one process at a time. A request that finds the computation busy gets no position. The position is approximate: staff runs and prefetching workers can move ahead. A competitor's own queued runs in the submission lists carry `queue_position` and `selectable` too.
- **Busy Redis.** When Redis cannot answer a submit's rate limit, or the notebook task's submit lock, the submit gets `ERR_SERVICE_BUSY` (503, with `Retry-After`); nothing is created.

A file task's baseline is its hidden `baseline_submission.parquet`, checked like a student's file when it is uploaded (`ERR_BASELINE_SUBMISSION_INVALID`, 422) and scored through the same path. The jury and admins download a submission's Parquet and notebook from `GET /api/submissions/<id>/files/parquet` and `.../files/notebook`, and a notebook run's executed notebook from `.../files/executed`; while the competition is double-blind the jury's file names carry the alias, never the name. Assigned jury members and admins may download every task file, hidden ones included, at any time, also before the start; competitors never get hidden files. Among a student's submissions with equal scores, the earlier one counts.

### Sandbox Container Isolation Parameters

Competitor code runs inside a zero-trust Docker container with strict Linux kernel caps:

| Parameter | Purpose & Security Guarantee |
| :--- | :--- |
| `--network none` | Completely disables container networking — prevents data exfiltration and external socket calls. |
| `--cap-drop ALL` | Drops all Linux kernel capabilities — blocks raw sockets, `mount()`, `ptrace()`, and privilege escalation. |
| `--read-only` | Mounts root filesystem as read-only — competitor code cannot modify system binaries or libraries. |
| `--no-new-privileges` | Prevents process privilege escalation via SUID binaries. |
| `--tmpfs /tmp:noexec,nosuid,size=128m` | Size-capped temporary memory directory that cannot execute binaries or consume host disk space. |
| `--memory-swap` = memory limit | Disables swap memory — guarantees immediate kernel OOM kill if the memory limit is exceeded. The limit is the stage's `memory_gib`; a worker whose sandbox is smaller refuses the run (section 10). |
| `--pids-limit 256` | Restricts the tasks (processes and threads: the pids controller counts both) to mitigate fork bombs. An idle IPython kernel already uses about 12 and the driver about 6, and numerical libraries start a thread pool per CPU, so 64 left too little room. |
| `--ulimit nofile=1024:1024` | Caps open file descriptor counts. The kernel's ZeroMQ sockets and the libraries a notebook imports need more than 256. |
| `--cpus` | The stage's `cpu_cores`; a worker with fewer `CPU_CORES_PER_TASK` / `GPU_CORES_PER_TASK` refuses the run (section 10). |
| `--gpus device=<id>` | GPU runs only: the one device of `WORKER_GPU_ID` the run locked in Redis (`gpu:lock:<host>:<id>`), the way a Kubernetes device plugin or Slurm GRES hands a job specific devices. The lock holds the run's submission id and expires 10 minutes (the sandbox orphan grace) after the run's Celery hard limit, so a worker killed mid-run frees the device once its sandbox has been reaped; a run deletes the lock only while it still holds its own id (the owner-checked release of the Redis `SET` lock pattern). Never `--gpus all`: a run that cannot lock a device ends as `failed_infra` with `gpu_unavailable` and uses no quota. |
| `--user 65534:65534` | The code runs as `nobody`, never as root. |
| `--storage-opt size` | Mandatory quota for the container root writable layer (`WORKER_SANDBOX_STORAGE_OPT`, default `8g`). Evaluation fails closed if the Docker storage driver cannot enforce it. |

> **Known limitation:** `WORKER_SANDBOX_STORAGE_OPT` covers only the container root writable
> layer. The separate per-run volume mounted at `/workspace` (rw), where `TMPDIR` also points, is
> outside that quota and has **no disk quota**; competitor code can fill it until the host disk
> limit is reached. Memory, CPU, pid count, and wall-clock time remain capped, but those controls
> do not cap `/workspace`.

### Persistent Storage Layout

Sandboxes get no host paths except the read-only Hugging Face folders of their own task (see
"Hugging Face data" below). The task cache (each task's public files and labels), the HF cache and
the worker workspace live in Docker **named volumes**, mounted at fixed container paths
(`/var/lib/lavbench/task_cache`, `/var/lib/lavbench/hf_cache`, `/var/lib/lavbench/workspace`):

- **Docker mode** (`scripts/deploy-worker.sh`): named volumes `lavbench_task_cache`,
  `lavbench_hf_cache`, `lavbench_workspace`, created automatically on deploy.
- **Compose** (`docker-compose.yml`): `task_cache_data`, `workspace_data` plus the shared
  `hf_cache` volume, mounted at the same container paths.
- **CI**: the eval worker uses job-local named volumes with the same layout.
- **Local micromamba mode**: the worker runs as a host process and uses plain host directories
  (`TASK_CACHE_DIR`, `HF_CACHE_DIR`, `LAVBENCH_WORKSPACE_DIR`) — no Docker volumes involved.

### Sandbox `/workspace`: per-run anonymous volume

Each submission gets a disposable anonymous Docker volume mounted at `/workspace` (rw), without
copy-up (`no_copy`), so nothing from the image lands in it. The new volume belongs to root,
and `put_archive` ignores the archive's root entry, so before the run a short helper container from
the same image (root with only `CAP_CHOWN`, no network, read-only root, `no-new-privileges`,
pids limit 8) gives the empty volume to uid/gid 65534. The worker then streams the run's
`workspace/` directory into it with `put_archive` before the container starts and pulls the output
back with `get_archive` afterwards; the volume is removed together with the container. Tar metadata
is normalized to the sandbox user (uid/gid 65534, dirs 0777, files 0644 + exec bits) so the
non-root process can read and write `/workspace`. The read-only `/competition` folder and the
driver are mounted from the worker's run directory the same way as the Hugging Face data (a
volume subpath for a worker in a container, a bind mount for a worker on the host; see "Hugging
Face data" below), so a run directory that cannot be mapped fails as a platform failure. Hidden
files (`labels.parquet`, `baseline_submission.parquet`) never reach a worker, so they never enter
the sandbox; scoring reads them on the server.

The run mirrors the student's workspace, so a notebook that works after *Restart Kernel and Run
All Cells* in JupyterLab works in the run:

| Path | Contents |
| :--- | :--- |
| `/workspace/<folder>/` (rw, the working directory) | `solution.ipynb` with the cells to run, and copies of the task's public files |
| `/workspace/.tmp/` (rw) | `TMPDIR` and `JOBLIB_TEMP_FOLDER`, since `/tmp` is a small `noexec` tmpfs |
| `/competition/<folder>/` (ro) | The task's original public files. In a workspace, `/competition` is a read-only view of the student's own `/workspace`, so it shows their edits |
| `/competition/models`, `/competition/datasets`, `/workspace/models` (ro) | The task's Hugging Face data, when it has any |
| `/workspace/datasets/` (rw) | A skeleton of the task's HF datasets: real folders, and one symlink per file into `/competition/datasets` |
| `/opt/lavbench/notebook_driver.py` (ro) | The driver, mounted from the worker |

`<folder>` is the task's folder name (`Task.folder_name`), the one the workspace uses. There is no
`data/` folder and no `/app`; a notebook that opens a missing path gets a hint naming the files the
run sees. The run's environment variables are the "Run variables" contract in
`docs/source/ops/nanocolab-integration.md`, which the workspace pod follows too and a test pins the
runner to: `HOME` is `/workspace`; `OMP_NUM_THREADS`, `OPENBLAS_NUM_THREADS`, `MKL_NUM_THREADS`,
`BLIS_NUM_THREADS`, `NUMEXPR_NUM_THREADS` and `PYTHON_CPU_COUNT` are the run's CPU limit, so
thread pools match the CPU quota instead of the host's cores (`PYTHON_CPU_COUNT` takes effect from
Python 3.13); `PYTHONNOUSERSITE` and `PIP_NO_INDEX` keep the environment's lock the only package
set; and `HF_DATASETS_CACHE` is `/workspace/datasets`, the prepared Arrow cache that
`load_dataset("<org>/<name>")` reads offline.

### Notebook run (`utils/notebook_driver.py`)

The worker mounts the driver read-only and runs it with the environment image's own Python:
`python -I /opt/lavbench/notebook_driver.py /workspace/<folder>/solution.ipynb
/workspace/.lavbench/executed.ipynb <max bytes>`. It uses only the standard library and nbclient,
which every environment image has through JupyterLab, and executes the notebook as JupyterLab
does: one `python3` IPython kernel, the cells in order, magics and `!` commands included. The
kernel talks to the driver over Unix sockets (`transport = "ipc"`) in `JUPYTER_RUNTIME_DIR`
(`/tmp/jupyter-runtime`), never over TCP, which the sandbox has no network for anyway. `input()`
raises `StdinNotImplementedError`, as in any headless run.

- **The cells.** Every submission stores the ticked cells (`code_cells`; every code cell for a
  `.submission/` submit) and the whole notebook.
  The run executes exactly the ticked cells, in order, and never the stored notebook, which is kept
  for review; a notebook submission without cells is refused when it is sent
  (`ERR_INVALID_SELECTED_CELLS`). The worker fetches the cells, with the task's folder, from
  `GET /api/worker/submission-run-content/<id>` (`cells` and `folder`); when that fetch fails
  after the claim, or returns no cells or no valid folder, the worker ends the run as
  `failed_infra` at once.
- **The log.** Each cell starts with `--- Cell N of M ---`, and its output (stream text, plain text
  results, `[image/png output]` for rich ones, tracebacks without colour codes) follows as it
  arrives, up to 2,000 lines per cell. A failing cell ends the run with `Error in cell N of M
  (line L): <error>`; a `FileNotFoundError` or `IsADirectoryError` adds the hint.
- **Limits.** There is one limit for the whole run, the task's time limit; cells have none of
  their own. The kernel must start within 60 seconds.
- **Exit statuses.** 0 (all cells ran; no `submission.parquet` is `missing_output`), 1 (a cell
  failed or the kernel died: `runtime_error`), 3 (out of memory: `memory`), and 2 or 4 (bad
  arguments or a kernel that could not start: `failed_infra`, a platform failure that never counts).
- **Out of memory.** The memory limit applies to the kernel, a child of the driver, so the kernel
  is what the kernel's OOM killer stops; the container's exit status shows nothing. The driver
  reads `oom_kill` from `/sys/fs/cgroup/memory.events` before and after the run: the cgroup v2
  counter of processes of the cgroup killed by any OOM killer. Docker gives each container a
  private cgroup namespace on cgroup v2, so that file is the container's own. A rise means the run
  exceeded the stage's memory: the student's limit, never a platform failure. The log says which
  cell was running.
- **The executed notebook.** The driver saves the notebook with its outputs and timing
  (`record_timing`) in a `finally` block, also after a failure, capped at
  `EXECUTED_NOTEBOOK_MAX_BYTES` (5 MiB) by replacing the largest outputs with a note first. The
  worker uploads it to `POST /api/worker/executed-notebook/<id>` (capability `executed_notebook`,
  `X-Content-SHA256` and `Content-Length`; 409 for a stale attempt or a run no longer running, 413
  `ERR_FILE_TOO_LARGE` above the cap, 400 for a body that is not a notebook) before the Parquet,
  so failed runs keep theirs too. The server stores it as
  `UPLOAD_FOLDER/submission_files/<id>/executed.ipynb` (`executed_notebook_path`). Only admins and
  the jury get it (`has_executed_notebook`, `GET /api/submissions/<id>/files/executed`); it holds
  student output, so it is a download and is never rendered.

Every sandbox container and its volume carry the labels `lavbench.sandbox`, `lavbench.attempt`,
`lavbench.time_limit` and `lavbench.deadline`. A worker process that dies mid-run (an out-of-memory
kill, a redeploy) never removes its sandbox, so each evaluation worker sweeps the Docker host when
it starts and then every minute, with its own Docker client so the pool children forked later never
share its socket (each child also drops any client it inherited). A container is removed once its
start plus the time limit plus 10 minutes has passed (a container never started, after an hour of
seeding), so a long seed copy never shortens a run. When a run is killed, cleared or timed out, the
server marks its attempt ended in Redis (`attempt:ended:<attempt id>`) and the next sweep removes the
sandbox at once. While a sandbox runs, `sandbox:live:<attempt id>` exists, and a killed run whose
sandbox is still live keeps counting toward its student's active runs, so killing a run cannot be
used to start another while it still runs.

An out-of-memory kill of the worker process itself makes Celery redeliver the run
(`acks_late`). Each delivery is counted in Redis (`eval_delivery:<attempt id>`) and the count is
cleared when the delivery ends, except by a Celery retry (the same run again), so only deliveries
whose process died add up. Past
`EVALUATION_MAX_DELIVERIES` (default 3) the run ends as `failed_infra` instead of being redelivered
for ever.

### Hugging Face data
Each task may have one Hugging Face ZIP holding only `models/<org>/<name>/...` and
`datasets/<org>/<name>/...`, the folders `hf download <repo> --local-dir` writes. Admins and the
jury upload it with `PUT /api/tasks/<id>/hf-zip` (raw body, `Content-Length` required, up to
`HF_ZIP_MAX_BYTES`, 10 GiB); `DELETE` removes it. The web host checks only the central directory:
no duplicate, absolute, `..` or backslash paths, no links or special files, no encryption, stored
or deflated entries, a compression ratio of at most 200, nanoColab's path rules, at most 50,000
entries counted from the directory itself (not only the end record), at most 2,000 visible files
(the package's file cap, enforced even without workspaces), and at least one file under a model or
dataset folder. Hidden entries (any segment starting with `.`, such as
`.cache/huggingface/` and `.gitattributes`) are skipped and counted (`hf_skipped_count`), never
refused; the declared sizes of the other files must stay within `HF_ZIP_MAX_BYTES`
(`hf_unpacked_bytes`). Errors: `ERR_HF_ZIP_TOO_LARGE` (413, with `limit`), `ERR_HF_ZIP_INVALID`
(422, with a machine `reason` such as `outside_folders` or `case_clash`, the path in `file` and the
English text in `detail`) and, when the competition's workspaces
are on, `ERR_HF_FOLDER_CONFLICT` (409, with `folder` and the other task's title in `detail`) for a
folder that another task of the same environment holds with other files (sizes and CRCs compared
at upload, SHA-256 when the package is built), and `ERR_ENVIRONMENT_PACKAGE_TOO_LARGE` (413, with
the projected size or file count in `detail` and `limit`, and `reason` `package_size` or
`package_files`) when the package would pass its byte or
2,000-file cap. These projections use the task columns (`hf_unpacked_bytes`, `hf_file_count`,
`hf_folders`); a ZIP's directory is read again only when two tasks of one owner share a folder
with different ZIPs, so web requests never unzip anything else.

The ZIP is stored once per hash at `UPLOAD_FOLDER/hf/<sha256>.zip`; an upload of bytes already
stored drops its temporary file and keeps the stored one. Installs of one environment owner (a
stage, or the competition without stages) run under one Redis lock shared with the task data
files, and placing or deleting a stored ZIP takes a per-hash lock. Every notebook run records the
task's ZIP hash at dispatch (`Submission.hf_zip_sha256`); a replaced or removed ZIP is deleted only
when no task and no queued or running run refers to it, and the daily `tasks.sweep_upload_store`
deletes the ones left behind. The ZIP locks with the public files after publish, is left out of
backups and of competition exports (the export records its sha256, size and folders, and an
imported task carries `hf_zip_not_imported` until an upload or removal). A task whose ZIP is
missing on the server, for example after a restore, shows `ERR_HF_ZIP_MISSING`. Saving it
schedules the baseline (see "Task Data Uploads").

Workers fetch the ZIP on the first notebook run that needs it, through
`GET /api/worker/hf-zip/<sha256>` with the `hf_zip` capability, which is issued only for the hash
the run recorded, so a run keeps its data when the task's ZIP is replaced mid-run. The run's Celery
time limits grow by 60 s plus two passes over the ZIP at 20 MiB/s (`utils.metadata.hf_prep_seconds`;
10 GiB adds about 18 minutes), and the wait for the per-hash `flock`
(`HF_CACHE_DIR/.locks/<sha256>.lock`) uses the same budget. Before the download the worker checks the
free space of `HF_CACHE_DIR` against the ZIP's size plus its unpacked size plus 1 GiB; when short,
it runs the unused-cache sweep first (a cache whose lock is held is never removed) and checks again.
The download is streamed and checked
against the size and sha256, then extracted into a temporary folder, skipping hidden entries,
refusing a file larger than its declared size or with a bad CRC, and renamed to
`HF_CACHE_DIR/<sha256>/`. A failure is a platform failure (`failed_infra`): the run log shows one
generic line and the cause goes to the worker log. A failure of the data itself (download, size or
hash mismatch, a missing or invalid ZIP) also sets `ERR_HF_DATA_SYNC_FAILED` on the task, like a
task file sync failure. The next run that prepares the task's current ZIP clears that code: its
`running_inference` report carries `hf_ready`, and the server removes `ERR_HF_DATA_SYNC_FAILED`
when the run recorded the task's current `hf_zip_sha256` (a baseline, which skips the gate, does
this after the data is fixed). A cache disk still too small after the sweep, a lock timeout or
another cache error is the worker's problem: the run fails as `failed_infra`, the worker logs the
cause (for a full disk "Worker disk full" with the free and needed space, shipped with the worker
logs), and the task is not blocked.
Every run touches `<sha256>/.last-used`; the sweep at worker start and the daily sweep remove
caches unused for `HF_CACHE_UNUSED_DAYS` (14) and partial folders older than a day.

The sandbox mounts that hash's `models/` read-only at `/competition/models` and
`/workspace/models`, and its `datasets/` read-only at `/competition/datasets`. `/workspace/datasets`
is built in the run's seed before the sandbox starts (`link_tree` in
`tasks/task_modules/submission_runner.py`): real, writable folders, and one symlink per file to the
same path under `/competition/datasets`. `datasets` needs that folder writable, because every load
takes a lock file in `HF_DATASETS_CACHE` and `map` and `filter` write their caches beside the data,
while the data itself stays read-only; the skeleton costs about 27 ms for 2,000 files, whatever the
data size. The seed reaches the sandbox as a tar stream, which stores the symlinks as links. From
the working directory `/workspace/<folder>` the paths `../models/<org>/<name>` and
`../datasets/<org>/<name>` resolve as they do in a workspace, `HF_HUB_CACHE` points at
`/competition/models` and `HF_DATASETS_CACHE` at `/workspace/datasets`. No other hash is visible. A worker that runs in a container (the usual case: it starts sibling containers
through the Docker socket) reads its container id from the source of its `/etc/hostname` mount,
finds the volume behind `HF_CACHE_DIR` by inspecting its own container and mounts it with a
volume subpath (Docker API 1.45, Docker 26 and later); a bind-mounted cache maps to its host path,
and a worker on the host binds `HF_CACHE_DIR` directly. Inside a container that cannot be
identified or inspected, or with no mount covering `HF_CACHE_DIR`, the run fails as a platform
failure instead of guessing a path. The sandbox sets
`HF_HUB_OFFLINE`, `HF_DATASETS_OFFLINE` and `TRANSFORMERS_OFFLINE` to `1`. Scoring never reads
Hugging Face files, and file tasks run no sandbox, so their HF data only reaches workspaces.

### Stale-Dir Sweep
Submission workspace dirs (`LAVBENCH_WORKSPACE_DIR`) are normally removed in a `finally` block,
but a killed/restarted worker can leave plaintext behind. Two complementary sweeps delete any
workspace subdirectory not modified in 24h:
1. **Worker startup** (tasks.py `_stale_dir_sweep_on_start`, `celeryd_init`, fcntl-serialized);
2. **Daily beat** (`task-dir-sweep-daily`), sent once to every evaluation host through the `host_maintenance` broadcast queue (section 11).

---

## 5. Environment Images and Task Problems

Notebook runs and the student workspaces of a stage run in one image, which nanoColab builds and LavBench's workers pull by digest. An `Environment` (`models/environment.py`) belongs to a stage, or to the competition when it has no stages. Its choice is `python_version`, `requirements`, the CPU profile (`profile_id` with its `cpu_cores` and `memory_gib`) and `gpu_type`. The competition's choice lives in its `WorkspaceSetting`, created with the competition (`Challenge.__init__`), so every competition has one; a stage follows it (`follows_default`) or has its own, set by an admin through the stage update (`environment` with `use_default`). The choice freezes at whichever comes first: the workspaces being published, or the stage (or the competition without stages) starting. `environment_service.environment_frozen` is that one rule and uses the owner's start itself (`started_or_published`), not the submission window, so an emergency freeze, an inactive or archived competition or final scores before the start do not freeze the environment. A later change of the choice, the stage's own or the competition's, is refused with `ERR_ENVIRONMENT_FROZEN` (409) and the `field` changed; a competition change still reaches the stages that are not frozen. An environment with no choice yet (a stage created after its start) takes its first. Environment rows carry `locked`, and the environment list carries `environment_locked` (every stage frozen) next to `setting_locked` (every stage published), so the forms render the flags.

A new competition starts with workspaces off and nanoColab's default Python version and CPU profile (the first it lists), checked when the competition is created or imported. While nanoColab cannot check it, the choice stays unchecked: its `lock`, `profile_id`, `cpu_cores` and `memory_gib` are null, and the next save of the competition form checks it (`check_choice` treats a choice without a lock as changed). An import carries the archive's `python_version`, `requirements`, `profile_id` and `gpu_type` and checks them the same way; an archive without them, or with a task without a valid `folder_name`, is refused (`ERR_INVALID_IMPORT_DATA`). The machine of an environment stays null until nanoColab has confirmed its profile.

`notebook_mode.environment_ready(env)` is the single readiness rule for task readiness, baselines and dispatch: the image is READY and pinned by digest, the workspaces run the same digest (section 12) and the machine is confirmed. `services.task_data.readiness_by_task` adds `ERR_ENVIRONMENT_NOT_READY` to every notebook task whose environment is not ready, loading the environments of a list in one query (`task_environments`); it closes the readiness gate (`ERR_TASK_NOT_READY` for submissions, `ready: false` in a competitor's task status) and shows under the staff's task problems, and is never stored.

`services.notebook_mode.notebook_mode_available()` is the one rule for whether notebook tasks exist: a notebook run needs a notebook runner (`NOTEBOOK_RUNNER=workers`, section 4) and an image nanoColab built. Without either, creating a notebook task, switching a task to notebook mode and every notebook submission are refused (409) with the code of what is missing: `ERR_NOTEBOOK_RUNS_UNAVAILABLE` without workers, else `ERR_NOTEBOOK_MODE_UNAVAILABLE` without `NANOCOLAB_API_URL`; importing an archive with notebook tasks is refused the same way with 422. Challenge payloads carry the answer as `notebook_runs_available` for the task form and the submit card.

### Resolve

Only a save that changes the Python version or the requirements resolves (`environment_service.check_choice`); a change of the machine or GPU checks nanoColab's cached limits only, so other edits work while nanoColab or PyPI is down. The route ends its transaction first, and nothing is stored until every step passes:

1. `environment_resolver.parse_requirements` accepts only exact pins (`name==version`, extras allowed, `#` comments), at most 200 packages and 20,000 characters. Options, URLs and paths, markers, ranges and duplicates are refused with the line and the package.
2. nanoColab's Python bases (`GET /v1/images`, `kind` `python`, one per minor version, the first listed the default) give the base image and its `required_packages` (`ipykernel`, `jupyterhub` and `jupyterlab` at fixed versions).
3. `resolve_lock` runs `uv pip compile` for `x86_64-manylinux_2_28` and the chosen Python, with `--no-build` and `--generate-hashes`, from `https://pypi.org/simple`, in a clean environment (no secrets, no user configuration, the cache in `ENVIRONMENT_RESOLVER_CACHE_DIR`), bounded by `ENVIRONMENT_RESOLVE_TIMEOUT_SECONDS` (120). The base's packages go in at their exact versions, so a pin on another version conflicts. `torch`, `torchvision` and `torchaudio` pinned as `+cpu` come only from the PyTorch CPU index, which the lock's header then adds as an extra index.
4. `POST /v1/images` (`base_image_id`, `lock`, `name`, `actor`) sends the lock; nanoColab parses it again before it accepts the build.

A broken rule or a lock that does not resolve answers `ERR_ENVIRONMENT_REQUIREMENTS_INVALID` (422) with `field` (`workspace.requirements` or `environment.requirements`), a machine `reason` (for example `not_pinned`, `duplicate`, `not_found`, `version_not_found`, `no_wheel` or `conflict`), `line`, `package` and the resolver's text in `detail`. nanoColab's `LOCK_*` refusals (422) give the same code with `reason` `lock_too_large`, `torch_index` or `lock_refused`. An index that does not answer, or a timeout, is `ERR_ENVIRONMENT_RESOLVE_UNAVAILABLE` (503, `Retry-After`), and an unknown Python version (`PYTHON_BASE_UNKNOWN` included) `ERR_INVALID_PYTHON_VERSION` (422).

### Build

`services.environment_build` keeps the lock, nanoColab's `image_id`, `build_state` and, once READY, `image_digest` on the environment. The same base and lock always give the same image, so stages with the same choice share one build; while nanoColab's builders are busy the build stays `WAITING` and the next sync asks again (the calls and their codes are in the nanoColab integration note). The sync (`sync_environment`, every `NANOCOLAB_SYNC_INTERVAL_SECONDS`) follows the build with `GET /v1/images/{image_id}` through `QUEUED`, `BUILDING` and `TESTING` to `READY` with the digest, or `FAILED` with nanoColab's error. A failed build stays failed until the requirements change or an admin calls `POST /api/challenges/<id>/environments/<id>/build` (**Build again**, also on a frozen environment, since its lock stays the same), because nanoColab rebuilds a failed lock on every request. An unpublished environment whose build failed shows `ERR_ENVIRONMENT_BUILD_FAILED` in its status, and publish refuses it.

nanoColab may refuse a stored lock with `LOCK_REQUIRED_PACKAGE` after an upgrade changed the base's `required_packages`. The build request then resolves the requirements once more against the current required packages, in the same sync or **Build again**, and keeps the new lock, so no admin needs to save again. A resolver refusal fails the build with `REQUIREMENTS_<REASON>` as its error code (for example `REQUIREMENTS_CONFLICT`) and the resolver's text; an index that does not answer leaves it `WAITING` with a sync problem, and the next sync resolves again.

A lost or replaced image is handled by whether the environment is published. After every event write LavBench stores the `environment_digest` nanoColab answered as `Environment.event_digest`, and `environment_service.digest_mismatch` compares it with `image_digest`:

- An unpublished environment whose image nanoColab no longer has (`IMAGE_NOT_FOUND`, `IMAGE_UNKNOWN`) or whose event answers another digest is built again (`environment_build.rebuild_lost_image`: the image is forgotten, the build is `WAITING` and the reason is recorded as a sync problem). A draft runs nothing yet, so nothing else changes.
- A published environment is never rebuilt, because its workspaces may already run the image. A lost image stays a sync problem. A digest mismatch shows `ERR_ENVIRONMENT_DIGEST_MISMATCH` as the status problem, and `environment_ready` is false, so notebook runs and baselines of that stage are refused with `ERR_ENVIRONMENT_NOT_READY` until the digests match again. LavBench cannot repair this itself: an operator of nanoColab must restore the image the event was published with, so that the next event write answers the stored digest again.

When a build turns READY, `rerun_baselines` schedules the baseline of every notebook task of that stage or competition, and their outcome settles the tasks' readiness. The event PUT waits for a READY image (section 12), and publishing, or the stage start, freezes the environment, its image and compute.

### Dispatch

`notebook_mode.execution_environment(task)` is the one rule for what a notebook run gets: the image digest, `cpu_cores`, `memory_gib` and `gpu_type` of the task's stage, or of the competition when it has no stages. Until `environment_ready` holds, a run is refused (no row, no quota): a submission at the readiness gate with `ERR_TASK_NOT_READY` and the problem `ERR_ENVIRONMENT_NOT_READY`, a baseline with `ERR_ENVIRONMENT_NOT_READY` (409), and the baseline waits for the rerun above. The worker gives the run exactly this compute or refuses it (section 10). `create_submission` records the digest as `Submission.environment_digest` (staff only in responses) and sends the run through the notebook runner (`services.execution`) to `gpu_queue` when the compute has a GPU, else to `cpu_queue`. File tasks use no image and go straight to the score queue (`score`).

### Pull and Prune

The worker (`tasks/task_modules/environment_image.py`) accepts only a reference pinned by digest (`<registry>/<repository>@sha256:<64 hex>`) under its `ENVIRONMENT_REGISTRY`, the registry nanoColab pushes to: locally `localhost:5050/nanocolab`, in the cloud for example a GCP Artifact Registry repository, with the same code and other settings. It uses the image when the host has it, else pulls it by digest without credentials of its own (`auth_config=None`), so the Docker SDK asks the credential helper the Docker config names for the registry host. For an Artifact Registry host (`*.pkg.dev`, `gcr.io`), `scripts/deploy-worker.sh` writes a config with `credHelpers` set to `gcr`, mounts it read-only and points `DOCKER_CONFIG` at it; the worker image carries `docker-credential-gcr` (a pinned release, checked by its SHA-256), which takes one-hour tokens for the VM's service account from the metadata server, so nothing long-lived is stored. That service account is nanoColab's environment pull account, whose one role is `roles/artifactregistry.reader` on the environments repository, attached to the worker VM with the access scope `cloud-platform`. Any other registry, such as the local one, gets no helper and is pulled anonymously. Any failure (no registry set, another registry, no digest, a failed pull) is a platform failure: `failed_infra`, no quota, and the worker problem `environment_image`. Each run touches a last-use marker under `TASK_CACHE_DIR/environment_images/`; the weekly prune (`docker-prune-weekly`) removes the registry's images a host has not used for `ENVIRONMENT_IMAGE_KEEP_DAYS` (14), without force, so an image a container uses stays.

### Task Problems
- Task failures are recorded as a **problem registry** — a list of machine-readable codes on `task.problem_codes` (e.g. `ERR_TASK_FILE_SYNC_FAILED`, `ERR_HF_DATA_SYNC_FAILED`, `ERR_BASELINE_FAILED`, `ERR_BASELINE_SUBMISSION_MISMATCH`). Any non-empty registry blocks new submissions with `ERR_TASK_NOT_READY` (403) and every root cause is translated client-side.
- Staff responses (`problem_codes` in the task form and the task list) add codes read from the task's files and the platform on every request: `ERR_TASK_LABELS_MISSING`, `ERR_BASELINE_SUBMISSION_MISSING` (file tasks), `ERR_NOTEBOOK_RUNS_UNAVAILABLE` or `ERR_NOTEBOOK_MODE_UNAVAILABLE` (notebook tasks on a platform without evaluation workers or without nanoColab), `ERR_ENVIRONMENT_NOT_READY` (a notebook task whose environment is not ready, see above) and `ERR_HF_ZIP_MISSING`. They are shown but not stored. All but `ERR_HF_ZIP_MISSING` also close the readiness gate, since `services.task_data.readiness_problems` feeds both the gate and the list: a task without labels, or a file task without its baseline submission, refuses competitor and staff submissions with `ERR_TASK_NOT_READY` (no row, no quota), a file task before its file is fetched or checked; baselines skip the gate as always. A notebook task without notebook runs is refused just before the gate with that code itself (409). `ERR_HF_ZIP_MISSING` only informs staff.
- `problem_fields` (staff responses, `Task.problem_fields`) holds message fields stored with a code, by code. `ERR_BASELINE_SUBMISSION_MISMATCH` stores the check's `reason` and values (for example `ids_mismatch` with `expected_ids`, `missing_ids` and `unexpected_ids`, or `row_count` with `rows` and `ids`) and the English `detail`; the problem entries of `ERR_TASK_NOT_READY` carry the same fields, and the task form and task list fill them into the translated text.
- The registry is lifecycle-managed: workers report only sync failures (`ERR_TASK_FILE_SYNC_FAILED`, `ERR_HF_DATA_SYNC_FAILED`) through `POST /api/worker/tasks/<id>/report-problem`, and a run that gets past a sync step clears that step's failure (`running_inference` clears `ERR_TASK_FILE_SYNC_FAILED`; for the HF data see "Hugging Face data").
- Every way a baseline run ends (worker report, never picked up, lost worker, Celery time limit, kill, admin queue clear) settles the task in one place, `services.baseline_service`: a completed run removes `ERR_BASELINE_FAILED`, and a failed, killed or cleared run sets it. A `failed_infra` baseline (never picked up, lost worker, GPU, Docker, Celery time limit) is first retried as a new baseline run, at most 2 times (3 attempts), each with its own submission row and logs. There is no retry when the run failed while being scored (`evaluator_error` or `scoring_error`, `NON_RETRYABLE_PLATFORM_CODES` in `services/submission_status.py`) or the task already has another problem code (every run would fail the same way), or when the broker refused the run; saving the task schedules a new baseline.
- Creating a task, saving its form and every data file or HF upload or removal schedule the baseline instead of queuing it: `services.baseline_service.schedule_baseline` sets a Redis marker (`baseline_due:<task id>`, a token per change, 10 minutes TTL), deletes the ended baseline runs, and sends `tasks.run_due_baseline` to the `internal` queue with a 60 s countdown. Only the run whose token is still the marker's queues the baseline, so a form save followed by several uploads gives one run about a minute after the last change. Queued or running older baseline runs keep their rows, so their workers can still report; while the marker exists their outcome changes nothing. Without Redis or the broker the baseline is queued at once. Because the internal worker dispatches these runs (and the watchdog's baseline retries), its allowlist includes the dispatch settings (`NOTEBOOK_RUNNER`, `DEFAULT_TIME_LIMIT_SEC`, `CUSTOM_EVALUATOR_TIME_LIMIT_SECONDS`, the Celery time limits and `SCORE_SOFT_TIME_LIMIT` / `SCORE_TIME_LIMIT`); a dispatch that cannot build its metadata marks the run `failed_infra` instead of leaving it queued.

### Task Data Uploads
The task form saves the metadata with only the small files in one multipart request: the baseline
and solution notebooks and the evaluator, each at most `MAX_NOTEBOOK_BYTES` (16 MiB). Every data
file, public or hidden, `labels.parquet` and `baseline_submission.parquet` included, then streams
one per request as the raw body of `PUT /api/tasks/<id>/files/<name>?visibility=public|hidden`
(`Content-Length` required, up to `TASK_FILE_MAX_BYTES`, 10 GiB, `ERR_FILE_TOO_LARGE` with
`limit`); `DELETE` on the same path removes a file. The multipart routes refuse data file fields
(`ERR_INVALID_UPLOAD_FORMAT`). The upload and the HF ZIP share `utils/uploads.py`: the auth, name,
count (5 files) and lock checks run first. The body must be `application/octet-stream` or
`application/zip` (`ERR_UPLOAD_CONTENT_TYPE`, 415) with a `Content-Length` (`ERR_UPLOAD_LENGTH_REQUIRED`,
411), and must fit the upload disk minus 2 GiB (`ERR_UPLOAD_NO_SPACE`, 507, with the free space in
`limit`). Then the transaction ends and the body is hashed while it is written to a temporary file
in `UPLOAD_FOLDER/.incoming/`, on the same filesystem so that installing it is a rename; a dropped
connection answers `ERR_UPLOAD_INTERRUPTED`. The per-file checks follow: labels in the limited
child, a file task's `baseline_submission.parquet` against the current labels (refused with
`ERR_BASELINE_SUBMISSION_INVALID`, 422, with `detail`), and, for public files when workspaces are
on, the projected package caps. New labels are never refused because of the stored baseline: they
install, and the stored baseline is checked against them afterwards; one that no longer fits sets
`ERR_BASELINE_SUBMISSION_MISMATCH` until a fitting baseline or fitting labels are uploaded, or
either file is removed. Only then, under the environment owner's Redis lock (busy:
`ERR_UPLOAD_STORE_BUSY`, 503, with `Retry-After`), is the file renamed into place and recorded with
its size and sha256, replacing a file of the same name; a refused or interrupted upload leaves the
stored file untouched. A hidden file after publish needs an admin and a `reason`, as before. Every
change is audited (a replacement also records the previous visibility and size) and schedules the
baseline. Moving a task to another stage checks the target owner's package caps and HF folders
under that owner's lock, held until the move commits, so two moves into one owner cannot both
pass.

The daily `tasks.sweep_upload_store` (on the `internal_long` queue) removes temporary files in
`.incoming/` older than 6 hours, files in a task folder that the task's row does not list (left by
a crash between the rename and the commit) once they are 6 hours old, and stored HF ZIPs nothing
refers to. Competition exports write only the files a task lists, and backups leave `.incoming/` out.

### Task File & Label Replacement (unique `saved_name`)
Uploaded task resource files (including `labels.parquet`) are stored under a UUID-prefixed
`saved_name` (extension preserved). Because re-uploading a file with the *same* public filename
rotates the `saved_name`, the worker-side asset cache — which uses `saved_name` as its change
marker — detects the replacement of a public file and re-syncs the new bytes into
`TASK_CACHE_DIR/task_{id}/data`, which each run copies into its sandbox. Labels never reach a
worker: the score worker reads them from the uploads folder and caches the parsed frame by the
labels' sha256, so new labels are read at the next score. The upload route keeps
exactly one manifest entry per filename and reclaims the replaced on-disk file after a
successful upload.

### Worker Downloads & Integrity
Every upload records `size_bytes` and the `sha256` of the stored bytes in its `Task.files` entry,
computed while the file is saved; a challenge import recomputes both from the extracted files.
Workers receive the entries of the public files with each notebook run, and the worker file endpoint
(`GET /api/worker/tasks/{id}/files/{name}`) sends `Content-Length` and, when the hash is known,
an `ETag` equal to the sha256. It answers 404 `ERR_FILE_NOT_FOUND` for hidden files
(`labels.parquet`, `baseline_submission.parquet` and any file uploaded as hidden), so a worker
never holds the labels. The endpoint allows 120 requests per minute per worker address, so
concurrent jobs can sync every file of their tasks.

Every worker download (the task's asset cache) goes through
`utils.worker_utils.download_file`:

1. The body is streamed in 1 MiB chunks (`stream=True`) into a temporary file in the destination
   directory and hashed on the way, so memory use does not grow with the file size. Temporary
   files start with `.download-`, and the runner's asset snapshot skips them.
   `WORKER_DOWNLOAD_TIMEOUT` bounds the connection and each wait for data, not the whole transfer.
2. The size and sha256 are compared with the recorded ones; on a mismatch the temporary file is
   deleted, the destination is left untouched, and the job fails through the existing sync
   failure path (`ERR_TASK_FILE_SYNC_FAILED` for task files). Entries from
   before this check carry no sha256: they are checked by size, and urllib3 still rejects a body
   shorter than `Content-Length`.
3. The verified file replaces the destination with an atomic `os.replace`.
4. Writes into the shared `TASK_CACHE_DIR/task_{id}/` caches hold an exclusive `fcntl.flock` on
   `task_{id}/.locks/<dir>-<name>.lock` (outside `data/`, which runs copy). Worker
   processes and containers on one host share the volume and therefore the lock: a second job
   waits, then reuses the file when its sha256 matches instead of downloading it again. A sync
   that already knows the cached copy is stale (its `saved_name` changed) skips that check. The
   wait is bounded (`DOWNLOAD_LOCK_MAX_WAIT`, 900 s); a timeout fails the job through the same
   sync failure path. The lock is not meant for network file systems.

The asset manifest (`task_{id}/.assets.json`, the `saved_name` of each cached file) is updated
under its own lock: each sync re-reads it, merges its changes and replaces it through a unique
temporary file. A failed manifest write is logged and does not fail the run, since the cached
files are already verified; the next sync re-checks them.

---

## 6. Evaluation Engine Architecture

`services/evaluation/` supports 44 standard evaluation metrics across 12 problem categories, alongside custom evaluation scripts (`evaluator.py`).

| # | Category | Metric Keys | Primary Use |
| :--- | :--- | :--- | :--- |
| 1 | **Classification** | `accuracy`, `f1`, `precision`, `recall`, `cohen_kappa`, `matthews_corrcoef` | Discrete target classification. |
| 2 | **Probabilistic** | `auc_roc`, `logloss`, `brier_score` | Calibrated continuous confidence scores. |
| 3 | **Regression** | `rmse`, `mse`, `mae`, `r_squared`, `mape`, `median_ae` | Continuous target error measurement. |
| 4 | **Seq-Labeling (NER)** | `seqeval_f1`, `seqeval_precision`, `seqeval_recall` | Token-level entity classification. |
| 5 | **Generative NLP** | `bleu`, `rouge`, `rouge_l`, `meteor`, `chrf`, `ter` | Translation, summarization, and text generation. |
| 6 | **QA Extractive** | `exact_match`, `f1` (word-overlap) | Reading comprehension token overlap. |
| 7 | **Object Detection** | `map_50`, `map_75`, `map_50_95`, `recall` (box recall) | Bounding box IoU and mAP evaluation. |
| 8 | **Segmentation** | `mean_iou`, `dice`, `pixel_accuracy` | Semantic and instance mask evaluation. |
| 9 | **Keypoints** | `oks`, `pck` | Pose estimation object keypoint similarity. |
| 10 | **Image Quality** | `psnr`, `ssim` | Image reconstruction and restoration metrics. |
| 11 | **Audio Quality** | `snr`, `mel_lsd`, `si_sdr` | Speech and audio processing quality. |
| 12 | **Clustering** | `adjusted_rand_index`, `normalized_mutual_info`, `adjusted_mutual_info`, `v_measure` | Unsupervised cluster grouping similarity. |
| + | **Retrieval** | `ndcg_k`, `recall_k`, `mrr` | Information retrieval and ranking metrics. |
| * | **Custom Evaluators** | Dynamic `METRIC_NAME` returned by `evaluator.py` | Custom domain evaluation scripts (`evaluate(df_sub, df_labels, options)`). |

The text metrics call their libraries directly: BLEU, METEOR and chrF use NLTK and ROUGE uses `rouge-score`. METEOR needs NLTK's WordNet corpus, which the backend image installs in `/usr/local/share/nltk_data`. A missing library or corpus fails the score step as a platform error (`failed_infra`, `scoring_error`) instead of scoring another metric. `psnr` and `ssim` decode each image only within `MAX_MASK_IMAGE_PIXELS` and `MAX_MASK_IMAGE_DIM`, as the segmentation masks do; a larger image scores 0 for its row.

**Custom evaluators** run on the server, never on a worker: in `celery_score` for scoring and in the web process for the upload self-test (`services/evaluation/custom_evaluator.py`). Each run is a child process of the fixed evaluator environment's interpreter (`CUSTOM_EVALUATOR_PYTHON`, default `/opt/evaluator/bin/python`) started with `-I`, in a fresh temporary folder holding only the predictions, the labels, the options and the result file, with an environment built from scratch. A trusted launcher (`utils/limited_launcher.py`, applied by `utils.limited_process.run_limited` with a `Sandbox(read=..., write=...)`) sets up, in this order, before any evaluator code runs:

1. `PR_SET_PDEATHSIG` (`SIGKILL`) and a check that the parent still lives, so the evaluator never outlives the scoring process.
2. Resource limits: address space `CUSTOM_EVALUATOR_MEMORY_MB` (1024), CPU time `CUSTOM_EVALUATOR_TIME_LIMIT_SECONDS` (300, also the wall clock, after which the whole process group is killed), file size `CUSTOM_EVALUATOR_OUTPUT_BYTES` (16 MiB, which also caps the console log) and no core files.
3. `PR_SET_NO_NEW_PRIVS`.
4. Landlock: read only the system library paths, the interpreter's installation and the run's temporary folder; write only the result file and `/dev/null`. From Landlock ABI 4, TCP bind and connect are denied; from ABI 6, signals and abstract UNIX sockets cannot reach processes outside the sandbox.
5. A seccomp-BPF deny list: `socket`, `fork`, `vfork`, `execve`, `execveat`, `ptrace`, `process_vm_readv` / `process_vm_writev`, `pidfd_getfd`, `io_uring`, `unshare`, `setns`, `mount`, `bpf`, `perf_event_open`, `userfaultfd`, `keyctl`, `add_key`, `request_key`, `open_by_handle_at`, `kcmp`, and the metadata changes Landlock does not cover (the `chmod`, `chown`, `utime` and extended-attribute families). `clone3` answers `ENOSYS`, so libc falls back to `clone`, and `clone` without `CLONE_THREAD` is refused: threads work, but no process can start. A system call of another architecture kills the process.

When the script ends, the launcher flushes its output and exits with the script's status through `os._exit`, without the interpreter's teardown. During that teardown, Python 3.12 ends any native thread that asks for the GIL with `pthread_exit` ([CPython gh-87135](https://github.com/python/cpython/issues/87135)). A pyarrow I/O thread that is still releasing a read buffer then aborts the whole process with `terminate called without an active exception`. On a busy host that happened in about 1 in 100 runs that had already written their result.

The scoring processes (`celery_score` and the gunicorn workers) mark themselves non-dumpable (`PR_SET_DUMPABLE` 0), so other processes of the same user cannot read their memory or `/proc/<pid>/environ`; Landlock's ptrace restriction already denies that from inside the sandbox. The kernel must support Landlock (Linux 5.13 or later, with `landlock` in the LSM list). Without it no evaluator runs (the launcher exits with 121, `EVALUATOR_SANDBOX_UNAVAILABLE`): scoring ends as a platform failure, and the upload self-test refuses with the reason `evaluator_sandbox_unavailable`. The Parquet check of file submissions and labels uploads runs in the same sandbox (section 4), so without Landlock it fails too, as a platform error (`ERR_SUBMISSION_CHECK_FAILED`). The sandbox needs no extra container privileges: Docker's default seccomp profile allows the Landlock system calls since Docker 23.0 and 20.10.18. Compose's `pids_limit` bounds the threads (`RLIMIT_NPROC` is not used, because it counts every process of the user).

The result must be a mapping of finite numbers within `MAX_EVALUATOR_RESULT_BYTES`. `ParticipantVisibleError` is defined in the evaluator's namespace, so it needs no import; how failures are classed is in "Scoring on the server" (section 4).

Only admins may upload, replace or delete an evaluator (the jury gets 403 `ERR_FORBIDDEN`), and every change is audited. **The upload self-test** (`services/evaluator_check.py`) runs before the task is saved, with no transaction open: it loads the evaluator in the sandbox and, when the task has labels and a sample (a file task's `baseline_submission.parquet`, a notebook task's newest baseline Parquet), scores up to `EVALUATOR_SELF_TEST_ROWS` (1000) label ids of the sample once per distinct options set and checks that it returns every configured custom metric, each run within `EVALUATOR_SELF_TEST_TIME_LIMIT_SECONDS` (60). When a task is created, the self-test only loads the evaluator. A failure refuses the create or update with 422 `ERR_EVALUATOR_SELF_TEST_FAILED`, `field` `evaluator_script`, `limit`, `detail` and a machine `reason` (`evaluator_invalid_script`, `evaluator_crashed`, `evaluator_timeout`, `evaluator_invalid_output`, `evaluator_metric_missing`, `evaluator_rejected_sample`, `evaluator_sandbox_unavailable` or `evaluator_env_missing`); the administrator guide, section 5, says what to do for each.

**The evaluator environment** is a virtual environment built once into the backend image (`backend/Dockerfile`, shared by the web server and `celery_score`) by `backend/scripts/build-evaluator-env.sh` from `backend/evaluator-requirements.txt`, compiled with hashes from `backend/evaluator-requirements.in`: NumPy 2.5.4, pandas 2.3.3, pyarrow 25.0.0, SciPy 1.18.1 and scikit-learn 1.9.1, with their dependencies. It does not include the backend's packages, so backend dependency updates never change what an evaluator sees, and it changes only by a reviewed edit of the `.in` file and a recompile; Dependabot does not track it, while the CI `dependency-security` job runs `pip-audit` on it. The build installs it with `--require-hashes` and imports every installed package, so a broken environment fails the image build (the CI `docker-build` job builds this image). The script also writes the sha256 of the requirements file next to the interpreter (`requirements.sha256`); the score step records it as `evaluator_env_sha256` with every score of a task with a custom evaluator. A server whose `CUSTOM_EVALUATOR_PYTHON` is missing never falls back to its own interpreter: scoring ends as `failed_infra` (no quota), the upload self-test refuses with `evaluator_env_missing`, and the server log names the missing interpreter. The Parquet check (`utils/limited_process.py`) is our own code: it runs with the server's own interpreter and packages, in the same sandbox (section 4). `scripts/deploy-debug.sh` and `scripts/dev-nanocolab.sh` build the same environment under `~/.local/share/lavbench/evaluator` and start a score worker that uses it.

---

## 7. API Type Pipeline & Validation Architecture

```text
Pydantic v2 Schemas + spectree @api.validate Decorators
       │
       ▼
  /apidoc/openapi.json (auto-generated OpenAPI 3.0 spec)
       │
       ▼
  openapi-typescript (npm run generate-api-types)
       │
       ▼
  src/types/api.d.ts (Full TypeScript declaration file)
       │
       ▼
  tsc --noEmit (npm run check-types — validates JSDoc annotations & component props)
```

The spec is reachable through nginx at `:80/apidoc/openapi.json` (no backend host port needed). The `docker-build` CI job regenerates `api.d.ts` from the live stack and fails on any drift; the committed spec snapshots in `docs/source/api/` are refreshed with `make -C docs fetch-spec`. End-to-end behavior (auth, role matrix, rate limits, backups, SSE) is exercised by `scripts/api_smoke_test.py` against the running compose stack in CI.

**Allow-listed responses.** `utils/spec.py` turns on spectree's `force_resp_serialize` for every `@api.validate` route, so a response is serialised through its model and carries only that model's fields; a key the route adds but the model does not declare never leaves the server. Fields that are not set are sent as `null`. A field missing from a model therefore disappears from the API, so `tests/test_spec_consistency.py` checks that the task, challenge, stage and submission models declare every key their `to_dict` sends, for every audience.

### Error Standardization (`err()` & `check_error_codes.py`)
All backend API error responses use `err("ERR_CODE", status_code)` returning `{"error": "<message>", "code": "ERR_CODE"}`. The script `backend/scripts/check_error_codes.py` validates in CI that every error code is registered in `DEFAULT_ERROR_MESSAGES` and translated in both `en` and `bg` locale files.

---

## 8. SSE Real-Time Streaming Architecture

Five backend endpoints use Server-Sent Events (SSE):

| Endpoint | Event | Trigger |
| :--- | :--- | :--- |
| `/api/challenges/<id>/leaderboard/live` | `{"event": "update"}` | The leaderboard beat (every 20 s) recalculated a challenge whose scores changed. The client refetches only the page it shows. |
| `/api/submissions/<id>/logs/live` | Execution log lines | Live stdout/stderr from the worker sandbox, streamed only while the submission is running. |
| `/api/admin/backups/live` | `{"event": "update"}` | An automatic or manual backup finished. |
| `/api/admin/submissions/queue/live` | `{"event": "update"}` | The evaluation queue changed. |
| `/api/challenges/<id>/environment/live` | `{"event": "update"}` | A nanoColab environment of the competition changed, or a student's own workspace; the staff's streams also hear every student's workspace (section 12). |

Events other than log lines carry no data. On each event the client refetches the matching REST endpoint through TanStack Query, throttled so that a burst of events causes one refetch, and the server never builds a payload per viewer. Every stream sends a `retry:` field and a keep-alive comment, the idle timeout has jitter so that streams do not expire together, and the request's database session is released before streaming starts.

Submission lists are not streamed. A competitor's list is polled every 15 to 30 seconds (a random delay per poll) while one of their submissions is queued or running, doubling the delay after failed polls up to 2 minutes, and not at all otherwise; the log stream of an open submission is the main signal of its end.

A leaderboard update reaches every open leaderboard at once, so each tab refetches after a random delay of 0 to 10 seconds instead of about 2 seconds; with 400 tabs this took the 95th percentile of the refetches from 5.8 s to 0.16 s. A hidden tab skips the refetch and refetches once it is shown again. A finished submission shows its stored logs, the same for the competitor and for staff. A stored log keeps its last `MAX_LOG_CHARS` characters (default 102400), so the final traceback and the watchdog's reason survive; when earlier output was dropped, its first line says so (`utils.text.keep_log_tail`). For running submissions, Redis keeps the last `SSE_LOG_MAX_LINES` log lines (default 500) for `SSE_LOG_TTL` seconds (default 3600) so that a reconnecting viewer can catch up.

### Leaderboard cache (per audience)

`GET /api/challenges/<id>/leaderboard` returns one page of one view and does no per-request ranking. It takes `view` (empty for the general ranking, else a stage or task id; another id gets 404 `ERR_NOT_FOUND`), `page` and `per_page` (default 100, at most 200), read by `utils/pagination.extract_pagination` like every other list. Each audience's ranked list is built once per leaderboard version, and pages are cut from it:

- **Version.** `leaderboard:version:<challenge id>` is a counter in the broker Redis, which never evicts, so it never goes back. A successful rebuild and every `invalidate_leaderboard_cache` call (through `invalidate_entity_cache`, after any change to scores, points or what a viewer may see) increment it. Changed scores reach the board with the next rebuild (every 20 s). A roster change (a competitor registered, imported, moved or deleted) also drops the cached rows before the version moves, so the next read lists that competitor and their own row at once.
- **Audience.** `leaderboard_service.leaderboard_audience` derives the audience only from the visibility rules: the role class (admin, jury, competitor), the tasks a competitor may see, the competition's stages, the tasks whose private scores and points may be shown, whether the ranking is by points, the double-blind and alias rules of `utils/identity.py`, the windows and, for staff, the tasks whose manual points may still change and whether a change needs a reason (`contest_rules.points_editable` and `points_reason_required`, which the manual-points route also applies). Viewers with the same inputs share one audience, so there is no board per student.
- **Board.** `leaderboard:<challenge id>:<version>:<audience>` is one hash in the cache Redis (kept 300 s), written in one transaction: `head` (the challenge, tasks, windows and the number of participants), every row once as `r:<index>` in the general order, `v:<view>` for each view (the general ranking, each stage and each task) with its order of row indices and whether the whole view shows private scores and points (a task view shows the points its audience may see; the general and stage views show points once someone holds some there), and for competitors `u:<user id>` with the index of each user's row. Ranks are computed over everyone with `contest_rules.ranking_key` and `assign_overall_ranks` before any page is cut, so rank 451 on page 5 is rank 451 and ties keep their order across a page edge. Each row carries `stage_scores`, its summed public and private scores and points over each stage's tasks, from what its audience may see, so the client never sums them. A stage or task view ranks its rows with the same key, so ties there also list by the shown name, and lists the unranked after them; a task view also places its Baseline row where its score falls. A miss builds the board under `cache_lock` (single flight); other requests poll for up to 2 seconds, then build without the lock.
- **Page.** `leaderboard_page` reads `head`, the view and the viewer's row index in one `HMGET`, then the page's rows in a second, and joins the stored bytes into the response without parsing them: `items`, `total`, `page`, `pages` and `per_page` as in the other paged lists, the view's `has_private_scores` and `has_points`, and the header (for staff with `editable_task_ids` and `points_reason_required`). For 2,000 competitors and 6 tasks a page of 100 rows is about 110 KiB for a competitor and 210 KiB for staff, where the whole leaderboard was 2 MiB and 4 MiB.
- **Own row.** A competitor's response also carries `own_row`: their row, its rank in the view and the page that lists it, even when that is another page. It is the only per-student part, added to the response from the shared board and never stored in it. Competitor rows carry no user id (only the alias, the anonymity flag, the name where it is shown and the points): ids are UUIDv7, which would order the rows by registration and undo the aliases. The client marks the competitor's own row by matching it to `own_row`.
- **HTTP.** The response carries `ETag: "<version>-<audience>-<view>-<page>-<per_page>-<user>"`, where the user part is the competitor's id (empty for staff), and `Cache-Control: private, no-cache`. A request whose `If-None-Match` matches gets 304 with no body; the client keeps its cached data.
- **No other student's data.** A competitor takes their own names from `GET /api/auth/me`. Competitor rows carry rank, task and stage ranks, the user's id, alias and anonymity flag (names only where the identity rule allows them), scores, points and `has_submitted`; never submission ids, runtimes or submission times. Staff rows keep the counted runs and their times.

The scores CSV and the official ranking (`build_official_ranking`) are never paged: they rank every row from the database.

SSE capacity is governed by `SSE_MAX_GLOBAL` (default `2000` concurrent connections platform-wide) and `SSE_MAX_PER_USER` (default `15` per client). Docker Compose loads `.env` into the services, so both can be overridden there.

---

## 9. Automated & Manual Backup Retention Architecture

| Backup Type | Trigger Frequency | Retention Policy | Management & API Constraints |
| :--- | :--- | :--- | :--- |
| **Auto-Backup (full)** | Every **6 hours**, during active competitions and when idle. | Keeps the newest **3** (`BACKUP_RETENTION_COUNT`). Older ones are purged automatically. | System managed (`auto_YYYYMMDD_HHMMSS.tar.gz`). Cannot be deleted manually via API (returns HTTP 403). |
| **Auto-Backup (database only)** | Every **20 minutes** during active competitions. | Keeps the newest **18** (`BACKUP_DB_RETENTION_COUNT`), about 6 hours of history, which reaches back to the previous full backup. | System managed (`auto_db_YYYYMMDD_HHMMSS.tar.gz`). Cannot be deleted manually via API (returns HTTP 403). |
| **Manual Backup** | Triggered on demand via **"Force Backup Now"** button. | Retained **indefinitely**. Never auto-deleted by retention routines. | Administrator managed (`manual_YYYYMMDD_HHMMSS.tar.gz`). Downloadable or deletable via Admin Panel. |

Full archives contain a PostgreSQL dump (`pg_dump`) and the `uploads/` assets in a `.tar.gz`; database-only archives contain the dump alone. Rotated log files (`*.log.N`) are left out, and so are `uploads/environment_packages/` (temporary nanoColab packages, rebuilt from the task files) and `uploads/hf/` (Hugging Face ZIPs, which an admin uploads again; exports record their sha256) and `uploads/.incoming/` (uploads in progress). Archives use the fastest gzip level (`gzip -1`), since task data is mostly already compressed; `pg_dump` is bounded by `BACKUP_TIMEOUT` (600 s) and `tar` by the larger of `BACKUP_TIMEOUT` and `BACKUP_UPLOADS_TIMEOUT` (3600 s). Before each backup the server requires free disk space of at least twice the previous backup of the same kind, and at least `MIN_BACKUP_DISK_GB`. A failed automatic backup is not counted as done and is retried at the next 20-minute check, and at most one automatic backup is queued or running at a time.

---

## 10. Worker Hardware Budgets

During initial setup (`make setup-worker`), workers inspect total CPU cores (`nproc`), RAM (`/proc/meminfo`), and GPUs (`nvidia-smi`), reserving 1 CPU core and 4 GB RAM for system overhead.

### Runtime Memory and CPU
A notebook run gets exactly its stage's compute (section 5), never less, so it behaves as in the stage's workspaces. Each worker has a sandbox size per run (`submission_runner.sandbox_size`), and `worker_utils.sandbox_fits` checks the run against it before anything else:
```text
sandbox memory = GPU_RAM_PER_TASK_GB if the run has a GPU else CPU_RAM_PER_TASK_GB
sandbox cpus   = GPU_CORES_PER_TASK (GPU run, when set) or CPU_CORES_PER_TASK (when set)
                 or all cores minus RESERVED_CPU_CORES
fits           = stage memory_gib <= sandbox memory
                 and stage cpu_cores <= sandbox cpus
                 and (no GPU, or the stage's gpu_type == WORKER_GPU_TYPE)
```

A run that fits gets `--memory` (with swap off) of the stage's `memory_gib` and `--cpus` of its `cpu_cores`. A run that does not fit is refused: its log says what the stage needs and what the worker gives, and it ends as `failed_infra` with `failure_code` `worker_capacity`, so it never counts against the student, and the worker reports the problem `worker_capacity`. The server offers a GPU type in the setup forms only when a live worker on `gpu_queue` reports it as `WORKER_GPU_TYPE` (or, without evaluation workers, every type nanoColab offers), and refuses a GPU type no live worker has with `ERR_GPU_TYPE_NO_WORKER` (422). The alert `ENVIRONMENT_NO_WORKER` (section 11) names a stage that no live worker could run.

Worker routes (`/api/worker/*`, `/api/workers/logs`) rate-limit each worker by the id in its signed token, so several workers behind one address or NAT each get the full limit; a request without a valid signature is limited by its address. Working out the key verifies the signature but does not use up the token's nonce.

On the `worker_ready` signal, workers write their hardware specification to the Redis coordination client (`worker_spec:<hostname>`) and a background thread refreshes it every `WORKER_HEARTBEAT_SECONDS` (default 30), together with the queues the worker consumes and `last_seen`. The specification includes `gpu_type` (`WORKER_GPU_TYPE`) and the sandbox sizes `cpu_sandbox` and `gpu_sandbox` (`memory_gib`, `cpu_cores`), from which the server decides which stages a worker can run. The key expires after one day, and a worker deletes it on a clean shutdown; a worker counts as online while its last heartbeat is younger than `WORKER_HEARTBEAT_STALE_SECONDS` (default 90). The heartbeats feed the status endpoints (section 11). Worker registration is fully signal-driven — no registration task exists.

---

## 11. Status and Health Endpoints

| Endpoint | Access | Purpose |
| :--- | :--- | :--- |
| `GET /api/health` | Public | Liveness: database, cache Redis, broker Redis and disk. Returns 200 or 503 and is used by the container health checks. It never checks workers, so a missing worker cannot make the API look down. |
| `GET /api/status` | Public | Coarse status for uptime checks and the server clock: `status`, `components` (`api`, `scoring`, and `workspaces` or null), `updated_at` and `server_time`. Sent with `Cache-Control: no-store`. `server_time` (milliseconds, `Z`) is read on every request, never taken from the cached snapshot, so clients can compute their clock offset from it. |
| `GET /api/admin/system-status` | Admin | The whole snapshot: components with their reasons, checks, alerts, queues, workers, submission counts (with `failed_infra_last_15m` and `slots`, the concurrency of the online workers that consume `cpu_queue` or `score`), workspaces, `server_version` and `updated_at`. |
| `GET /api/jury/system-status` | Jury | The jury's projection of the same snapshot (see below). |

The Admin Panel's **System status** page calls the endpoint of the viewer's role every 15 seconds while the tab is visible and shows how old the snapshot is; the sidebar entry shows the number of alerts.

### The snapshot

`services/status_service.py` gathers the readings and `services/status_checks.py` turns them into components, checks and alerts with pure functions, so every threshold is tested without Redis or a database. The readings are worker heartbeats, broker queue lengths, the `INFO` of both Redis instances, database counts, the free space of the uploads and logs disks, and markers that jobs write. Web processes never call Celery `inspect` or nanoColab; a guard test checks that no request does. One process at a time computes the snapshot, under a lock; it is cached for `STATUS_CACHE_SECONDS` (default 30) in the cache Redis and in each process, and a request that misses while another process computes gets the previous snapshot.

### Components, checks and alerts

- **Components** say what users feel, in the Statuspage words `operational`, `degraded_performance`, `partial_outage` and `major_outage`. The overall `status` is the worst component, and `reasons` lists the causes per component.
- **Checks** say whether each part of the platform is healthy: `ok`, `warning`, `error` or `unknown` (no reading), with the values observed and `at`, the time of the reading (for example the last scheduler tick or the last backup). An operator acts on them; users do not feel most of them.
- **Alerts** say what to act on: `key`, `severity` (`error` or `warning`), `code`, `params`, `since` and `link` (the Admin Panel `section`, plus `challenge_id` and `task_id` where they apply). Errors come first, then the oldest. The administrator guide lists each alert and what to do.

| Component | Rule |
| :--- | :--- |
| `api` | `major_outage` when the database does not answer or the broker Redis is down, loading or failing to write its AOF. `degraded_performance` when the cache Redis does not answer or the broker Redis has less than `REDIS_HEALTH_MIN_FREE_PERCENT` (default 10) of its memory free. |
| `scoring` | `major_outage` when no live worker consumes `score` (`SCORING_NO_SCORER`). `partial_outage`, with `NOTEBOOK_RUNNER=workers` only, when no live worker consumes `cpu_queue` (`SCORING_NO_CPU_WORKER`: file tasks are still scored) or `gpu_queue` holds waiting runs but no live worker consumes it; and, in either mode, when scoring is stuck: a score worker (and, with workers, a CPU worker) is online, runs wait, the oldest for more than 15 minutes, and none finished in the last 15 minutes. `degraded_performance` when the oldest queued run has waited longer than `STATUS_QUEUE_DEGRADED_SECONDS` (default 600); when platform failures (`failed_infra`, except the evaluator errors that `EVALUATOR_FAILING` reports per task) in the last 15 minutes reach both `STATUS_PLATFORM_FAILURE_MIN` (default 3) and `STATUS_PLATFORM_FAILURE_RATIO` (default 0.2) of the finished runs; or when the scheduler is stale or an internal worker is down. |
| `workspaces` | Null unless nanoColab is configured and an enabled environment is in its window (from `NANOCOLAB_AUTO_PUBLISH_LEAD_HOURS` before its start until its end plus the grace). `major_outage` when nanoColab has failed for more than 180 seconds while a window is open; `partial_outage` when an environment in its window reports a problem, or a stage has started without being published; `degraded_performance` when a published environment in its window has been preparing longer than `NANOCOLAB_PREPARING_ALERT_MINUTES` or its status is stale. |

| Check | Warning | Error |
| :--- | :--- | :--- |
| `database` | Slower than 500 ms | No answer |
| `broker_redis` | More than 80 % of its memory used, or AOF off | Down, loading, or AOF failing |
| `cache_redis` | No answer | |
| `scheduler` | No tick for `STATUS_SCHEDULER_STALE_SECONDS` (default 120), or no long-task worker online | No tick for five times as long, or no internal worker online |
| `backups` | The last database backup is older than two backup intervals, or the last full backup older than two `BACKUP_UPLOADS_INTERVAL_SECONDS` | The last backup failed, the backup disk lacks the room the next backup needs, the database backup is older than three intervals, or none exists while a competition runs |
| `server_disk` | Less than `STATUS_DISK_WARN_GIB` (default 5) GiB or 10 % free | Less than 1 GiB free |
| `workers` | A worker stopped sending heartbeats, runs another version or build, or has less than `STATUS_WORKER_DISK_WARN_GIB` (default 2) GiB free | A worker runs other queue priority steps, or has less than 1 GiB free |
| `nanocolab` | Workspaces are enabled and no sync reached nanoColab for three `NANOCOLAB_SYNC_INTERVAL_SECONDS` | Unreachable for more than 180 seconds while a window is open |

The **Queues** list starts with `score`, `cpu_queue` and `gpu_queue` (only `score` with `NOTEBOOK_RUNNER=none`), listed even without consumers, then any other queue a live worker reports. The `nanocolab` check is null when nanoColab is not configured. A version or build mismatch is only a warning: a worker of another build still evaluates. A mismatch of the queue priority steps is an error, because that worker skips some priorities' runs.

With `NOTEBOOK_RUNNER=workers`, `ENVIRONMENT_NO_WORKER` names every stage (or competition without stages) that has notebook tasks, has not ended and whose machine nanoColab has confirmed, when no live worker consumes its queue with a sandbox that fits its compute (the same `sandbox_fits` as the worker, read from the heartbeats' `cpu_sandbox`, `gpu_sandbox` and `gpu_type`). It is an error from the owner's start, when its runs would end as platform errors, and a warning before. Admins and the jury of that competition see it.

Each alert's first-seen time is kept in the broker hash `status:alerts:since`. An alert that disappears from one snapshot is still shown in the next one (like Prometheus `keep_firing_for`), so a short recovery does not make it flap; after that its entry is removed.

### Markers and heartbeats

Jobs leave markers in the broker Redis, and the snapshot reads them instead of asking the jobs:

| Key | Written by | Kept |
| :--- | :--- | :--- |
| `system:scheduler_tick` | The watchdog and the leaderboard rebuild, on every run (broker clock) | 1 hour |
| `backup:last_failure` | A failed backup; the next successful backup deletes it | 7 days |
| `nanocolab:contact` | Every environment sync: the last success, and the last failure with its error | 24 hours |
| `worker_problem:<worker>` | A run that failed on the platform: `hf_cache`, `sync`, `sandbox`, `gpu`, `environment_image`, `worker_capacity` or `platform`; the worker's next normal run deletes it | 1 hour |
| `worker_spec:<worker>` | The worker's heartbeat (see section 10); deleted on a clean shutdown | 24 hours |

A heartbeat carries the worker's queues, hardware, queue priority steps, `version` (the package version plus the build id), `disk_free_bytes` (the fuller of the Hugging Face cache and run directory disks) and `last_seen` on the broker clock. A worker that stops cleanly deletes its heartbeat, so only a lost worker shows as offline. The build id comes from `LAVBENCH_BUILD`, a build argument of the backend and worker images that `scripts/deploy-server.sh` and `scripts/deploy-worker.sh` set to the short git commit; the version then reads `<package version>+<commit>`, a PEP 440 local version label. Without it the version is the package version alone.

### Jury projection

`GET /api/jury/system-status` reads the same snapshot and keeps only symptoms: `status`, `components` and `reasons`; the scoring alerts (`SCORING_NO_SCORER`, `SCORING_NO_CPU_WORKER`, `SCORING_STUCK`, `SCORING_DELAYED`, `PLATFORM_FAILURES`) and the environment, task and evaluator alerts (`EVALUATOR_FAILING`) of the jury member's own competitions; the submission counts; the workspaces of its own competitions; and `updated_at`. It has no hosts, queues, checks or backups.

### Maintenance on a broadcast queue

The evaluation queues carry only notebook runs. The weekly Docker image prune (`docker-prune-weekly`, which also removes unused environment images, section 5) and the daily task-directory sweep (`task-dir-sweep-daily`) go to `host_maintenance`, a Celery `Broadcast` queue (Celery "Routing Tasks > Broadcast"): every worker subscribed to it gets its own copy. The CPU worker of each evaluation host subscribes with `-Q cpu_queue,host_maintenance` (`backend/worker-entrypoint.sh`, `scripts/deploy-worker.sh`); the GPU worker does not, so each host runs the maintenance once. A guard test checks that no beat entry targets `cpu_queue` or `gpu_queue`. Over Redis a broadcast is PUB/SUB, so a host that is offline when beat sends a run misses that run; the next daily or weekly run catches up. The broker transport sets kombu's `fanout_prefix` and `fanout_patterns`, so broadcasts stay within this database and routing key.

Before this change, beat sent the maintenance jobs to `gpu_queue` too, where a stack without a GPU worker kept them forever and scoring showed `partial_outage`. The administrator guide gives the one-time purge for such stacks.

### Capacity settings

- **Web workers.** Gunicorn runs `GUNICORN_WORKERS` gevent workers; compose sets it to `BACKEND_CPUS` (default 4), one per CPU of the backend's quota. Gunicorn keeps idle connections for 75 s, longer than nginx's 60 s, so nginx never reuses a connection gunicorn is closing.
- **Container caps.** PostgreSQL gets `DB_CPUS` (default 2) and `DB_MEMORY` (default 2 GiB); nginx gets `FRONTEND_CPUS` (default 1) and 512 MiB. The review measured PostgreSQL at its old 1 CPU saturating at about 125 competition reads per second, and nginx at 0.5 CPU at about 58 leaderboard responses per second.
- **nginx.** The entrypoint starts one worker per CPU of the quota (`NGINX_WORKER_PROCESSES`, set from `FRONTEND_CPUS`; `auto` would count every CPU of the host). `nginx.main.conf` sets `worker_rlimit_nofile 65536` and `worker_connections 8192`, and compose raises the container's descriptor limit to 65536; each proxied SSE stream holds two descriptors. API responses are buffered (`proxy_buffering on`, up to 256 KiB in memory per response, nothing written to disk), so a slow client never holds a gunicorn greenlet; SSE responses opt out with `X-Accel-Buffering: no`. nginx keeps up to 32 idle connections to gunicorn per worker (`upstream backend_api`). The body caps of the upload, submit, notebook parse and worker locations follow the backend's size settings: the entrypoint renders `nginx.site.conf.template` from the same variables (`MAX_NOTEBOOK_BYTES`, `MAX_SUBMISSION_REQUEST_BYTES`, `NANOCOLAB_EXPORT_MAX_BYTES`, `CHALLENGE_ARCHIVE_MAX_COMPRESSED_BYTES`, `TASK_FILE_MAX_BYTES`, `HF_ZIP_MAX_BYTES` and the worker body limits), which compose passes from `.env`, and sets each cap to the backend's limit plus 1 MiB of request framing, so raising a limit needs no nginx change and a file over its limit still reaches the backend, which answers with its 413 and the limit. Flask's `MAX_CONTENT_LENGTH` is the largest of these settings plus the same framing, so Werkzeug never cuts short a body a setting allows.
- **Internal workers.** Compose runs two internal workers from one definition: `celery_worker` (`-Q celery,internal`) for the short periodic jobs (leaderboard rebuild every 20 s, watchdog, backup check, debounced baselines, sync dispatch) and `celery_worker_long` (`-Q internal_long`) for `run_backup`, `sync_environment`, `reconcile_nanocolab_events` and `sweep_upload_store`, which can run for most of an hour. Celery's `task_routes` send those four to `internal_long`, so a backup never holds the slots of the leaderboard rebuild and its beat messages no longer expire behind it. No internal worker receives `EVALUATION_SPLIT_SECRET`. Workers get no `env_file`, only an explicit allowlist of settings: one shared list for every worker that boots the app (the database, Redis and Celery connections, `PG_STATEMENT_TIMEOUT_MS`, the Redis pool, `MAX_LOG_CHARS` and the run dispatch settings, since baselines can be dispatched from any of them), to which the internal workers add the backup and nanoColab settings and the score worker its scoring settings. `backend/tests/test_load_settings_pytest.py` assigns every Celery task and worker signal hook to the workers that run it, with the modules it calls, and fails when one is unassigned or when that code reads a setting missing from the worker's allowlist; it follows calls within a task's own file and the listed modules, not further.
- **Score worker.** `celery_score` (container `lavbench_score`, the backend image, `WORKER_ROLE=score`, `-Q score`) scores `SCORE_WORKER_CONCURRENCY` submissions at once (default 6) with one CPU per slot (its CPU quota, and `OMP_NUM_THREADS=1` so each slot stays single-threaded), `SCORE_WORKER_MEMORY` (`6g`) and at most 512 processes and threads, with all capabilities dropped, `no-new-privileges`, no Docker socket and an explicit environment allowlist: the database, the broker, the cache, the upload volume, `EVALUATION_SPLIT_SECRET` and the scoring settings. Measured on the compose stack, with 2,000 file submissions of a 100,000-row regression task queued at once on an 8-core host shared with other work: one score costs about 0.45 CPU seconds with the built-in metrics (median 0.33 s per score; 4 slots drained the 2,000 in 248 s, 8.1 per second) and about 1.3 CPU seconds when a custom evaluator scores it too, mostly starting the sandboxed interpreter and importing pandas (median 1.0 s; 4 slots drained the 2,000 in 636 s, 3.1 per second; 6 slots on the same host, which gave them 3.7 CPUs on average, drained the 2,000 in 682 s, 2.9 per second, at 1.26 CPU seconds per score). 2,000 submissions in the last 10 minutes of a contest are 3.3 per second, so the default 6 slots, given their 6 CPUs, score 100,000-row tasks with a custom evaluator without a backlog (about 4.6 per second). Size `SCORE_WORKER_CONCURRENCY` (and the CPUs behind it) at 1.25 × the peak submissions per second × the CPU seconds per score: 5.4 slots for this task, 2 with the built-in metrics only, and 10 to 19 for a task with a million rows (2.3 to 4.5 s per score).
- **Worker versions.** Workers report their queue priority steps in the heartbeat. A worker with other steps (another LavBench version, or one too old to report them) does not take every priority's runs, so the **System status** page marks it "Update needed", raises `WORKER_PRIORITY_MISMATCH` and the server logs a warning: update workers and the server together.
- **Redis connections.** Every process uses a `BlockingConnectionPool` per Redis instance, with `REDIS_POOL_MAX_CONNECTIONS` connections (default 200): when all are in use, a caller waits up to `REDIS_POOL_TIMEOUT_SECONDS` (default 2) instead of failing at once. Checks that guard security fail closed when Redis cannot answer: a token whose revocation cannot be checked gets `ERR_AUTH_UNAVAILABLE` (503), and a request a rate limit cannot count gets `ERR_SERVICE_BUSY` (503), both with `Retry-After: 5`. Revocations recorded in the same process are still honoured without Redis. Caches and status reads fail open.
- **Lock flags.** `mode_locked` and `files_locked` are computed only for admin and jury views, which edit tasks; competitor views of a competition, a task or the leaderboard skip both queries and show them as false. `mode_locked` for one task (checked at submit and task edit) is an `EXISTS` probe that stops at the first competitor submission.

---

## 12. nanoColab Environments

LavBench drives nanoColab's `/v1` API; nanoColab calls LavBench only to deliver JupyterLab's Run and submit, signed (`POST /api/nanocolab/workspace-submissions`, see the integration note). The contract is nanoColab's OpenAPI file, vendored at `backend/tests/contracts/nanocolab-v1.openapi.json` and compared with nano-colab's `dev` by the CI job `nanocolab-contract`, and `docs/source/ops/nanocolab-integration.md` records the rest. With `NANOCOLAB_API_URL` unset, every environment route answers `ERR_NANOCOLAB_DISABLED` (404), except `GET /api/environment/images`, which answers `available: false` so the admin forms leave the environment and workspace sections out. Without it there are no notebook tasks either (section 5). Whether a task's owner has workspaces comes only from `environment_service.workspaces_on` through the task's `submit_paths` (section 4); the student task page requests its environment and opens the live stream only when they include `workspace`.

| Piece | Where | What it does |
| :--- | :--- | :--- |
| Client | `services/nanocolab_client.py` | Bearer key from `NANOCOLAB_API_KEY_FILE`, HTTPS only (plain http only to localhost with `NANOCOLAB_ALLOW_INSECURE_HTTP`), no redirects. A refusal is read as RFC 9457 problem details: its `code`, `detail` and extension members (`fields`, `limit`, `retry_after_seconds`, `block_recorded`), and `PROBLEM_TO_ERR` in `services/nanocolab_problems.py` is the one table that turns each code into a LavBench error; an unknown code falls back by status, so a 5xx or 429 is `ERR_NANOCOLAB_UNAVAILABLE`. `Retry-After` is read in both forms (seconds or an HTTP date), and an edge 429 without a body counts as busy for `NANOCOLAB_BUSY_RETRY_SECONDS`. Each call has one deadline for all its attempts (`NANOCOLAB_TIMEOUT_SECONDS`, 10 s), so a timeout is not retried; a fast 502, 503 or 504 is retried with full-jitter exponential backoff (`NANOCOLAB_MAX_ATTEMPTS`, `NANOCOLAB_RETRY_BASE_SECONDS`), `CONCURRENT_UPDATE` and `IDEMPOTENCY_REQUEST_IN_PROGRESS` once after their `Retry-After` within the deadline, and any other `Retry-After` is passed back instead of slept on. Only background jobs retry: a web request never waits, so there each of these answers busy at once with its `Retry-After`. A restart carries an `Idempotency-Key` (an RFC 9651 string), the same on every attempt. A process runs at most `NANOCOLAB_MAX_CONCURRENT_CALLS` (16) calls at once, and a circuit breaker in Redis, shared by every process, fails calls at once for `NANOCOLAB_BREAKER_COOLDOWN_SECONDS` (30) after `NANOCOLAB_BREAKER_FAILURES` (5) failures in a row within `NANOCOLAB_BREAKER_WINDOW_SECONDS` (30), then lets one trial call through; without Redis it lets every call through. Both refusals answer `ERR_NANOCOLAB_UNAVAILABLE` (503) with `Retry-After`. Request routes end their database transaction before calling nanoColab (a launch writes the workspace row afterwards), except an extension, whose new end is committed only once nanoColab accepts it. |
| Setting | `models/environment.py`, `environment_service.apply_workspace_setting` | `WorkspaceSetting` (table `workspace_settings`, one row per competition, keyed by `challenge_id`) is the single source of truth for a competition's workspaces and its default environment: `enabled`, `auto_publish`, `python_version`, `requirements`, `lock`, `profile_id`, the profile's `cpu_cores` and `memory_gib` (snapshotted at save, so stages are derived without asking nanoColab; null until nanoColab has confirmed the profile), `gpu_type`, `workspace_gib` and `archive_until`. It is created with the competition and saved with the competition form (`workspace` in `POST`/`PUT /api/challenges`); the environment fields are checked and resolved as in section 5. The CPU profiles come only from `/v1/limits` (`compute.cpu_profiles`, the first one the default) and the GPU types from `compute.gpu_types`, offered only when a live worker has them (section 10). |
| Environment | `models/environment.py` | The runtime state, one per stage, or per competition when it has no stages (`Environment`, a check constraint keeps exactly one owner): package, asset version, event id, `published_at`, status, the image build (section 5), and a copy of the setting. `apply_workspace_setting` rewrites that copy on every unpublished environment whenever the setting is saved or a stage is created, edited or deleted, keeping a stage's own environment and compute when `follows_default` is off and a frozen environment's choice; published environments are never rewritten. `services.stage_service.stages_of` is the one rule for who owns the tasks: once a competition has a stage, every task belongs to a stage (the task routes and `workspace_owners` use it, and the import checks the same rule), so the competition-level environment serves only a competition without stages. The admin view's `disk_gib` is `workspace_gib` plus the package size (public files, starter notebooks and the unpacked Hugging Face files) rounded up to whole GiB, measured from the task files, so an HF upload or removal shows at once; nanoColab receives the work space only and adds the package itself. Creating the first stage moves the competition's tasks into it (audited with `moved_task_ids`), and a stage that still has tasks cannot be deleted (`ERR_STAGE_HAS_TASKS`, 409, with the `count`). `apply_workspace_setting` then switches an unpublished competition environment off and keeps it with its draft event, so deleting every stage later turns the same environment and event on again; a published one refuses new stages (`ERR_ENVIRONMENT_LOCKED`). A competition without stages gets no first stage once it has started (`ERR_FIRST_STAGE_AFTER_START`, 409, in `stage_create_blocked`), since its started tasks would move into a new window. `Workspace` maps a student to their nanoColab workspace, created on the first "Open workspace". |
| Package | `services/environment_package.py` | One deterministic ZIP per version: a folder per task named by `Task.folder_name`, holding the task's public files and its baseline as `solution.ipynb`, plus the root `models/` and `datasets/` from every task's Hugging Face ZIP (hidden entries left out, streamed entry by entry; the same ZIP in two tasks ships once, and a folder in two different ZIPs ships once when both hold the same paths and every file has the same SHA-256, computed while the package is built, otherwise `ERR_HF_FOLDER_CONFLICT`). Hidden files (`utils.files.task_file_visibility`) never ship. `ZIP_STORED`, ZIP64 when needed, sorted, 1980 timestamps, mode 0644, at most nanoColab's published `assets.zip_max_bytes` (10 GiB on Cloud Storage, 5 GiB on an S3-compatible store) and `assets.files_max` (2,000 files), and `events.export_paths_max` (16) export paths, one per notebook task and two per file task (`ERR_ENVIRONMENT_TOO_MANY_TASKS`); the version is `lb-<12 hex of the content digest>-v1`. |
| Sync | `services/environment_service.py`, beat `tasks.sync_environments` | Every `NANOCOLAB_SYNC_INTERVAL_SECONDS` (60) the beat queues one `tasks.sync_environment` on the `internal_long` queue per enabled environment and per environment whose image is still to be built; applying the setting queues one for each of them too. A run follows the image build (section 5), builds and uploads the package when the files changed (signed-URL PUT with progress, then `complete`); the change check fingerprints the public files by name, size and mtime and the HF data by each task's ZIP sha256, so an unchanged package is never unzipped, PUTs the full event once the image is READY, publishes when "Publish automatically" is on and the start is within `NANOCOLAB_AUTO_PUBLISH_LEAD_HOURS`, caches readiness in Redis and signals `/api/challenges/<id>/environment/live`. For a published stage or competition from `NANOCOLAB_ROSTER_LEAD_HOURS` (24) before its start until the start, the run then sends the roster (`POST /v1/events/<id>/workspaces`, actor `lavbench:job:sync_roster`, role `SYSTEM`) in batches of nanoColab's `roster.users_per_request_max`: every registered student's workspace record, so the start minute only starts servers. It goes after the event PUT, so the attendance already covers every student; a changed set of students is sent at the next run and an unchanged one every 10 minutes, audited as `roster_sync` only when the set changed. Until nanoColab creates disks for these records (its disk operations), their disks stay `PENDING`, which is expected. The beat also refreshes the cached limits. Runs of one environment are serialized by `cache_lock`, and a run has its own Celery time limits (50 min soft), long enough to build and upload a 10 GiB package. Environments past their end plus grace are not queued, unless their image is still to be built: the build then finishes for staff runs, without the event, package or workspaces. Publish first checks that the uploaded package still matches the task files; if not, it queues a sync and answers `ERR_ENVIRONMENT_PREPARING`. |
| Cancel | `cancel_events`, `reconcile_events`, beat `tasks.reconcile_nanocolab_events` | Deleting a stage or a competition cancels the nanoColab events of its environments. Every 10 minutes, under its own lock, a separate beat task lists the client's own events (`GET /v1/events`) and cancels up to 20 per run whose id has LavBench's form and whose stage or competition LavBench no longer has, which retries a cancel that failed during a delete. It cancels only events that `GET /v1/events` reports as never published (`published_at` null), since LavBench deletes only unpublished owners; a published event that LavBench does not know is logged and left alone, and while LavBench knows no event (an empty or restored database) the task cancels nothing. The same task cancels, up to the same 20 per run, the draft event of every environment whose stage or competition has ended without being published (`_cancel_ended_drafts`, audited), and forgets its event id. A cancel cannot be undone and nanoColab refuses later writes to a cancelled event, so switching an environment's workspaces off, or retiring the competition environment for the first stage, keeps the draft. |
| Export | `workspace_source`, `read_latest`, `export_describe`, `fetch_export`; `services.submission_fetch` | Reads files of the student's own workspace by run: `latest.json` names the newest run, then the run's files are streamed with `export/raw`, checked against their size and sha256 (the notebook preview's `export/describe`, a file task's commitment) and capped at `NANOCOLAB_EXPORT_MAX_BYTES`. The transaction ends before any call, and every export is audited (`export`). |
| Event | `event_payload` | `ends_at` is the owner's end plus `DEADLINE_GRACE_PERIOD_SECONDS` until publish. The `ends_at` of the publishing PUT is stored on the environment (`closes_at`) and sent unchanged afterwards, so a later change of the grace setting does not move a published event; an extension moves it by the same amount as the end. `max_attendance` is the registered students plus `NANOCOLAB_ATTENDANCE_HEADROOM_PERCENT` (at least 2), and `retention_days` runs to the archive date, which is the end plus 30 days unless the admin picks one; an extension moves a picked date along with the end. Both stay within nanoColab's published limits. After publish they only grow, as nanoColab requires: a late registration raises the attendance, and each raise is audited (`attendance_raised`, `retention_extended`). `image_id` is the built image's, and LavBench stores the `environment_digest` of nanoColab's answer to compare it with the image's digest (section 5). `profile` carries `compute_kind` (`GPU` with a `gpu_type`, else `CPU`), `cpu_cores`, `memory_gib` and `disk_gib`, the work space only. `idle_shutdown_seconds` is always null, so nanoColab never stops a server inside its window. `actor_role` is `SYSTEM` for the sync job and `STAFF` for an admin's publish or a staff extension. |
| Limits | `services/nanocolab_limits.py` | `GET /v1/limits`, kept in Redis (`nanocolab:limits`) and refreshed with `If-None-Match` at most every five minutes, nanoColab's `max-age`, by the sync, the catalog and the setting checks; an outage keeps the last copy for a week. `current_limits()` never calls nanoColab and gives the work space range, the CPU profiles and GPU types, the attendance and retention caps, the package and export-path caps and the roster batch size. There are no built-in defaults: until nanoColab has sent valid limits, or when its answer lacks a value LavBench reads, `current_limits()` raises `LimitsUnavailableError`, and everything that needs them answers like an unreachable nanoColab (`ERR_NANOCOLAB_UNAVAILABLE`, 503): the catalog, saving a setting with workspaces on or a changed machine, and publish. A new competition then keeps an unchecked choice (section 5), the sync records the problem, and a task data edit skips only the package caps, which the sync and publish check later. A refresh logs any scope the API key lacks. |
| Workspaces | `services/workspace_service.py` | `live_workspaces` reads the event's list (`GET /v1/events/<id>/workspaces`, all pages) at most once per 15 s per stage through a Redis lock, with no transaction open, into one Redis hash per stage: a `head` field (when the list was read, whether it succeeded, nanoColab's `generated_at` and `sources`) and a `u:<external user id>` field per student, replaced whole in one `MULTI`/`EXEC` transaction. A student's card and a single action read only the head and their own field (`HMGET`), and only the staff list reads the whole hash. A failed call keeps the last copy and marks it `stale`. `workspace_state` is the one mapper from a row to a state, in this order: `closed` (archived, purged or past the end), `kept_closed`, `restarting` (an active operation), `problem`, then the server's `starting`, `stopping`, `running` or `stopped`, `not_opened`, and `unknown` when nanoColab's controller has not reported for 45 s. `workspace_actions` is the one place that decides what a viewer may do: admins `open` (staff access, running only), `restart` (running, problem or unknown; nanoColab restarts only a running or failed server), `stop`, `release` (kept closed) and `end_access`; students `restart`; the jury nothing. An action writes only its changed field into the shared copy, so every page sees it before the next list, and signals only that student's channel (`environment_<challenge>_user_<user>`), which the staff's streams hear through a pattern subscription; bulk actions and stage changes signal the whole competition. |

**Roles.** Admins choose the setting and the stages' environments, ask for a failed build again, publish, extend the competition and its stages, and stop, keep closed, release, restart or open a student's workspace; the jury reads each environment's status, build, details and workspace list (aliases while double-blind), without nanoColab's raw texts (the status message and the build error), and extends a stage from the stage form (a published stage's extension reaches nanoColab as `STAFF`); students see one word per task (not open, preparing, ready, closed, or unknown while the cached status is stale) and launch or restart their own workspace, once the task's stage has started (`ERR_NOT_AVAILABLE` before, as for the task itself). `student_window` derives that word from `window_state` plus publish and the stored close: closed once the window is closed (final scores, an inactive or archived competition) or the close has passed, not open before publish or the start. An emergency freeze pauses submissions only, so the workspaces stay open through it and the student's card says "Submissions paused". GET routes never call a writing nanoColab endpoint.

**Status.** Admins and the jury see `off`, `uploading` (with a percentage), `preparing` (also while the image is not built), `ready`, `problem` (a package, build or sync failure, a digest mismatch with `ERR_ENVIRONMENT_DIGEST_MISMATCH` (section 5), or a blocked readiness; with nanoColab's message for admins only, the jury gets the code) or `unknown` when the cached readiness is older than `NANOCOLAB_STATUS_STALE_SECONDS`. A published environment that stays `preparing` longer than `NANOCOLAB_PREPARING_ALERT_MINUTES` carries `alert: true`.

**Locks after publish.** The start, the environment (Python version, requirements, image and compute) and the archive date are fixed; a setting change while every environment is published is refused (`ERR_ENVIRONMENT_LOCKED`), and the environment list sends that state as `setting_locked` for the form; otherwise only the unpublished ones take it; the end moves only later, through an extension with a reason before the stored close (`ERR_EXTENSION_TOO_LATE`, see "Times" under "Result rules"). Public task files, the Hugging Face data, the baseline, task moves and deletions are refused (`ERR_TASK_FILES_LOCKED`), and so is a folder rename. Until then a task's folder follows its title, unless an admin set the folder name by hand; a generated name already used in the stage gets a number (`-2`, `-3`, ...), while a taken hand-set name is refused (`ERR_TASK_FOLDER_TAKEN`). Hidden files (`labels.parquet`, `baseline_submission.parquet` and any file uploaded as hidden) and the evaluator may still be replaced, but only by an admin with a typed `reason`, which the audit entry keeps; a file task's baseline is scheduled again. Enabled environments of one competition may not overlap, counting the grace period after each end, because each student has one Hub server (`ERR_ENVIRONMENT_OVERLAP`, checked when workspaces are switched on, a stage is added or a stage moves).

**Routes.** `GET /api/environment/images` (admin) returns `available`, the Python versions, the CPU profiles (with a `default` flag on nanoColab's first), the GPU types a live worker has, the `workspace_gib` range (nanoColab's `disk.work_gib_min` and `work_gib_max`, 10 to 100 GiB; default 10 clamped into that range, which is also what a setting saved without `workspace_gib` gets; null while `available` is false) and the auto-publish lead. `GET /api/challenges/<id>/environments` (admin, jury) lists each environment with its status, `workspace_gib`, `data_gib` and `disk_gib`. Publish, the workspace list, the live stream and the task environment and launch routes act on one environment; extensions go through the competition and stage routes (see "Times" under "Result rules"). A refused setting value names its `field` (for example `workspace.workspace_gib`) and carries extra values such as `min`, `max`, `allowed` or `stages` in the error body.

**Workspace actions.** `GET .../environments/<id>/workspaces` (admin, jury) returns `{updated_at, stale, workspaces}`: each student as `utils.identity` lets the viewer see them (admins also get the `name`), with `state`, `state_since`, `waiting_for_capacity`, `problem` (nanoColab's text for admins only), `last_exit`, `last_activity_at`, `usage` while running, `staff_access` and `kept_closed` (not for the jury) and `actions`. Admin routes under `.../workspaces/<user_id>/` return the changed row and are audited with the student as target: `stop` (30 per minute; `keep_closed` needs a reason of 8 to 500 characters and refuses every launch until `release`), `release`, `restart` (202), `staff-access` (10 per minute; a reason is required) and `staff-access/end`. `POST .../workspaces/bulk` stops or restarts up to `NANOCOLAB_BULK_MAX_USERS` (2,500) students, `NANOCOLAB_BULK_CONCURRENCY` (8, at most `NANOCOLAB_MAX_CONCURRENT_CALLS`) calls at a time, never keeping them closed; it resolves the students in two queries and reads the live list once; `confirm_count` must equal the number selected (`ERR_BULK_CONFIRM_MISMATCH`), and it answers one result per student. Students restart their own workspace with `POST /api/tasks/<id>/environment/restart` (5 per 10 minutes). A restart's `Idempotency-Key` header, if the browser sends one, is hashed with the user and workspace into nanoColab's key, so retrying one click restarts once. A workspace that the roster created but nobody opened is found through the list; one that does not exist yet answers `ERR_WORKSPACE_NOT_OPENED`. A keep-closed stop that nanoColab recorded but the Hub did not finish (502 with `block_recorded`) is audited and answers `ERR_WORKSPACE_STOP_INCOMPLETE` with `Retry-After`, and the row offers `stop` again.

**Staff access.** nanoColab receives the student's alias as `subject_label` and the admin's user id as `staff_external_id`, never a name. The browser posts the single-use token to `launch_url` in a new tab, as a student launch does; JupyterHub then shows its "Authorize access" page once per session, because the staff member opens a server they do not own, and the response's `authorize_access` says so. Access lasts 30 minutes, opening again renews it, and stopping or restarting the server ends it. The student's task card (`workspace.staff_access`) shows the access while it lasts, and every start and end is audited (`staff_access_start`, `staff_access_end`).

**Local stack.** `make dev-nanocolab` starts nanoColab's kind stack (its API, Postgres and RustFS run inside the cluster) when its API does not answer, then LavBench with its workers, and prints the admin login; `make e2e-nanocolab` runs the admin, student and jury paths against it; `make dev-nanocolab-down` stops LavBench and leaves nanoColab's cluster running with its data, and `PURGE=1` deletes both (`backend/README.md`).
