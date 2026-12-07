# LavBench and nanoColab: integration note

This note covers how LavBench drives nanoColab through nanoColab's own `/v1` API, and what LavBench asks of nanoColab for the April 2027 selection round.

**The contract is nanoColab's OpenAPI file,** generated from code: [`docs/api/nanocolab-v1.openapi.json`](https://github.com/Aleksis99/nano-colab/blob/804a98b4060fd9dc90c1f43138e55d400e5b3d69/docs/api/nanocolab-v1.openapi.json) in the nano-colab repository. LavBench vendors that file at `backend/tests/contracts/nanocolab-v1.openapi.json`, contract version 2.3.1 (nano-colab `dev` 804a98b). Its contract tests check both the client and the test fake against it, including that every problem code LavBench maps is in the file's catalogue and that LavBench asks for exactly the scopes the file declares. The CI job `nanocolab-contract` fails when the vendored file and the one on nano-colab's `dev` differ (CONTRIBUTING.md, "The nanoColab contract snapshot").

This note only records what the OpenAPI file cannot say: who calls whom, the environment owner, the environment images, the package, workspaces, submissions, the error mapping, the fallback and the requests. Since its previous version, an event belongs to a stage or to a competition, the admin chooses the workspace setting once per competition, each stage runs in a Python environment that nanoColab builds from the admin's requirements, the package has one folder per task at the workspace root, publishing is manual with an optional automatic switch, and file tasks are submitted straight from the workspace.

## Who calls whom

- **One direction, with one exception.** LavBench calls nanoColab. The only call the other way is JupyterLab's Run and submit, which nanoColab signs (see "Submissions from the workspace"); LavBench accepts no other call from nanoColab.
- **Authentication:** `Authorization: Bearer ncak_<key_id>_<secret>`, read from the secret file named by `NANOCOLAB_API_KEY_FILE` and never logged. The scopes are `assets:write`, `events:read`, `events:write`, `workspaces:launch`, `workspaces:read`, `workspaces:manage`, `workspaces:staff-access` and `workspaces:export`. `GET /v1/limits` reports the key's scopes, and LavBench logs an error naming any that is missing.
  - A key rotation is a planned window outside any contest. Calls in between get 401 (`UNAUTHENTICATED`), which LavBench logs as a configuration error and retries on the next run (request 9).
  - The client's `hub_username_prefix` is `lb-`: every asset version starts with it, and Hub usernames are `lb-<LavBench user uuid>`.
- **Transport:** HTTPS only, no redirects, and one deadline per call that covers every retry (`NANOCOLAB_TIMEOUT_SECONDS`, 10 s; `NANOCOLAB_EXPORT_TIMEOUT_SECONDS`, 30 s read timeout for exports), with full-jitter backoff, a cap on concurrent calls per process and a circuit breaker shared through Redis (architecture, section 12). Plain http goes only to a local host in development (`NANOCOLAB_ALLOW_INSECURE_HTTP`). With `NANOCOLAB_API_URL` unset, the integration is off.
- **Writers.** The sync loop and the admin's Publish and Extend buttons write to nanoColab, one at a time per environment under one lock. The loop runs every 60 s (`NANOCOLAB_SYNC_INTERVAL_SECONDS`) and on every admin save: for every enabled environment it ensures the package, PUTs the full event, publishes when the automatic switch says so, reads readiness and, for a stage or competition close to its start, sends the roster, and a failed call is retried on the next run. Publish and Extend PUT the event at once, so the admin sees nanoColab's answer. Staff actions on one workspace (stop, release, restart, staff access) and a student's restart are single calls made for that person.
- **Limits.** `GET /v1/limits` is cached in Redis and refreshed with its ETag at most every five minutes, by the sync, the setup forms and the setting checks; an outage keeps the last copy for a week. Every bound LavBench checks before calling comes from it (the work space range, the CPU profiles, the GPU types, attendance, retention, the package size and file count, the export paths and the roster batch size). LavBench has no built-in defaults: until nanoColab has sent valid limits, or when its answer lacks a value LavBench reads, everything that needs them answers like an unreachable nanoColab (`ERR_NANOCOLAB_UNAVAILABLE`, 503), a new competition keeps a choice nanoColab has not checked, and its notebook tasks are not ready until it is checked.
- **GETs never write.** No LavBench GET request makes a writing call to nanoColab.
- **Students** reach nanoColab only through calls LavBench makes for them: workspace creation, launch, restart and export. Run and submit in JupyterLab reaches LavBench only through nanoColab's signed call.
- **Readiness** is read once per environment per run, never for a student request. LavBench uses `status` and `message`, and shows a 404 before the first event PUT as "not created yet". Admins see "Ready", "Preparing for N min" or "Problem: <nanoColab's message>". Until nanoColab reports a failed preparation (request 19), the age of "Preparing" is the only signal, and LavBench alerts the admins after 10 minutes (`NANOCOLAB_PREPARING_ALERT_MINUTES`). A cached readiness older than 180 s (`NANOCOLAB_STATUS_STALE_SECONDS`) shows as "Unknown".

## Environments and events

- **The environment owner** is the stage, or the competition when it has no stages. There is one event per owner, with the external id `stage-<uuid>` or `challenge-<uuid>` (LavBench's id of that stage or competition).
- **One setting per competition.** The admin picks the Python version, the requirements, a CPU profile, an optional GPU type, the work space, the automatic switch and the archive date once, in the competition form. Every stage's event is derived from it; stages not yet published follow later changes, published ones keep theirs. An admin may give a stage its own Python version, requirements, CPU profile and GPU type until it is published.
- **Compute.** The CPU profiles come from `/v1/limits` (`compute.cpu_profiles`), the first one preselected as the default, and the GPU types from `compute.gpu_types`, offered, when LavBench runs evaluation workers, only while a live worker has that GPU. Since contract 2.1 nanoColab refuses GPU events (`PROFILE_NOT_ALLOWED`) and `compute.gpu_types` is always empty, so LavBench offers no GPU type until nanoColab adds GPU machine profiles (request 27). A machine stays unset ("Machine not checked yet") until nanoColab has confirmed the profile, and an environment without one runs nothing. LavBench's notebook runs get exactly the profile's `cpu_cores` and `memory_gib`, or the worker refuses them as a platform failure.
- **Environment images.** nanoColab builds every notebook environment, for the workspaces and for LavBench's notebook runs alike; without nanoColab, LavBench offers file tasks only. Architecture, section 5, has LavBench's side.
  - `GET /v1/images` gives the Python bases (`kind` `python`, one per minor version, the default version first) with their `required_packages`, which LavBench resolves into every lock at their exact versions, and the client's own environments (`kind` `custom`). Since contract 2.1 there are no catalogue images (`kind` `base`) and the deprecated `default` is always false; LavBench reads neither, and every event runs an environment LavBench had built. LavBench reads it for the setup forms and before it requests a build; a save that changes neither the Python version nor the requirements does not need it.
  - LavBench resolves the admin's exact pins with uv into a hashed lock (wheels only, Linux x86_64 manylinux_2_28, the chosen Python) and sends `POST /v1/images` with `base_image_id`, `lock`, `name` and `actor`. 201 is a new build and 200 an existing one: the same base and lock give the same image, so stages with the same choice share it. `IMAGE_BUILDS_BUSY` (429) means LavBench asks again in its next sync; `LOCK_*` refusals (422) become errors on the requirements field (`ERR_ENVIRONMENT_REQUIREMENTS_INVALID`), and `PYTHON_BASE_UNKNOWN` (404) an error on the Python version (`ERR_INVALID_PYTHON_VERSION`). When nanoColab refuses a stored lock with `LOCK_REQUIRED_PACKAGE` because an upgrade changed a base's `required_packages`, the sync (or **Build again**) resolves the admin's pins once more against the new required packages and keeps that lock, so no admin has to save again.
  - The sync follows the build with `GET /v1/images/{image_id}`: `build_state`, the `digest` once READY, and the `error` of a failed build, shown to the admins. A failed build is requested again only when the admin asks (**Build again**) or changes the requirements.
  - LavBench's workers pull the image by that digest from the registry nanoColab pushes to (`ENVIRONMENT_REGISTRY`, the same value as `limits.images.environment_registry`). On GCP the worker VM runs as nanoColab's environment pull service account (`roles/artifactregistry.reader` on the environments repository; nanoColab's `docs/deployment.md`, "LavBench's grading workers"), and Docker's credential helper `docker-credential-gcr` in the worker image takes short-lived tokens for it from the metadata server, so no key is stored (request 15; architecture, section 5).
  - LavBench stores the `environment_digest` of every event answer and compares it with the digest its runs use. An unpublished environment whose image nanoColab no longer has (`IMAGE_NOT_FOUND`, `IMAGE_UNKNOWN`) or whose event names another digest is built again. A published one is never rebuilt: on a mismatch LavBench shows `ERR_ENVIRONMENT_DIGEST_MISMATCH` and pauses that stage's notebook runs, and a nanoColab operator must restore the image the event was published with.
- **Every PUT carries the full desired state,** because `EventUpsert` resets omitted fields:

| Field | Value |
|---|---|
| `name` | the stage or competition name (3-200 chars) |
| `starts_at`, `ends_at` | the owner's start; the owner's end + 180 s grace (`DEADLINE_GRACE_PERIOD_SECONDS`), RFC 3339 in UTC. The `ends_at` sent at publish is stored and sent unchanged afterwards, so a later grace change does not move a published event; an extension moves it by the same amount as the end |
| `max_attendance` | automatic: registered students + 5% (`NANOCOLAB_ATTENDANCE_HEADROOM_PERCENT`, rounded up), at least +2, at most `events.max_attendance`. After publish it only grows with late registrations, and each raise is audited (`attendance_raised`) |
| `image_id` | the owner's built image from `POST /v1/images`, always `kind` `custom`; the event is PUT only once that image is READY (nanoColab refuses one still building with `IMAGE_NOT_READY` and a Python base with `IMAGE_IS_PYTHON_BASE`) |
| `profile` | `compute_kind` `GPU` with the chosen `gpu_type`, else `CPU`; the chosen CPU profile's `cpu_cores` and `memory_gib`; `disk_gib` is the work space only (within `disk.work_gib_min` and `work_gib_max`, 10-100 GiB; the default, also when the setting omits it, is 10 GiB clamped into that range), and nanoColab adds the package and filesystem overhead on top |
| `asset_version` | `lb-<first 12 hex of the content digest>-v<N>` (see the package) |
| `export_paths` | per task, relative to `/workspace`, in the hidden folder the Run and submit add-on fills: `<folder>/.submission/submission.parquet` and `<folder>/.submission/solution.ipynb` for a file task, `<folder>/.submission/solution.ipynb` for a notebook task. nanoColab must allow these hidden paths. nanoColab allows `events.export_paths_max` (16) per event, and LavBench refuses more (`ERR_ENVIRONMENT_TOO_MANY_TASKS`, 409, with the `limit`) |
| `retention_days` | days from the event end to the archive date (1 to `events.retention_days_max`, 365): the end plus 30 days unless the admin picks a date, and an extension moves a picked date along with the end. The date may move later, never earlier, and after publish each growth is audited (`retention_extended`) |
| `idle_shutdown_seconds` | always null, so nanoColab never stops a server inside the window |
| `published` | LavBench's state: `false` until publish, then `true` on every PUT |
| `actor`, `actor_role`, `extension_reason` | `lavbench:job:sync` with `SYSTEM` for the sync loop, `lavbench:user:<uuid>` with `STAFF` for an admin's publish or a staff extension (admins, and the jury for a stage); on an extension, the typed reason (at least 8 chars) |

- **Cancel.** Deleting a stage or a competition cancels its event (`POST /v1/events/{external_id}/cancel`, actor `lavbench-sync`). Every 10 minutes a separate beat task also lists LavBench's own events (`GET /v1/events`) and cancels, at most 20 per run, any that is not cancelled yet, has an id of LavBench's own form (`stage-<uuid>` or `challenge-<uuid>`) and whose stage or competition LavBench no longer has, so a cancel that failed during a delete is retried. It cancels only events listed with `published_at: null`: LavBench never deletes a published owner, so a published event it does not know points to a wrong database or a shared key, and is logged and left alone. While LavBench knows no event at all (an empty or restored database), the cleanup cancels nothing. Use one API client per LavBench deployment. The same task cancels the draft event of a stage or competition that ended without being published. An environment that is only switched off keeps its event, because a cancel cannot be undone and the same stage could be switched on again; so does a competition's own environment when its first stage takes over, so that deleting every stage later reuses it.
- **Draft.** Every event PUT, draft included, needs a READY asset and a READY image, so LavBench uploads the package and waits for the build first, and PUTs `published: false` until publish.
- **Publish** is the admin's "Publish to nanoColab" button, with a confirmation. An optional switch, "Publish automatically 24 h before the start" (`NANOCOLAB_AUTO_PUBLISH_LEAD_HOURS`), lets the sync loop publish at that time if the package is READY, and alert the admins otherwise.
- **After publish,** the end only moves later, through an extension with a reason sent before the stored `ends_at`; LavBench applies the same rule from the owner's start even without workspaces, and then makes no call; attendance and retention only grow. Extensions are global; there is no per-student extra time.
  - LavBench locks the other event fields, the public files and the folder names.
  - Hidden files such as the labels may still be fixed in LavBench, with a reason and audited. They never reach nanoColab, so the asset does not change.

## The package

One deterministic ZIP per environment version, built in LavBench from the tasks' public files:

```text
<folder>/                one per task, named from the task title
    <public files>
    solution.ipynb       the file-mode starter, if any, or the notebook-mode baseline
models/<org>/<name>/     from the tasks' Hugging Face ZIPs
datasets/<org>/<name>/
```

- **Folder names** are generated from the task title: transliterated from Bulgarian to Latin, lower-case, special symbols removed (only `a-z`, `0-9` and `-` kept), spaces and runs of separators turned into one `-`, at most 40 characters. They follow the title until publish, unless an admin set the folder name by hand, are unique within the environment, never `models` or `datasets`, and frozen after publish: a later title edit does not rename the folder. A generated name already used in the stage gets a number (`-2`, `-3`, ..., the name trimmed to stay within 40 characters); a hand-set name that is taken is refused (`ERR_TASK_FOLDER_TAKEN`).
- **Hugging Face folders** are the plain folders that `hf download --local-dir` writes, uploaded to LavBench as one ZIP per task (`PUT /api/tasks/<id>/hf-zip`, at most `HF_ZIP_MAX_BYTES`, 10 GiB). Hidden entries such as `.cache/huggingface/` and `.gitattributes` are skipped. A folder used by two tasks goes in once if its files, sizes and CRCs match; if it differs, LavBench refuses the second upload and, as a backstop, the package build (`ERR_HF_FOLDER_CONFLICT`, 409). The entries are streamed from the stored ZIPs into the package, never unpacked on the web host.
- **Hidden files never go in:** labels and baseline submissions stay in LavBench, and so do evaluators.
- **Format:** `ZIP_STORED`, entries sorted, fixed 1980 timestamps, mode 0644, ZIP64 when an entry or the archive needs it (nanoColab's `inspect_zip` accepts ZIP64). At most nanoColab's published `assets.zip_max_bytes` (10 GiB on Cloud Storage, 5 GiB on an S3-compatible store such as the local RustFS, where a package is one upload) and `assets.files_max` (2,000 entries, directories included). LavBench refuses a larger environment instead of sending it, and already refuses an upload of a public file or an HF ZIP that would make the package pass either cap, giving the projected size or file count.
- **Paths:** LavBench checks both the public file names and the Hugging Face folders against nanoColab's `asset_zip.safe_path` rules when they are uploaded to LavBench, so nanoColab never rejects a package for its paths.
- **Version:** `lb-<first 12 hex of the content digest>-v<N>`. The digest is the sha256 of the sorted `<sha256>  <path>` lines of the package's files; the ZIP's own hash is transport only. nanoColab binds a version name to one ZIP hash, so any change to LavBench's builder bumps `-v<N>`.
- **Upload,** as a background job, so the admin's save returns at once and shows progress: skip if `GET /v1/assets/<version>` is already READY; otherwise `POST /v1/assets/<version>/uploads` with `size_bytes` and `sha256`, PUT the ZIP to `upload.url` with exactly `upload.headers` (an S3 grant signs them, and its `If-None-Match: *` makes a repeated PUT answer 412, which LavBench takes as already stored), `POST /v1/assets/<version>/complete`, and poll on every run until READY or FAILED (nanoColab's message goes to the admins).
- **In the workspace,** nanoColab copies the package into the workspace root, as b13c73c already does, without overwriting the student's files on a restart (`cp -Rn`). Each task's folder, `models/` and `datasets/` therefore land at the JupyterLab root, which is the layout LavBench wants: the old request 7 is done as is.

## Workspaces

- **Created ahead of the start.** From `NANOCOLAB_ROSTER_LEAD_HOURS` (24) before a published stage or competition starts until the start, the sync loop sends the roster (`POST /v1/events/{external_id}/workspaces`, actor `lavbench:job:sync_roster`, role `SYSTEM`): every registered student, in batches of `roster.users_per_request_max`, after the event PUT has raised the attendance. A changed set of students goes out at the next run, an unchanged one every 10 minutes; a repeat creates nothing. The records come back with their disk `PENDING` until nanoColab creates disks ahead (its disk operations), which is expected. A late registration's workspace is created by the student's first "Open workspace" (`PUT /v1/events/{external_id}/workspaces/{external_user_id}`), allowed from publish; later clicks reuse it.
- **The live list.** `GET /v1/events/{external_id}/workspaces` gives every workspace's server state, last exit, problem, operation, activity, usage, block and staff sessions. LavBench reads it at most once per 15 s per stage, shared through Redis, for the staff list and the students' cards, and shows a row as unknown when `sources.status_observed_at` is older than 45 s. The staff list's states and actions are in architecture, section 12.
- **Stop, keep closed and release.** Admins stop a student's server (`POST /v1/workspaces/{id}/stop`, `STAFF`); with keep closed (`block: true`, a reason of 8-500 characters) nanoColab refuses every launch, login and start until an admin releases it (`POST .../release`). LavBench keeps no copy of the block: it reads it from the list and maps the launch refusal `WORKSPACE_BLOCKED` to `ERR_WORKSPACE_KEPT_CLOSED`. A 502 with `block_recorded: true` means the block holds but the Hub did not stop the server; LavBench answers `ERR_WORKSPACE_STOP_INCOMPLETE` and offers the stop again. Bulk stop never keeps closed.
- **Restart.** Admins (alone or in bulk) and students restart a running or failed server (`POST /v1/workspaces/{id}/restart`, 202 with the operation). The `Idempotency-Key` is a quoted RFC 9651 string, the same on every retry of one action; a browser's own `Idempotency-Key` header is hashed with the user and the workspace into it, so retrying one click restarts once.
- **Staff access.** An admin opens a running workspace for 30 minutes (`POST /v1/workspaces/{id}/staff-sessions`, renewed by opening again) with a required reason. LavBench sends the student's alias as `subject_label` and the admin's user id as `staff_external_id`, never a name. The admin's browser posts the STAFF launch token to `launch_url` in a new tab; JupyterHub then shows its "Authorize access" page once per session, because the admin opens a server they do not own, and the admin clicks Authorize. The access ends at expiry, on End access (`POST .../staff-sessions/{session_id}/end`), or when the server stops or restarts. The student's task card shows it while it lasts.
- **Launch.** "Open workspace" calls `POST /v1/workspaces/{workspace_id}/launch`. The browser form-POSTs the 60-second, single-use token to the returned `launch_url` (`/hub/launch`) in a new tab.
  - The form must not use `rel="noreferrer"`: the Hub denies a `null` Origin. `LAUNCH_ORIGINS` must be `https://bench.noai-bg.com` (request 2).
  - JupyterLab opens on the root folder until the launch accepts a start path (request 22), then on `<folder>/solution.ipynb`. The Hub's own progress page shows the first start.
  - A student who closed the tab or lost the Hub cookie starts again from "Open workspace", which took about 1 s in the run. Direct visits to the Hub should send them back to LavBench (request 21).
- **One Hub server per student.** Each student has one Hub server across all of LavBench's events (`allow_named_servers: false`), and the Hub answers 409 while another workspace runs. So LavBench refuses environment windows, from the start to the end plus grace, that overlap for the same student across all competitions.
- **After the round,** nanoColab stops and archives the workspaces at `ends_at`. An admin can stop one earlier, and keep it closed, as above.

## Run variables

A notebook behaves the same in the workspace and in the graded run only if both set the same process environment. This table is the contract: the workspace pod (request 28) and LavBench's runner (`sandbox_environment` in `tasks/task_modules/submission_runner.py`) both set every variable in the first group with exactly these values, and a LavBench test fails when the runner and this table differ.

`N` is the CPU limit of the container, a whole number of cores: the `cpu_cores` of the stage's compute, which LavBench sends in the event's compute and the pod gets as its CPU limit. The graded run gets the same number; a worker with fewer cores to give refuses the run as a platform failure. `N` is at least 1. A CPU limit is a CFS quota, not a core count, so without these variables OpenMP, BLAS and NumExpr start one thread per host core and Python 3.13's `os.cpu_count()` reports the host's cores.

| Variable | Value | Why |
|---|---|---|
| `OMP_NUM_THREADS` | `N` | OpenMP pools (PyTorch, scikit-learn, LightGBM, XGBoost) |
| `OPENBLAS_NUM_THREADS` | `N` | OpenBLAS (NumPy, SciPy wheels) |
| `MKL_NUM_THREADS` | `N` | Intel MKL builds |
| `BLIS_NUM_THREADS` | `N` | BLIS builds |
| `NUMEXPR_NUM_THREADS` | `N` | NumExpr (pandas `eval`) |
| `PYTHON_CPU_COUNT` | `N` | `os.cpu_count()` and `os.process_cpu_count()` on Python 3.13 and later |
| `HOME` | `/workspace` | the student's files and caches live on the workspace volume |
| `TMPDIR` | `/workspace/.tmp` | temporary files on the volume; a tmpfs `/tmp` counts toward the memory limit |
| `JOBLIB_TEMP_FOLDER` | `/workspace/.tmp` | joblib's memory-mapped arrays, which otherwise default to `/dev/shm` |
| `PYTHONNOUSERSITE` | `1` | no `~/.local` packages: the environment's lock is the only package set |
| `PIP_NO_INDEX` | `1` | `pip install` cannot reach an index, so a notebook cannot depend on a package outside the lock |
| `HF_HUB_CACHE` | `/competition/models` | the package's models, read-only: in the workspace a view of `/workspace/models` on the student's disk, in a graded run the task's HF ZIP |
| `HF_DATASETS_CACHE` | `/workspace/datasets` | the prepared Arrow cache in the package's `datasets/`, the only way `load_dataset("<org>/<name>")` works offline; it must be writable, because every load takes a lock file there and `map`/`filter` write their caches beside the data. The workspace has a writable copy on its disk; a graded run gets a writable skeleton of real folders with one symlink per file into the read-only `/competition/datasets` |

The graded run also sets these, which the workspace does not need:

| Variable | Value | Why |
|---|---|---|
| `HF_HUB_OFFLINE` | `1` | the sandbox has no network, so the Hub client fails at once instead of retrying |
| `HF_DATASETS_OFFLINE` | `1` | as above, for `datasets` |
| `TRANSFORMERS_OFFLINE` | `1` | as above, for older `transformers` releases |
| `JUPYTER_RUNTIME_DIR` | `/tmp/jupyter-runtime` | the kernel's connection file and Unix sockets, which `JUPYTER_PLATFORM_DIRS` would otherwise put in `/run/user` |
| `PYTHONUNBUFFERED` | `1` | the driver streams the run's log line by line |

The kernel itself comes from the image: `nbclient`, `jupyter_client` and `ipykernel` must be installed in every environment image whatever the student's lock says, because the graded run drives the `python3` kernel through them. nanoColab lists them in its `REQUIRED_PACKAGES` and runs one cell through `nbclient` in its image build before it marks the image ready (request 29); LavBench's resolver adds every required package to each lock at the version nanoColab names, and a requirement that pins another version is refused, so no lock can drop or change them.

## Hugging Face data: the next step (HF-b)

Today a graded run mounts only its task's HF ZIP: `models/` read-only at `/competition/models` and `/workspace/models`, `datasets/` read-only at `/competition/datasets`, and a writable skeleton at `/workspace/datasets`. The owner's requirements for the next step:

- Students load models and datasets only by name in their notebooks (`from_pretrained("<org>/<name>")`, `load_dataset("<org>/<name>")`), with no mount paths in their code: no `../models`, no `/competition/...`.
- Private repos arrive as validated ZIP uploads, for models and datasets alike.
- HF data is merged per stage: every task of a stage sees the stage's merged models and datasets, the same in the workspace and when graded.

What the graded run then needs, since Docker cannot bind two sources to one target:

- one hidden read-only mount per source (each HF ZIP of the stage), for example under `/opt/lavbench/hf/<n>`;
- `/competition/models` and `/competition/datasets` built as link trees over those mounts, inside the run's read-only `/competition`, and `/workspace/datasets` as today's skeleton with one `link_tree` call per source;
- the stage's merged set passed to the runner instead of the task's single hash.

## Submissions from the workspace

The JupyterLab **Run and submit: <folder>** button (the nanoColab add-on, contract 2.3) runs the notebook and, only if every cell succeeds, writes the run's own folder `<folder>/.submission/<run_id>/` (`solution.ipynb`, plus `submission.parquet` for a file task), records `metadata.lavbench_submission` (`run_id`, `parquet_sha256`, `prepared_at`) in the notebook, and then replaces `<folder>/.submission/latest.json`, which names the newest run with its commitment: `run_id`, `prepared_at`, `parquet_sha256`, `parquet_size`, `notebook_sha256` and `notebook_size`. A run folder never changes once written. It then submits in one click through nanoColab's signed call below; when that call cannot be made, JupyterLab says "Prepared. Submit in LavBench" and the student uses LavBench's button. Both paths run the same code (`services/workspace_submit.py`) and read only `.submission/`, so nanoColab must allow hidden export paths.

**Commit at the deadline, fetch live.** For a file task neither path calls nanoColab during the request. The submit is one database transaction: it takes the postmark (`received_at`, the moment LavBench held the whole request), locks the student's row, applies the gates, the duplicate and the quota checks at that moment and stores the submission as `received`; the answer is 202 with `status: "received"`. The fetch worker (`tasks.fetch_submission`, queue `fetch`) then reads the files with the export API and hands them to scoring. A submit received before the deadline (plus the grace period) is scored whenever its files arrive.

**Timing: LavBench answers within about 8 s of receiving the call; nanoColab bounds its reads separately.** nanoColab waits 10 s for LavBench's answer (one attempt; contract 2.3.1), and bounds the reads it makes before the call on its own. LavBench's budget is 8 s from receiving the call (`WORKSPACE_SUBMIT_BUDGET_SECONDS`), measured on its own clock. It checks the budget before the student's row lock and right before the commit: a submit past it at either point rolls back and answers 503 `ERR_SERVICE_BUSY` with `Retry-After`, and no row exists; JupyterLab's one resend then submits the same run, and a resend of a run that did commit is answered 200 with that submission, so a run is never stored twice. Every wait is bounded: a free database connection 3 s (`DB_POOL_TIMEOUT_SECONDS`), a row lock 2 s (`PG_LOCK_TIMEOUT_MS`), and each statement the time left of the budget, set when the call arrives, before the row lock and before the insert; only several slow statements after one of these points can take the answer past 8 s. A pool, lock or statement wait that runs out answers the same 503 instead of an error 500. The runs left in the answer to a new run are read before the commit, so a committed submit is never answered 503; a resend of a stored run reads them again and may get the 503 during an overload, and its next resend gets the stored answer. The fetch message and the queue signal are sent after the answer has left (the watchdog sends a lost fetch again), and a Redis command that times out is not retried. LavBench's own button has no budget: the browser keeps waiting. The order, inside out: LavBench 8 s < nanoColab's wait 10 s < the Hub < the add-on.

| Task mode | What LavBench exports | Then |
|---|---|---|
| File submission | `submission.parquet` and `solution.ipynb` of the run, both required, read with `run_id` | The fetch checks each file's `Content-Length` and `Repr-Digest` against the commitment before reading its body, then the score step checks that the notebook records this Parquet and run, checks the Parquet and scores it on LavBench's own server; no student code runs |
| Notebook evaluation | `solution.ipynb` of the run the student reviewed, read with `run_id` | LavBench requires the record (else `ERR_SUBMISSION_NOT_PREPARED`) and runs every code cell in its own sandbox; LavBench's button first shows the cells and their saved outputs read-only. This path still reads the notebook during the request. Uploading a notebook still works |

- **Once per run.** The record's `run_id` (32 hex characters) is the idempotency key: a submission stores it (`Submission.workspace_run_id`, unique per student and task), and a second submit of the same run, from either path, answers 200 with the first submission and `Idempotent-Replayed: true`, using no run, even after the window has closed; a refused run is answered with its refusal and is not checked again. A partial unique index (`uq_submission_workspace_run`, on student, task and run, for rows that did not fail on the platform) makes this hold when two calls of one run arrive at once. On a file task LavBench's button names no run: the fetch learns it from `latest.json`. A run LavBench already accepted (for example sent by JupyterLab first) is refused there as `already_submitted`, shown with a blue **Already submitted** badge: the student sees the earlier submission's number and its status now, and that nothing more is needed unless it failed. A run that was itself refused, or another run with the same Parquet, is refused as `duplicate`. Neither uses a run. A new run that produces the same Parquet as a refused one is checked again. On a notebook task a request naming another `run_id` than the exported notebook's is refused with `ERR_WORKSPACE_NOTEBOOK_CHANGED`. A run whose submission failed on the platform (`failed_infra`) may be submitted again.
- **The signed call.** `POST /api/nanocolab/workspace-submissions` with `{event_external_id, external_user_id, workspace_id, folder, run_id, parquet_sha256, parquet_size, notebook_sha256, notebook_size}` (the commitment is required), signed with Standard Webhooks v1 (HMAC-SHA256 over `webhook-id.webhook-timestamp.body`, headers `webhook-id`, `webhook-timestamp`, `webhook-signature: v1,<base64>`). LavBench checks the signature over the raw body against the `whsec_` secrets in `NANOCOLAB_WEBHOOK_SECRET_FILE` (one per line; two while rotating) with a constant-time compare and a 5-minute tolerance, before it parses the body. When the file is unset, unreadable or holds no `whsec_` line, the call answers 503 `ERR_NANOCOLAB_UNAVAILABLE` with `Retry-After`, so JupyterLab sends the student to LavBench's button, and the problem is logged at most once a minute per process; a missing, wrong or stale signature answers 401 `ERR_NANOCOLAB_SIGNATURE_INVALID`. A body over 4 KiB is refused before it is read (413 `ERR_PAYLOAD_TOO_LARGE`).
  - **Identity from LavBench's records.** The event and folder name the task; the student is the user with that id, who must be a competitor (else 403 `ERR_ACCESS_DENIED`); the workspace LavBench exports from for that student and task must have the same `workspace_id`. An unknown event, folder or student, or another workspace, answers 404 `ERR_WORKSPACE_TASK_UNKNOWN`.
  - **Answers.** 202 `{message, submission_id, status, runs_left, runs_limit, resets_at}` for a new submission and 200 with the same body for a replay, where the runs left are the tighter of the daily limit and the task's rolling quota; a refusal is LavBench's usual `{error, code, ...}`. nanoColab hands JupyterLab LavBench's status and body as `{lavbench_status, lavbench}`, without LavBench's headers, and JupyterLab shows `error` as it is, in English. A replay is answered before any limit, so a resend never counts against it. A committed size over `NANOCOLAB_EXPORT_MAX_BYTES` answers 413 `ERR_WORKSPACE_FILE_TOO_LARGE` with `limit` at once, and no row is created. A new run is limited to 3 per student in 10 seconds (429 `ERR_RATE_LIMITED`); every transient refusal of this call carries a `Retry-After` of at most 10 seconds, so JupyterLab's one resend can follow it. Only an unconfigured webhook secret answers 60 seconds, so JupyterLab sends the student to LavBench's button at once.
  - **Rotation.** Add the new secret to the file next to the old one, let nanoColab sign with the new one, then remove the old line. The file is read on every call, so no restart is needed.

- **Export (the fetch):** for a button submission the fetch first reads `<folder>/.submission/latest.json` with `POST /v1/workspaces/{workspace_id}/export/raw` (at most 4 KiB, every member checked) and records its run and commitment under the student's row lock. It then streams the run's `submission.parquet` and `solution.ipynb` with `export/raw` and `run_id`, compares each `Content-Length` and `Repr-Digest` with the commitment before reading the body, stops at 20 MiB (`NANOCOLAB_EXPORT_MAX_BYTES`) and scores its own stored copy. The notebook preview of a notebook task uses `export/describe` with `run_id` first. How the fetch reads each answer:

  | Answer | Outcome |
  |---|---|
  | no valid `latest.json` | refused, `not_prepared` |
  | the run's files are gone (`MISSING`) | refused, `files_missing` |
  | a length or digest that differs from the commitment, `FILE_CHANGED` | refused, `files_changed` |
  | a file over the limit, `TOO_LARGE` | refused, `file_too_large` |
  | the run was already accepted | refused, `already_submitted`, naming the earlier submission |
  | the run was refused before, or its Parquet was already submitted | refused, `duplicate` |
  | no answer, a 5xx or 429, a broken transfer, a problem with `Retry-After`, `EXPORTS_BUSY`, `ARCHIVE_NOT_READY` and the other retryable codes | retried with full-jitter backoff from 5 s to 120 s, never sooner than the `Retry-After` and never later than 300 s, 6 times; the row stays `received`. A stopped workspace answers `ARCHIVE_NOT_READY` with `Retry-After` 30 until it is archived, and the next try reads the archive |
  | a refusal only an operator can fix (authentication, scope, an undeclared export path, a purged workspace `WORKSPACE_PURGED`) | not retried; the row stays `received` and **System status** flags it |

  A refused submission uses no run. A `received` row is never failed by the fetch itself: the watchdog sends its fetch again within about a minute when the worker that took it restarted or reconnected, within about two and a half minutes when that worker stays down, and after 10 minutes without progress when its message was lost, its retries ran out or an operator had to act (then every 10 minutes), and ending such a row never counts: staff record it as `failed_infra`, the student's own stop as `refused` / `withdrawn`.
- **The right workspace.** LavBench derives the workspace from its own record of the student's workspace for the task's environment, and the paths from the task's folder; nothing comes from the browser. nanoColab checks that the running server belongs to that workspace (request 17).
- **After the round,** reads come from the archive (`source: ARCHIVE`), which needs `internal_app` deployed (request 2). LavBench keeps its own copy of every submitted file, and the jury reads only those, under aliases, never the archives. nanoColab keeps the archives until the admin's date.

## How nanoColab responses map to LavBench

| nanoColab | LavBench code | What the person sees |
|---|---|---|
| no `NANOCOLAB_API_URL` configured | `ERR_NANOCOLAB_DISABLED` (404); `GET /api/environment/images` answers 200 with `available: false` | workspace features hidden; tasks carry no `workspace` submit path, so the student pages request no environment |
| timeout, connection error, a 5xx or 429 without a problem body | `ERR_NANOCOLAB_UNAVAILABLE` (503, `Retry-After`) | nanoColab is unavailable, try again shortly |
| no call made: the circuit is open, or the process runs `NANOCOLAB_MAX_CONCURRENT_CALLS` calls | `ERR_NANOCOLAB_UNAVAILABLE` (503, `Retry-After`) | nanoColab is unavailable, try again shortly |
| a file task whose environment is not published | `ERR_TASK_NOT_WORKSPACE_BACKED` (409) | the task has no workspace yet |
| a staff action on a student with no workspace yet | `ERR_WORKSPACE_NOT_OPENED` (409) | the student has not opened a workspace |
| described file `status: MISSING` | `ERR_WORKSPACE_FILE_MISSING`, or `ERR_WORKSPACE_NOTEBOOK_MISSING` for `solution.ipynb` (404) | the missing file and its folder |
| described file `status: TOO_LARGE` | `ERR_WORKSPACE_FILE_TOO_LARGE` (413) | the limit |
| exported bytes do not match nanoColab's sha256 | `ERR_WORKSPACE_EXPORT_INTEGRITY` (502) | a generic error; try again |
| asset FAILED | `ERR_ENVIRONMENT_PACKAGE_FAILED` | admins: nanoColab's message |
| readiness BLOCKED, or a failed preparation (request 19) | none; shown as the status | admins: "Problem: <nanoColab's message>"; the jury sees the state and code without the message |

Since contract 1.1 every refusal is RFC 9457 problem details with a machine `code`. `PROBLEM_TO_ERR` in `backend/services/nanocolab_problems.py` is the one table from code to LavBench error; the rows above without a code are LavBench's own refusals and transport failures. A 503 always carries `Retry-After`, from nanoColab's header (seconds or an HTTP date) or else `NANOCOLAB_BUSY_RETRY_SECONDS`.

| nanoColab problem code | LavBench code |
|---|---|
| `UNAUTHENTICATED`, `INSUFFICIENT_SCOPE` | `ERR_NANOCOLAB_UNAVAILABLE` (503), logged as a key or scope error |
| `ROUTE_NOT_FOUND`, `METHOD_NOT_ALLOWED`, `INTERNAL_ERROR`, `CONCURRENT_UPDATE`, the four `IDEMPOTENCY_*`, `EVENT_NOT_FOUND`, `EVENT_CANCEL_INCOMPLETE`, `IMAGE_BUILDS_BUSY`, `WORKSPACE_NOT_FOUND`, `OPERATIONS_BUSY`, `NOTEBOOK_SERVICE_UNAVAILABLE`, `ARCHIVE_STORAGE_UNAVAILABLE`, `EXPORTS_BUSY` | `ERR_NANOCOLAB_UNAVAILABLE` (503, `Retry-After`) |
| `EVENT_NOT_PUBLISHED`, `EVENT_CANCELLED`, `EVENT_ENDED`, `WORKSPACE_CLOSED`, `OUTSIDE_WINDOW` | `ERR_ENVIRONMENT_NOT_OPEN` (409) |
| `EVENT_UNPUBLISH_REFUSED`, `EVENT_FIELDS_FROZEN`, `EVENT_VALUE_DECREASED` | `ERR_ENVIRONMENT_LOCKED` (409) |
| `EVENT_STATE_CONFLICT` | `ERR_ENVIRONMENT_SYNC_FAILED` (502, nanoColab's text) |
| `EVENT_PURGED`, `WORKSPACE_PURGED` | `ERR_WORKSPACE_ARCHIVE_PURGED` (410) |
| `PROFILE_NOT_ALLOWED` | `ERR_INVALID_WORKSPACE_PROFILE` (422) |
| `ATTENDANCE_LIMIT_REACHED` | `ERR_ENVIRONMENT_FULL` (409) |
| `IMAGE_UNKNOWN`, `IMAGE_IS_PYTHON_BASE`, `IMAGE_NOT_FOUND`, `IMAGE_OWNED_BY_OTHER_CLIENT` | `ERR_ENVIRONMENT_NOT_READY` (409); for an unpublished environment the sync builds `IMAGE_UNKNOWN` and `IMAGE_NOT_FOUND` again |
| `PYTHON_BASE_UNKNOWN` | `ERR_INVALID_PYTHON_VERSION` (422) |
| `IMAGE_NOT_READY`, `NOTEBOOK_SERVICE_PREPARING` | `ERR_ENVIRONMENT_PREPARING` (503, `Retry-After`) |
| `WORKSPACE_BLOCKED` | `ERR_WORKSPACE_KEPT_CLOSED` (409) |
| `SERVER_NOT_RUNNING` | `ERR_WORKSPACE_NOT_RUNNING` (409, with nanoColab's `Retry-After` if any) |
| `SERVER_STARTING`, `OPERATION_IN_PROGRESS` | `ERR_WORKSPACE_BUSY` (409, `Retry-After`) |
| `SERVER_OTHER_WORKSPACE`, `EXPORT_PATH_NOT_DECLARED`, `ARCHIVE_NOT_READY` | `ERR_WORKSPACE_EXPORT_UNAVAILABLE` (409, `Retry-After`) |
| `STAFF_SESSION_NOT_FOUND` | `ERR_STAFF_ACCESS_NOT_FOUND` (404) |
| `STAFF_SESSION_LIMIT_REACHED` | `ERR_STAFF_ACCESS_LIMIT` (409, with the `limit`) |
| `FILE_NOT_FOUND` | `ERR_WORKSPACE_FILE_MISSING` or `ERR_WORKSPACE_NOTEBOOK_MISSING` (404, with the file and folder) |
| `FILE_TOO_LARGE` | `ERR_WORKSPACE_FILE_TOO_LARGE` (413, with the `limit`) |
| `FILE_CHANGED`, `ARCHIVE_VERIFICATION_FAILED` | `ERR_WORKSPACE_EXPORT_INTEGRITY` (502) |
| a code LavBench does not know, as a minor release may add | by status: 5xx and 429 give `ERR_NANOCOLAB_UNAVAILABLE`; any other refusal is logged and gives `ERR_ENVIRONMENT_SYNC_FAILED` with nanoColab's text on an admin sync, `ERR_NANOCOLAB_UNAVAILABLE` elsewhere |

`CONCURRENT_UPDATE` and `IDEMPOTENCY_REQUEST_IN_PROGRESS` are retried once, after their `Retry-After`, inside the call's deadline, but only in background jobs: a web request never waits, so there they answer busy at once with nanoColab's `Retry-After`. The same holds for the backoff on a 5xx. An edge 429 without a body is treated as busy. `VALIDATION_FAILED` and `VALUE_OUT_OF_LIMITS` should not happen, because LavBench checks the same limits first; they take the unknown-code row.

LavBench enforces nanoColab's limits before calling, so these never reach nanoColab: more export paths in an environment than `events.export_paths_max` (`ERR_ENVIRONMENT_TOO_MANY_TASKS`, 409, with the `limit`), an empty package (`ERR_ENVIRONMENT_PACKAGE_EMPTY`), a package over `assets.zip_max_bytes` or `assets.files_max` (`ERR_ENVIRONMENT_PACKAGE_TOO_LARGE`, whose `limit` names the one exceeded), a public file name that breaks nanoColab's path rules (`ERR_INVALID_FILENAME`), a Hugging Face folder that differs between two tasks (`ERR_HF_FOLDER_CONFLICT`), a Python version nanoColab does not offer (`ERR_INVALID_PYTHON_VERSION`), a CPU profile or GPU type missing from `/v1/limits` (`ERR_INVALID_WORKSPACE_PROFILE`, `ERR_INVALID_GPU_TYPE`), requirements that are not exact pins or do not resolve (`ERR_ENVIRONMENT_REQUIREMENTS_INVALID`), a work space outside `disk.work_gib_min` to `work_gib_max` (`ERR_INVALID_WORKSPACE_SIZE`), an archive date not within 365 days after the competition end (`ERR_INVALID_ARCHIVE_DATE`), overlapping windows (`ERR_ENVIRONMENT_OVERLAP`), a change of the start or end after the start or publish other than an extension (`ERR_TIMES_LOCKED`), a change of other event fields after publish (`ERR_ENVIRONMENT_LOCKED`), and an extension after the stored `ends_at` (`ERR_EXTENSION_TOO_LATE`).

## If nanoColab fails on the day

The fallback does not depend on nanoColab:
- Admins extend the stage (or the competition without stages) by the length of the outage, before `ends_at`, with **Extend** in its form or in **Workspaces**.
- An admin can turn on a task's emergency upload switch (`PUT /api/tasks/<id>/emergency-upload`). It is off by default, needs a reason, is audited and exists only for tasks whose stage (or competition) has workspaces; without them every task already takes uploads. Students then upload in LavBench: `submission.parquet` and `solution.ipynb` for a file task, with the same checks and the same 20 MiB cap, or the notebook for a notebook task.
- The public files stay downloadable from LavBench. Notebook runs need only the built images in the registry, not nanoColab's API; an environment changed during the outage cannot be built until nanoColab is back.

No nanoColab accounts are kept on standby.

## Requests to nanoColab

"For April" says whether the round on the production cluster needs it: "optional" means LavBench works around it, and "later" means after April. "Owner: us" means a PR from LavBench's side to Ivan's `feat/v1-compute-api`; "nanoColab" means the nanoColab team. None blocks LavBench's development: LavBench builds against the pinned OpenAPI file and a fake.

Contract 2.3.1 shortens nanoColab's wait for the submit call to 10 s, resends it after a random 5 to 10 s (never before LavBench's `Retry-After`, and not at all after one above 10 s) and audits an `unavailable` outcome when nanoColab's own reads fail. Contract 2.3 gives every Run and submit its own folder `<folder>/.submission/<run_id>/` with `latest.json` naming the newest, adds `run_id` to `export/describe` and `export/raw`, and adds the commitment (sizes and SHA-256 of both files) to the signed submit call. Contract 2.1 (nano-colab `dev` ee30ad7) removes the catalogue images and refuses GPU events, 2.0 adds `jupyter-client` and `nbclient` to the bases' `required_packages` and refuses exports in `.tmp` and `.cache` (LavBench's task folders never start with a dot), and 1.2 adds `limits.images.environment_registry`. nanoColab's deployment guide now covers request 15 (a reader service account on the worker VMs, no key) and its plan for request 27 is GPU machine profiles that run the same environments. Contract 1.1 (nano-colab `dev` c4591ec) adds problem codes, `/v1/limits`, grow-only attendance and retention, the idle shutdown, the roster, the workspace list, stop with keep closed, release, restart, staff sessions and `export/describe`; the "At b13c73c" column below is kept as it stood before it.

Rows 28-29 come from the branching audit of 2026-12-05. Rows 25-27 come from the environment builds. Rows 17-24 come from the end-to-end run of 2026-11-15, which ran Ivan's LavBench branch against b13c73c on a local stack. The first "us" PR (the local stack on Linux, export from the right workspace, pyarrow in the local image and the Hub texts) is being prepared now.

| # | Request | For April | Owner | At b13c73c |
|---|---|---|---|---|
| 1 | **Auto-start `/v1` events.** Startup selection skips events without `competition_assignments` (`startup_policy.py:44-45`); `/v1` events use `event_seats` | needed | nanoColab | not done |
| 2 | **Production wiring:** `NANOCOLAB_API_CLIENTS`, the Python bases, the export token, `LAUNCH_ORIGINS` = `https://bench.noai-bg.com`, and `internal_app` deployed (without it there is no data volume and no archive) | needed | nanoColab | not done |
| 3 | **Sync API:** `GET /v1/events`; generation and conditions; `asset_version`, `profile` and `retention_days` echoed back; machine-readable error codes (409 reasons differ only by text) | optional | nanoColab | not done |
| 4 | **Readiness:** READY means the asset staged, the startup run finished and the placeholders ready | needed | nanoColab | partly |
| 5 | **Lifecycle:** `retention_days` and `max_attendance` may grow after publish (attendance follows the roster); `POST /v1/workspaces/{id}/stop` (archive, never delete) | needed | nanoColab | not done |
| 6 | **Export:** one raw streamed file per request, plus a metadata-only mode, so the task card can show the file's size and save time before Submit; narrow the export role (`tokens` limited to students; test dropping `access:servers`) | optional | nanoColab | partly |
| 7 | **Data layout:** copying the package into the workspace root is what LavBench wants, and `cp -Rn` (`manifests.py:103`) already keeps the student's files on a restart | done as is | none | done |
| 8 | **Launch:** a higher spawn limit, placeholder pods and an image puller that work with nanoColab's controller, and a Hub cookie lifetime of about the event length (direct visits moved to 21) | needed | nanoColab | not done |
| 9 | **Auth:** two overlapping `ncak_` keys per client, each with an expiry | optional | nanoColab | not done |
| 10 | **Environment builds** on the production cluster: the Python bases and builds from a hashed lock (`POST /v1/images`, contract 1.1), pushed to a registry LavBench's workers can read (15) | needed | nanoColab (production); us (local) | partly |
| 11 | **Network:** cluster-only DNS for student pods; `HF_HUB_OFFLINE=1`; no AI extensions in images | needed | nanoColab | partly |
| 12 | **Contract:** Schemathesis in nanoColab CI; `/v1` additive-only; a tag for the commit LavBench pins | needed | nanoColab | partly |
| 13 | **Window-free workspace creation:** allow the workspace PUT after publish, before the window (`require_window`, `v1_firestore.py:355-365`); LavBench creates workspaces on the first click | optional | nanoColab | not done |
| 14 | **Cancel** an unstarted published event | optional | nanoColab | not done |
| 15 | **Image pull access** for LavBench's workers: read access, with read-only credentials where needed, to the registry nanoColab pushes the environment images to, since every notebook run pulls its image from there by digest | needed | nanoColab | not done |
| 16 | **Large packages:** ZIP64 and up to 8 GiB per asset | optional | nanoColab | not done |
| 17 | **Export only from the requested workspace:** `live_files` (`v1_firestore.py:512-517`) reads the student's running Hub server whatever its event, so in the run a Submit for one stage returned another stage's file; answer 409 when the server is not the workspace's | needed | us | broken |
| 18 | **Python bases:** the JupyterLab news prompt off. pyarrow, scikit-learn and scipy now come from each environment's requirements, which the admin pins | needed | us (local); nanoColab (production) | missing |
| 19 | **Readiness reports a failed preparation** (FAILED with a message), and event and workspace states move (LIVE, RUNNING, STOPPED, ENDED); the run saw SCHEDULED and REQUESTED throughout | needed | nanoColab | missing |
| 20 | **Local stack works on Linux:** pods reach the API without `host.docker.internal`, and the preparer retries a failed seed job. Done on nano-colab's `dev` since the platform alignment (`13c1f71`): the API, Postgres and RustFS run inside the kind cluster from the same charts as GKE (`deploy/local/up.sh`), with no host API and no preparer | needed for dev and CI | us | broken |
| 21 | **Hub for LavBench students:** a direct visit and GET `/hub/launch` redirect to LavBench; no login form; no Token page (`/hub/token`); the student's alias as the display name; messages that point to LavBench | needed | us (texts); nanoColab (redirect, config) | missing |
| 22 | **Start path on launch:** the launch accepts the path to open, the task's `<folder>/solution.ipynb` | optional | nanoColab | not done |
| 23 | **Shared Hugging Face folders:** one read-only copy on `/competition`, with links in the workspace root; the archive and the export skip the links | later | nanoColab | not done |
| 24 | **JupyterLab language:** a Bulgarian language pack, if one exists (unverified), chosen per event or from the LavBench language | later | nanoColab | not done |
| 25 | **Check a lock without building:** there is no validate-only endpoint, so LavBench resolves with uv and relies on `POST /v1/images` as the check, which also queues a build | optional | nanoColab | not done |
| 26 | **Delete an image:** there is no endpoint to remove a built image LavBench no longer uses (changed requirements, deleted stages); workers prune their own copies, the registry keeps them | later | nanoColab | not done |
| 27 | **GPU profiles in `/v1/limits`:** only CPU profiles are listed, so LavBench combines a CPU profile with a GPU type from `compute.gpu_types` | optional | nanoColab | not done |
| 28 | **Run variables in the pod:** the workspace pod sets the first table of "Run variables" with the same values, `N` being the pod's CPU limit, so thread counts, the package set and the caches match the graded run | needed | nanoColab | not done |
| 29 | **Kernel packages in every image:** `nbclient`, `jupyter_client` and `ipykernel` in `REQUIRED_PACKAGES`, so a student's pin cannot break every graded run, and a build smoke test that executes one cell through `nbclient` | needed | nanoColab | not done |

## Venues (for the organisers)

- **Machines and network:** Windows or macOS with Safe Exam Browser and the venue's `.seb` config; the firewall allows only `bench.noai-bg.com` and `lab.noai-bg.com`.
- **Leaving early:** the student clicks "Finish round", which refuses launch and submit from then on; the supervisor checks the banner, then unlocks Safe Exam Browser's quit. The workspace keeps running until `ends_at`, unless an admin stops it (and keeps it closed) from the workspace list.
