# Administrator Portal Complete Guide

Welcome to the LavBench Platform Administrator Portal. This guide details every aspect of configuring, managing, and maintaining the platform, executing worker nodes, configuring security rules, setting up the Python environment that notebooks run in, and implementing custom evaluator scripts.

## Initial Setup

After deploying the platform, initialize the admin account via the Makefile target (recommended) or the script directly:

```bash
make setup-admin            # docker compose exec backend + fetch credentials into admin_credentials.txt
# or, on a bare deployment without the compose stack:
python backend/scripts/setup-admin.py
```

The script applies pending database migrations and then works on the platform's one administrator account, keeping every competition, submission and user:

- With no administrator yet, it creates the account with a random username and master key.
- With an administrator already there, it gives that same account a new random username and master key. The old ones stop working at once and its open sessions end; its audit history stays.

It prints the credentials and writes them to `admin_credentials.txt` in the root directory. Log in through the main web interface with these credentials. Run it again whenever the administrator credentials are lost.

> [!TIP]
> End-to-end verification of the running platform (auth/CSRF, role matrix, rate limits, backups, SSE) is available via `python3 scripts/api_smoke_test.py` — exit code 0 on success.

> [!IMPORTANT]
> The platform has exactly one administrator account. The database refuses a second one, and the web interface can neither create an administrator, give the administrator role to another account, take it away, nor delete the administrator. The administrator cannot reset their own password in the web interface either; run `setup-admin` instead.

> [!CAUTION]
> `python backend/scripts/setup-admin.py --reset-database` (in Docker: `docker compose exec backend python3 /app/scripts/setup-admin.py --reset-database`) first deletes **all** data: every competition, task, submission, score, user and audit entry. It asks you to type `drop everything` before it starts; `--yes` skips that question and is meant only for throwaway test databases. Take a backup first. `make setup-admin` never resets the database.

---

## Table of Contents

1. [Challenge and Stage Lifecycle Management](#1-challenge-and-stage-lifecycle-management)
2. [Python Environment, Compute and the Sandbox](#2-python-environment-compute-and-the-sandbox)
3. [Hugging Face Data: One ZIP per Task](#3-hugging-face-data-one-zip-per-task)
4. [AST Code Security and Dynamic Metrics Engine](#4-ast-code-security-and-dynamic-metrics-engine)
5. [Custom Evaluator Scripts Logic and Baseline Verification](#5-custom-evaluator-scripts-logic-and-baseline-verification)
6. [User Management, CSV Imports and One-Time Credentials](#6-user-management-csv-imports-and-one-time-credentials)
7. [Automated and Manual Backup Retention Rules](#7-automated-and-manual-backup-retention-rules)
8. [Worker Authentication, CLI Setup and SSE Telemetry](#8-worker-authentication-cli-setup-and-sse-telemetry)
9. [Audit Logging and Score Justification Trail](#9-audit-logging-and-score-justification-trail)
10. [Student Workspaces (nanoColab)](#10-student-workspaces-nanocolab)
11. [Task Evaluation Modes and Workspace Submissions](#11-task-evaluation-modes-and-workspace-submissions)

---

## 1. Challenge and Stage Lifecycle Management

The Admin Panel (`/admin`) is the central control point for configuring competitions (challenges) and managing multi-stage lifecycles.

### Stages Framework

Competitions on LavBench are structured around **Stages** (e.g., *Qualification Stage*, *Semifinals*, *Finals*). Each stage maintains independent configurations:
- **Timeframes**: Dedicated `start_time` and `end_time` deadlines per stage.
- **Task Allocations**: Specific machine learning tasks assigned to the stage.
- **Stage Navigation**: Competitors switch between active stages using the stage selector tab bar.

### Stages and Tasks

A competition without stages holds its tasks itself. Once it has a stage, every task belongs to one stage:

- The task editor shows **Competition Stage** only then, and it is required. With exactly one stage, that stage is chosen for you.
- When the competition already has tasks, **Add Stage** for its first stage asks "Move the tasks into this stage?": **Create and move** creates the stage and moves every task of the competition into it.
- Add the first stage before the competition starts. Once it has started, a competition without stages cannot get one: "The competition has started, so it cannot get its first stage: its tasks would move into a new window." (`ERR_FIRST_STAGE_AFTER_START`). A competition that already has a stage can get more stages after its start.
- A stage that still has tasks cannot be deleted: "This stage still has tasks (N). Move them to another stage or delete them, then delete the stage." (`ERR_STAGE_HAS_TASKS`). To move a task, choose another **Competition Stage** in its editor.

### Practice Rounds

For a practice round, create a separate competition with its own tasks and times. It runs on the same paths as a real one (registration, runs, scoring, leaderboard and workspaces), so give it the environment and compute the contest will use.

### Fixed Times and Extend

Before a stage or the competition starts, you can change its start and end freely. Once it has started, or its workspaces are published, its times are fixed:

- In the stage or competition form, **Start Time** and **End Time** are greyed out with "The start and end are fixed once it starts or its workspaces are published. Use Extend to move the end later." and an **Extend** button. This holds with or without workspaces. A save that changes them anyway is refused with the same message (`ERR_TIMES_LOCKED`).
- **Delete** on a stage that has started or is published is disabled: "A stage cannot be deleted once it starts or its workspaces are published." (`ERR_STAGE_LOCKED`).
- After the end and its grace period, the form says "The start and end are fixed, and the end and its grace period have passed." and has no **Extend**.

To give more time, click **Extend** in the form (or, with workspaces, on the stage in **Workspaces**, [section 10](#10-student-workspaces-nanocolab)). The dialog **Move the end later** asks for the **New end**, in the competition's time zone, and a **Reason** of 8 to 2000 characters, which the audit log keeps. Extend works until the end plus the grace period; after that it is refused with "The end and its grace period have passed, so it can no longer be extended." (`ERR_EXTENSION_TOO_LATE`). A stage cannot end after the competition: extend the competition first ("Stage timeline must be within competition bounds."). The jury can extend a stage too, but not the competition.

### Lifecycle States

| State | Condition / Indicator | System & Competitor Behavior |
| :--- | :--- | :--- |
| **Draft / Not Started** | `start_time` > current time | Visible only to Admins and assigned Jury members (`JuryChallenge`). Used for testing dataset uploads, metric scripts, and baseline runs. |
| **Active** | `start_time` ≤ current time ≤ `end_time` & `is_frozen=False` | Competitors browse active stage tasks, view rules, download starter code, and submit notebooks. |
| **Grace Period** | After `end_time` (timer turns orange) | 3 minutes (`DEADLINE_GRACE_PERIOD_SECONDS`, default 180) during which new submissions are still accepted. A submission accepted then runs to completion and stays viewable. Every submission sent before the deadline plus the grace period is scored, however long the queue takes after it. |
| **Frozen (Emergency)** | `is_frozen=True` | Instantly halts all incoming submissions and locks leaderboards across active stages during infrastructure issues without needing to alter `end_time`. |
| **Ended** | `end_time` < current time | Submissions closed. Automated scoring stops. Jury performs manual evaluations and code audits. |
| **Finalized** | `scores_finalized=True` | Standings locked and stored as the official ranking ([section 9](#9-audit-logging-and-score-justification-trail)). Competitor aliases de-anonymized. Post-finalization score edits require mandatory audit justification reasons. |
| **Archived** | `is_archived=True` | Read-only mode. Hidden from competitor dashboards; accessible only to Admins and Jury for historical analysis. |

> [!NOTE]
> Setting `is_frozen=True` allows administrators to pause evaluation queues instantly without corrupting competition deadline metadata or timer state history.

### Challenge ZIP Export and Import Limits

Challenge export creates a portable ZIP containing `challenge.json` and task files under
`tasks/<task-id>/`. Import accepts that layout and is bounded by five server settings:

| Variable | Default | Meaning |
| :--- | :--- | :--- |
| `CHALLENGE_ARCHIVE_MAX_COMPRESSED_BYTES` | `209715200` bytes (200 MiB) | Maximum uploaded ZIP stream size, enforced even when `Content-Length` is absent or untrusted. |
| `CHALLENGE_ARCHIVE_MAX_UNCOMPRESSED_BYTES` | `2147483648` bytes (2 GiB) | Maximum aggregate uncompressed size. |
| `CHALLENGE_ARCHIVE_MAX_MEMBER_BYTES` | `524288000` bytes (500 MiB) | Maximum uncompressed size of one member. |
| `CHALLENGE_ARCHIVE_MAX_MEMBERS` | `1000` entries | Maximum ZIP entry count. |
| `CHALLENGE_ARCHIVE_MAX_COMPRESSION_RATIO` | `100:1` | Maximum uncompressed-to-compressed ratio per non-empty member. |

Imports are rejected when any limit is exceeded. Validation also rejects duplicate member names
or normalized targets, encrypted or special-file entries, absolute/traversal/backslash paths,
unexpected archive layouts, a missing `challenge.json`, and unsafe task-file extensions.
Without evaluation workers or nanoColab, an archive with notebook tasks is refused
(`ERR_NOTEBOOK_RUNS_UNAVAILABLE` or `ERR_NOTEBOOK_MODE_UNAVAILABLE`), as creating a notebook task is. The import
takes the Python version, the requirements, the machine and the GPU from the archive, and nanoColab checks
them as on a save; student workspaces start off. An archive without them, or with a task without a valid
folder name, is refused. In an archive with stages, every task needs one of its stages.

The export leaves each task's Hugging Face ZIP out; `challenge.json` records its SHA-256, size and
folders. An imported task shows "The Hugging Face data was not included in the import. Upload the
ZIP again." on its **Environment** tab until you upload the ZIP or remove the data (see
[section 3](#3-hugging-face-data-one-zip-per-task)).

### Editing Forms

Every form with several fields opens as an editor in place of the list: **Edit** on a competition or a stage, **Add Stage**, **Add Task** and **Edit Config** on a task, and **Edit** on a competitor (**Competitor Registrations**) or a user account (**User Management**).

- The editor opens at its top with the cursor in the first field. Its title and **Back** are at the top; **Cancel** and the save button are at the bottom and stay visible while you scroll.
- Saving, **Cancel** or **Back** returns to the list at the button that opened the editor.
- With unsaved changes, **Back**, **Cancel** or another tab of the admin sidebar asks "Discard unsaved changes?": **Discard changes** leaves the form, **Keep editing** stays. The browser also warns before you leave the page.
- When a save fails, the form jumps to the first field with a problem and shows the message under it: a missing required field, an invalid email or a check made by the server.
- The task editor starts with **Evaluation mode** (see [section 11](#11-task-evaluation-modes-and-workspace-submissions)). A notebook task has five tabs: **General**, **Evaluation**, **Sandbox**, **Environment** and **Files**; a file task runs no code and has no **Sandbox** tab, and its **Environment** tab holds only the Hugging Face data. A failed save first opens the tab that holds the field, for example **Sandbox** for an invalid time limit, or **Files** for a missing baseline notebook, shown under its drop zone. A missing `labels.parquet` or `baseline_submission.parquet` does not block the save: it shows under **Task Problems** until the file is uploaded. Until `labels.parquet` is uploaded (and, for a file task, `baseline_submission.parquet`), the task refuses every submission, staff test runs included ("This task is not ready for submissions yet."); nothing is recorded and no quota is used. Only the baseline still runs.

### The Upload List

Task data files can be large, so the task editor saves in two steps:

1. **Create Task** or **Save Changes** sends the settings, the baseline or starter notebook and the evaluator script (each at most 16 MiB). After a create, the editor becomes the saved task: its title changes to "Edit Task" and a second save never creates a second task.
2. The **Uploads** list at the top of the editor then works through the file changes one at a time. First the removals: every file you marked with **Delete** and, if you clicked **Remove**, the Hugging Face data, each as a row "Remove <name>". Then every data file you dropped (public and hidden, including `labels.parquet` and `baseline_submission.parquet`) and the Hugging Face ZIP upload. `labels.parquet` goes first, because `baseline_submission.parquet` is checked against it. A new `labels.parquet` is never refused because of the stored `baseline_submission.parquet`; if the stored one no longer fits the new labels, the task shows the mismatch under **Task Problems**, with how many ids differ, and refuses submissions until you upload a fitting one.

Each upload row shows the file name, its size, a progress bar with the percent and the time left, and a state:

| State | Meaning |
| :--- | :--- |
| **Waiting** | Queued behind the file that is uploading. **Cancel** removes it from the queue. |
| **Uploading** | The bytes are being sent. **Cancel** stops the upload. |
| **Checking** | Every byte arrived and the server is checking the file (for example the labels schema). It cannot be cancelled any more. |
| **Done** | The file is stored and listed with the task's files. |
| **Failed** | The reason is shown under the row, for example a file that is too large (with the limit), too little free disk space on the server, or an invalid `labels.parquet`. **Retry** sends it again. When the server asks to wait, the row shows "Try again in N seconds." and **Retry** waits for it. |
| **Cancelled** | You stopped it. **Retry** sends it again. |
| **Removing** | A removal row: the server is removing the file. |

A removal row has no size or progress bar. It shows **Waiting** (with **Cancel**), **Removing**, then **Done** or **Failed** with the reason and **Retry**. A file whose removal failed stays with the task until **Retry** succeeds.

- The line above the rows sums up the progress, for example "2 of 4 files, 1.3 GB of 5.2 GB".
- A failed file does not stop the others: the list continues with the next file.
- When you save the same file again, its earlier **Failed** or **Cancelled** row is replaced by the new one.
- A file is stored only once it arrived completely and passed its checks; a replaced file stays in use until its replacement passes. An interrupted upload starts again from the beginning.
- When every file is **Done**, the editor closes with the usual confirmation. When a file failed or was cancelled, the task is still saved and the editor stays open at the upload list, with the reason under each failed row and its **Retry**.
- While files upload, **Back**, **Cancel** or closing the browser tab asks first ("Stop the uploads?"). **Close and cancel** stops the files not yet finished; the files already uploaded stay with the task. **Keep uploading** stays in the editor.
- A data file may be up to `TASK_FILE_MAX_BYTES` (10 GiB by default); a larger one fails with the limit in its message.

A new competition starts in your browser's time zone; change it in the form before you save.

The forms that are always open (the **Create Competition** tab, **Manual Competitor Registration**, **Import Competitors CSV** and **Register User Account**) use the same layout without **Back** or **Cancel**, and also show their errors under the fields.

---

## 2. Python Environment, Compute and the Sandbox

Every notebook run, the baselines included, runs in a Python environment that nanoColab builds, on the compute of the task's stage. The student workspaces of that stage use the same environment and compute, so a notebook behaves the same in both. There is one environment and one compute setting per stage, or per competition when it has no stages. A task keeps only its time limit.

### Notebook Tasks Need nanoColab

nanoColab builds every notebook environment, and evaluation workers run the notebooks ([section 8](#scoring-and-evaluation-workers)). A platform without nanoColab (`NANOCOLAB_API_URL` is empty) therefore offers file tasks only, as one without evaluation workers does:

- The competition and stage forms show no environment fields.
- **Evaluation mode** in the task editor offers only **File**, with "Notebook tasks need evaluation workers and nanoColab, and this platform lacks one of them, so tasks are file tasks: students submit the Parquet their notebook writes."
- An existing notebook task shows the problem under **Task Problems** and takes no submissions.
- A notebook submission, also to a notebook task created earlier, is refused with "Notebook tasks need nanoColab, which this platform does not use. Use file tasks." (`ERR_NOTEBOOK_MODE_UNAVAILABLE`).
- There are no workspaces either, so students submit a file task by uploading its `submission.parquet` and `solution.ipynb` under **Submit Solution**. No switch is needed: the emergency upload exists only in competitions with workspaces ([section 11](#emergency-uploads-during-a-nanocolab-outage)).

### Setting Up the Competition's Environment and Compute

1. Open **Admin Panel** → **Create Competition**, or **Manage Competitions & Tasks** → **Edit** on the competition. The section **Python environment and compute** is part of the form, above **Student workspaces**.
2. Choose the **Python version**. nanoColab offers one Python base per minor version, for example Python 3.12 (the default) and Python 3.13.
3. Choose the **Machine**, one of nanoColab's CPU profiles with its vCPUs and memory, for example "CPU Compact (2 vCPU, 8 GiB memory)". The machine nanoColab marks as its default is chosen for you. A model must fit in the machine's memory, so pick a larger machine for bigger models. Every graded run gets exactly this machine's memory and CPU cores, so an evaluation worker must have room for it (see [Limits of a Run](#limits-of-a-run)).
4. Choose a **GPU** only when the models need one. **No GPU** is the default. The list offers only the GPU types nanoColab offers and a live evaluation worker has (`WORKER_GPU_TYPE`, [section 8](#scoring-and-evaluation-workers)); the field is hidden when there is none. A GPU no live worker has is refused with "No live evaluation worker has this GPU, so graded runs could not use it. Start a worker with this GPU (WORKER_GPU_TYPE), or choose another." When a saved GPU is no longer available, the list shows it as "(unavailable now)" with "No live evaluation worker has this GPU now, or nanoColab no longer offers it. Graded runs end as platform errors until a worker with it connects."
5. Fill in **Requirements**, one exact pin per line (see [Requirements](#requirements) below). Notebooks write `submission.parquet`, so include `pandas` and `pyarrow` (or another Parquet writer).
6. Click **Create Competition** or **Save Changes**.

A new competition starts with nanoColab's default Python version and machine, no requirements and student workspaces off. Until nanoColab has checked them, for example while it cannot be reached when you create the competition, the badge says "Machine not checked yet" and its notebook tasks are not ready; saving the competition again once nanoColab answers checks them.

If the choices cannot load from nanoColab, the section says "Could not load the environment choices from nanoColab, so they cannot be changed now. Saving keeps the current environment; a new competition gets the default one once nanoColab can check it, and its notebook tasks are not ready until then." and **Retry** asks again. Other fields of the form still save. If the list of the competition's environments cannot load, the section says "The environments could not be loaded, so the environment and workspace settings cannot be changed now." with **Retry**.

Every stage starts with this environment and compute. A stage that keeps it follows your later changes until it starts or its workspaces are published.

### Requirements

- One exact pin per line: `name==version`, for example `pandas==2.3.3`. Extras are allowed (`pandas[parquet]==2.3.3`), and so are blank lines and `#` comments.
- Not allowed: version ranges such as `pandas>=2`, options such as `-r` or `--index-url`, URLs or paths, and environment markers such as `; python_version < "3.13"`.
- At most 200 packages.
- PyTorch CPU builds are pinned with `+cpu`, for example `torch==2.9.0+cpu`. `torch`, `torchvision` and `torchaudio` pinned this way come from the PyTorch CPU index; every other package comes from PyPI.
- Every package needs a wheel for Linux x86_64 and the chosen Python version. Nothing is built from source.
- nanoColab installs `ipykernel`, `jupyterhub` and `jupyterlab` in every environment, at fixed versions. Leave them out; a pin on another version of one of them is a conflict.

### What Happens When You Save

1. LavBench checks each line.
2. It resolves the pins, together with nanoColab's own packages, into a lock: every package at one version with its hashes, wheels only, for Linux x86_64 and the chosen Python. This takes at most `ENVIRONMENT_RESOLVE_TIMEOUT_SECONDS` (120 s).
3. It sends the lock to nanoColab, which checks it again and queues the build.
4. The form saves. The build runs in the background, and its badge shows how far it is (see [Build States](#build-states)).

A changed Python version or changed requirements need nanoColab and `https://pypi.org` to be reachable. Other edits of the form save while they are down. The same Python version and lock always give the same image, so stages with the same choice share one build.

### Environment Errors

A refused value is shown under its field:

| Message | Cause |
| :--- | :--- |
| "The Python requirements cannot be installed: ..." | A line breaks a rule or the pins do not resolve (`ERR_ENVIRONMENT_REQUIREMENTS_INVALID`). The message names the line or the package: not an exact pin, a pip option, a URL or a path, an environment marker, a package listed twice, too many packages, a package or version that is not on PyPI, no wheel for Linux x86_64 and this Python version, pins that conflict with each other or with nanoColab's packages, a lock larger than nanoColab can build, or a lock nanoColab refused. |
| "The requirements could not be checked: ... Please try again shortly." | The package index did not answer, or checking took too long (`ERR_ENVIRONMENT_RESOLVE_UNAVAILABLE`). Nothing is saved; try again. |
| "Choose one of the offered Python versions." | nanoColab does not offer that Python version (`ERR_INVALID_PYTHON_VERSION`). |
| "Machine must be one of: ..." | The machine is not one nanoColab offers (`ERR_INVALID_WORKSPACE_PROFILE`). |
| "Choose a GPU from the list." | The GPU is not one nanoColab offers (`ERR_INVALID_GPU_TYPE`). |
| "The workspace service is unavailable. Please try again shortly." | nanoColab did not answer while you changed the Python version or the requirements (`ERR_NANOCOLAB_UNAVAILABLE`). |

### Build States

The build is shown as a badge next to the environment, with the Python version, the machine and the GPU, for example "Python 3.12 · CPU Compact (2 vCPU, 8 GiB memory)", or "Machine not checked yet" until nanoColab has confirmed the machine. You see it in three places: under the fields of **Python environment and compute** (one line per stage, or one for the whole competition), in a stage's **Environment and compute** section, and on each stage in the **Workspaces** view.

| Badge | Meaning |
| :--- | :--- |
| **Not built yet** | No environment is saved yet. |
| **Waiting to build** | LavBench asks nanoColab again at its next sync, within a minute (`NANOCOLAB_SYNC_INTERVAL_SECONDS`), for example while nanoColab's builders are busy. |
| **Build queued** | nanoColab accepted the build and waits for a free builder. |
| **Building** | nanoColab installs the packages. |
| **Testing the build** | nanoColab checks the built image. |
| **Built** | The image is ready for notebook runs and workspaces. |
| **Build failed** | The build failed; nanoColab's message is shown under it. |
| **Unknown build state** | The page received a build state it does not know, for example right after an update of LavBench. Reload the page; if it stays, tell the operator. |

When an image becomes **Built**, LavBench runs the baselines of the stage's notebook tasks again, and their results settle whether each task is ready ([section 5](#5-custom-evaluator-scripts-logic-and-baseline-verification)). A notebook task is ready only once its environment is built and nanoColab has confirmed its machine. Until then:

- the task shows "The Python environment for this task is not built yet. Please try again once it is ready." under **Task Problems** (`ERR_ENVIRONMENT_NOT_READY`), and every notebook submission to it is refused, staff test runs included; students see "This task is not ready for submissions yet.";
- the baseline waits and runs once the image is built;
- the stage's workspaces cannot be published: the status chip stays **Preparing** ([section 10](#10-student-workspaces-nanocolab)).

### When a Build Fails

1. Read the message under the badge: "The Python environment could not be built. Change the requirements or build it again.", followed by nanoColab's details.
2. If the requirements caused it, change them and save, before the stage starts. The changed requirements get a new build.
3. Otherwise, for example after a temporary fault at nanoColab, click **Build again**. Only administrators see it. It also works once the stage has started, since the requirements stay the same.

A failed build stays failed until you do one of the two. While it does, a stage with workspaces shows the status chip **Problem** with the same message, and **Publish** is refused (`ERR_ENVIRONMENT_BUILD_FAILED`).

After a nanoColab upgrade that changes its own packages, you do not need to save again: LavBench resolves the same requirements once more against nanoColab's new packages and builds them. If they no longer resolve, the build fails with a code such as `REQUIREMENTS_CONFLICT` and the resolver's reason; change the requirements, or click **Build again** once the cause is fixed.

If nanoColab loses the image of a stage whose workspaces are not published yet, LavBench builds it again by itself: the badge goes back to **Waiting to build**.

### Stage Environment and Compute

A stage can have its own Python version, requirements, machine and GPU, for example a final round on a larger machine. Only administrators can change it.

1. Create the stage first: the section appears when you edit a saved stage.
2. In **Manage Competitions & Tasks**, click **Edit** on the stage. The section **Environment and compute** says "A stage starts with the competition's. Give it its own until the stage starts or its workspaces are published."
3. Turn off **Use the competition's environment and compute**. **Python version**, **Machine**, **GPU** and **Requirements** appear, filled in with the competition's.
4. Change what the stage needs and click **Save Changes**. The stage's environment is checked and built as above; its badge shows the build.
5. To go back, turn **Use the competition's environment and compute** on again and save.

- A stage's environment, image and compute freeze when the stage starts or its workspaces are published, whichever comes first, so every run of the stage uses the same environment. The section then says "This stage has started or its workspaces are published, so its environment and compute are locked.", and a change is refused on the field you changed with "The environment and compute are frozen: the stage has started or its workspaces are published." (`ERR_ENVIRONMENT_FROZEN`).
- A change to the competition's **Python environment and compute** no longer reaches a stage that has started. Once every stage has started or is published, those fields are locked with "Every stage has started or is published, so the environment and compute are locked." The workspace settings below them stay editable until the workspaces are published.
- In the **Workspaces** view, each stage says "Uses the competition's environment and compute" or "Has its own environment and compute".

### Limits of a Run

- **Time:** the task's own limit, **Override Timeout Limit (sec)** in the task editor's **Sandbox** tab, whose hint says "Memory, CPU and GPU come from the stage's environment and compute". A run that exceeds it ends with `TIMEOUT EXPIRED`.
- **Memory and CPU cores** come from the stage's machine, exactly, so a notebook behaves as in the workspace. A worker whose sandbox is smaller (`CPU_RAM_PER_TASK_GB` / `GPU_RAM_PER_TASK_GB` and `CPU_CORES_PER_TASK` / `GPU_CORES_PER_TASK` in `worker.env`) refuses the run: its log says "Error: The stage's notebooks run with ... ; the worker that took this run gives ... This is a platform problem, so the run does not count.", it ends as **Platform error** and does not count against the student. Raise the worker's limits or choose a smaller machine; **System status** warns about a stage no worker can run (`ENVIRONMENT_NO_WORKER`, see the alerts under [System Status](#system-status)). Code that uses more memory than the machine has is ended by the kernel's out-of-memory killer.
- **GPU:** a run whose stage has a GPU goes to `gpu_queue` and gets one GPU; only a worker whose `WORKER_GPU_TYPE` is the stage's GPU type runs it, any other refuses it as above. Every other notebook run goes to `cpu_queue`. File tasks run no code, use no image and always go to `cpu_queue`.
- **Image:** the run takes its stage's image and compute when it is sent to the queue, and the submission records the image's digest (`environment_digest` in the submission's API details, for administrators and the jury). The worker pulls the image by that digest (see [section 8](#8-worker-authentication-cli-setup-and-sse-telemetry)); a failed pull is a platform failure (**Platform error**) and does not count against the student.

### Sandbox Isolation Security

Competitor code runs within a hardened, zero-trust Docker container enforcing the following security parameters:

| Parameter | Purpose |
| :--- | :--- |
| `--user 65534` | The code runs as the unprivileged user `nobody`, never as root. |
| `--network none` | Completely disables container networking — prevents data exfiltration and external downloads. |
| `--cap-drop ALL` | Drops all Linux kernel capabilities — blocks raw sockets, `mount()`, `ptrace()`, and privilege escalation. |
| `--read-only` | Mounts the root filesystem as read-only — competitor code cannot alter system libraries or binaries. |
| `--no-new-privileges` | Prevents process privilege escalation via SUID binaries. |
| `--tmpfs /tmp:noexec,nosuid,size=128m` | Provides a memory-backed, size-capped temporary directory that cannot execute binaries or fill host storage. |
| `--memory-swap` = memory limit | Disables disk swap — prevents memory footprint evasion. |
| `--pids-limit 256` | Restricts the processes and threads (the limit counts both) to mitigate fork bombs. A Python kernel and its driver already use about 18, and numerical libraries start a thread per CPU. |
| `--ulimit nofile=1024:1024` | Caps open file descriptor counts, with room for the kernel's sockets. |
| `--storage-opt size` | Mandatory size cap for the container root writable layer (default `8g`, `WORKER_SANDBOX_STORAGE_OPT`). Evaluation fails closed unless the Docker storage driver supports per-container quotas (for example XFS with `pquota`). The separate disposable volume at `/workspace` is not covered by this quota. |
| Output collection caps | `MAX_COLLECT_BUFFER_BYTES` / `MAX_EXTRACT_MEMBER_BYTES` (default 512 MB) cap how much output is pulled back from the sandbox. Oversized archives and individual members are skipped and logged rather than buffered unbounded on the host — protects the worker from decompression bombs. |

### Task Files on the Workers

Each worker keeps a cache of every task's public files under `TASK_CACHE_DIR/task_{id}/data`. When a run starts, it lays the run out like the student's workspace: the notebook runs in `/workspace/<folder>/` next to copies of the public files, and the originals are read-only in `/competition/<folder>/` (in a workspace, `/competition` is only a read-only view of the student's own `/workspace`, edits included). There is no `data/` folder, so write the baseline notebook with plain file names (`pd.read_csv("train.csv")`) and save `submission.parquet` in the same folder; a notebook that works after **Restart Kernel and Run All Cells** in the workspace works in the run. Only the ticked cells of the submitted notebook run, next to fresh copies of the public files: helper files, downloads and edited data in a student's workspace folder are not used, so the task description should not tell students to rely on them. **Re-uploading a task file (or `labels.parquet`) under the same filename always replaces the previous copy**: the platform stores uploads under unique `saved_name`s, so the worker cache detects the change and syncs the new bytes; students always see the current file, never a stale copy. A file sync that fails sets `ERR_TASK_FILE_SYNC_FAILED` under **Task Problems**, and the next run that gets past that step clears it. Labels never reach a worker: the server scores every run.

---

## 3. Hugging Face Data: One ZIP per Task

Notebooks work offline: the sandbox of a submission runs with `--network none`, and a notebook must behave the same in the workspace. Models and datasets a task needs therefore come with the task, as one ZIP that you build once and upload in the task editor. Scoring itself never reads these files; only the student's notebook does.

### Building the ZIP

The ZIP holds only the folders that `hf download ... --local-dir` creates, one per repository:

```bash
hf download <org>/<name> --local-dir models/<org>/<name>
hf download <org>/<name> --repo-type dataset --local-dir datasets/<org>/<name>
zip -r hf-data.zip models datasets
```

- Every file must sit under `models/<org>/<name>/` or `datasets/<org>/<name>/`, and the ZIP must hold at least one such file. Anything else is refused, and the message names the offending path.
- Hidden files and folders (any path part that starts with `.`, such as `.cache/huggingface/` or `.gitattributes`) are skipped, not refused. The editor shows how many were skipped.
- Entries must be plain files, stored or deflated, without encryption or links.
- Every model must fit in the memory of the stage's machine, which the workspaces and the notebook runs share ([section 2](#2-python-environment-compute-and-the-sandbox)).

### Uploading, Replacing and Removing

1. Open **Edit Config** (or **Add Task**) and the **Environment** tab. **Hugging Face data** is there for notebook and file tasks.
2. Drop the ZIP on **ZIP with models/ and datasets/** (or **Replace with another ZIP**). The ZIP uploads after you save, as the last row of the upload list (see [The Upload List](#the-upload-list)).
3. When it is **Done**, the section shows the folders, the unpacked size, the number of files, the hidden files skipped and the start of the ZIP's SHA-256.
4. **Remove** marks the data for removal: the folders are struck through with "Removed when you save. Notebooks that read these folders fail until you upload a ZIP again." **Undo Delete** keeps the data. **Save Changes** removes it as a row of the upload list, before the uploads. Dropping a new ZIP instead replaces the data without a separate removal.

Administrators and the jury can upload and remove the data. Once the task's workspaces are published, the data is fixed like the public files ("The workspaces are published, so these files are fixed.").

### Limits

| Limit | Default | When it is exceeded |
| :--- | :--- | :--- |
| `HF_ZIP_MAX_BYTES` | 10 GiB | The upload fails with the limit in its message. |
| Workspace package size | 10 GiB (5 GiB when nanoColab stores files in an S3-compatible store) | With workspaces on, the public files, notebooks and every HF ZIP of the tasks that share the workspaces must fit together; the message gives the projected size and the limit. nanoColab publishes this limit, and LavBench follows it. |
| Files in the workspace package | 2,000 | Counted the same way; the message gives the projected count. |

With workspaces on, two tasks that share workspaces may carry the same folder (for example `models/<org>/<name>`) only with identical content; otherwise the upload is refused and the message names the folder and the other task.

### Where Students Find the Data

- In the workspace, the folders sit at the root next to the task folders, on the student's own disk: `/workspace/models/<org>/<name>` and `/workspace/datasets/<org>/<name>`.
- In the notebook run of a submission, the same folders are mounted read-only next to the task folder, so the same relative paths work: from the notebook, `../models/<org>/<name>` and `../datasets/<org>/<name>`. Only this task's data is visible, and `HF_HUB_OFFLINE`, `HF_DATASETS_OFFLINE` and `TRANSFORMERS_OFFLINE` are set.
- The task page lists the folders with these relative paths, only where the data reaches the student: always for a notebook task, and for a file task only when the competition has workspaces.

Workers download a task's ZIP from the server the first time a submission needs it, check its SHA-256 and size, unpack it into `HF_CACHE_DIR` and reuse it; a cache unused for `HF_CACHE_UNUSED_DAYS` (14) days is removed. Before unpacking, a worker checks that its disk has room for the ZIP and its unpacked files plus 1 GiB, and removes unused caches first when it does not. A download or unpacking failure is a platform failure (**Platform error**) and never counts against the student. When a worker's disk is still too full, the run fails as a platform error, the worker log says "Worker disk full" with the free and needed space, and the task stays open; free space on that worker. A fault of the data itself (a missing, corrupt or mismatching ZIP) blocks the task under **Task Problems** until a later run, usually the baseline after you upload the ZIP again, prepares the data.

---

## 4. AST Code Security and Dynamic Metrics Engine

### Pre-Execution AST Validation

Before any submission is queued for execution, the server executes static application security testing (AST):

1. **IPython Magics**: shell commands and magics (`%matplotlib inline`, `!ls`, `%timeit`) are stripped before AST parsing, and run as in JupyterLab unless the task bans them (**Ban Magic Commands**), which refuses the code.
2. **Module Access Verification**:
   - `banned_imports`: Explicit list of forbidden Python modules (e.g., `os, sys, subprocess, socket, requests, urllib, shutil`).
   - `whitelisted_imports`: Restrictive allowed module list (when strict mode is activated).
3. **Quota Preservation**: If AST validation fails (syntax error or restricted import), the
   request returns detailed diagnostics before a Submission row is created and before daily or
   task-period quota accounting. **No submission entry is created and no quota is consumed.**
   Baseline runs and platform failures (`detailed_status` `failed_infra`: the submission could
   not be enqueued, no worker took it within 6 hours, its worker was lost, or the worker could
   not sync task files or the task's `labels.parquet`, get a GPU, reach Docker, pull the
   environment image or finish within the Celery time limit) never count either. The limits are described in
   [Submission Limits](#submission-limits).

### Submission Limits

Two limits apply to every competitor, and a run is accepted only when both allow it:

1. **Daily limit per task.** The competition's daily limit (`max_eval_requests`) is the number
   of runs each competitor may send to each task per day. Every task has its own allowance: with
   a limit of 5 and three tasks, a competitor may send 5 runs to each task. The count resets at
   midnight in the competition's time zone. A refused run creates nothing, and the server sends
   the limit and the time it resets (`ERR_DAILY_LIMIT_REACHED`). In **Create Competition**,
   **Daily Limits (Submissions/day)** and **Time limit override (sec)** start empty with the
   placeholder "Server default": left empty, the server applies its defaults, which **Edit** then
   shows.
2. **Rolling limit per task.** A task may also set a maximum number of runs per period of hours
   (`max_submissions_per_period` per `submission_period_hours`). It counts the runs of the last
   hours of that period, not a calendar day, and frees a run when the oldest one leaves the
   period (`ERR_TASK_LIMIT_REACHED`, with the limit and the time a run frees). Leave it empty for
   no rolling limit.

Runs that fail or are killed count toward both limits. Baselines, platform failures and notebooks
refused by the AST check never count. Students see how many runs they have left on each task,
when the count resets, and their approximate place in the queue.

> [!WARNING]
> Before this release the daily limit counted the runs of the whole competition. Existing
> competitions keep their number, which now applies to each task, so their daily capacity is
> multiplied by the number of tasks. Check the daily limit of every running or upcoming
> competition and lower it where needed.

### Evaluation Queue Rules

The same rules apply to notebook and file tasks:

1. **Nothing is refused because the queue is long.** A busy round only makes students wait.
   Only a safety ceiling of 5000 waiting runs per queue (`EVALUATION_QUEUE_CEILING`), which
   protects the broker, refuses a submission with "Too many evaluations are waiting".
2. **At most 2 runs per student at once.** Each student may have 2 runs queued or running
   (`MAX_ACTIVE_RUNS_PER_USER`), across all tasks and competitions. A third submission is refused
   with "You already have 2 runs waiting or running"; it creates no submission and uses no quota.
   The student submits again when one of the runs finishes. Admin and jury test runs and
   baselines have no such limit.
3. **Who goes first.** Baselines and admin and jury test runs run first. Students follow, grouped
   by the runs they already used today on that task: none, 1-2, 3-5, then 6 or more. A student
   trying a task for the first time today waits behind fewer runs than one sending a seventh
   version. Within a group the order is the order of submission.
4. **Scoring after the deadline.** Every submission sent before the deadline plus the grace
   period is scored, even if its turn comes after the deadline: a waiting run never times out.
   Only a run whose queue message was lost ends as a platform failure, about ten minutes after it
   was sent, and uses no quota. A stage or a competition can be finalized only once its deadline
   and grace are over, no student run of it is waiting or running, and every student's
   final-selection window has closed (see the jury guide); the finalize dialog says which of
   these is missing and from when finalizing is possible. Only a student chooses their final
   submission: administrators and the jury can never select or change it.
5. **Server busy.** If the server cannot reach Redis for a moment, a submission is refused with
   "The server is busy. Please try again in a few seconds"; nothing is created.

Watch the queue on the **System status** page (section 8). Waiting times depend on the
number of worker slots: with S slots and runs of T minutes, the queue drains S/T runs per minute.
Scoring has its own slots on the server (`SCORE_WORKER_CONCURRENCY`, see
[Scoring and Evaluation Workers](#scoring-and-evaluation-workers)); file submissions wait only for
those.

### Dynamic Metrics Schema

Evaluation metrics are defined per task using a JSON schema weighting public and private score components.

**Example Multi-Metric Configuration:**
```json
{
  "accuracy": { "weight": 0.5, "higher_is_better": true },
  "f1": { "weight": 0.5, "higher_is_better": true }
}
```

### Supported Metric Categories (44 Metrics Across 12 Categories)

LavBench includes 44 evaluation metrics covering 12 problem domains:

| Category | Metric Keys | Description / Primary Use |
| :--- | :--- | :--- |
| **Classification** | `accuracy`, `f1`, `precision`, `recall`, `cohen_kappa`, `matthews_corrcoef` | Standard discrete prediction evaluation. |
| **Probabilistic** | `auc_roc`, `logloss`, `brier_score` | Calibrated continuous confidence scores. |
| **Regression** | `rmse`, `mse`, `mae`, `r_squared`, `mape`, `median_ae` | Continuous target error measurement. |
| **Seq-Labeling (NER)** | `seqeval_f1`, `seqeval_precision`, `seqeval_recall` | Entity extraction and token classification. |
| **Generative NLP** | `bleu`, `rouge`, `meteor`, `chrf`, `wer` | Translation, summarization, and text generation. `rouge` scores ROUGE-L unless its `rouge_type` option picks `rouge1` or `rouge2`. `wer` is the word error rate (lower is better). |
| **QA Extractive** | `exact_match`, `f1` (word-overlap) | Reading comprehension token overlap. |
| **Object Detection** | `map_50`, `map_75`, `map_50_95`, `recall` (box recall) | Bounding box IoU and mAP evaluation. |
| **Segmentation** | `mean_iou`, `dice`, `pixel_accuracy` | Semantic and instance mask evaluation. |
| **Keypoints** | `oks`, `pck` | Pose estimation object keypoint similarity. |
| **Image Quality** | `psnr`, `ssim` | Image reconstruction and restoration metrics. |
| **Audio Quality** | `snr`, `mel_lsd`, `si_sdr` | Speech and audio processing quality. |
| **Clustering** | `adjusted_rand_index`, `normalized_mutual_info`, `adjusted_mutual_info`, `v_measure` | Unsupervised cluster grouping similarity. |
| **Retrieval** | `ndcg_k`, `recall_k`, `mrr` | Information retrieval and ranking metrics. |

The text metrics score each row and average the rows. `bleu` and `chrf` are computed with sacreBLEU, the standard for machine translation, so on text with punctuation they differ from NLTK's values. `chrf` defaults to chrF2 (β = 2, the sacreBLEU standard), which the form preselects; choose another `beta` to change it. chrF scores computed before this change used NLTK with β = 3, so they change slightly when rescored. `wer` counts the word substitutions, deletions and insertions per reference word and can exceed 1 when a prediction is longer than its reference.

The segmentation metrics read each mask (a PNG or JPEG, or raw bytes) as a grid of class labels, with 0 as the background, so a prediction must use the same pixel values as the labels: a label marked 255 and a prediction marked 1 are different classes. `pixel_accuracy` is the share of pixels whose value matches the label. `mean_iou` and `dice` take the IoU or Dice of each foreground class found in the label or the prediction and average them; on binary masks that is the overlap of the foreground. Each metric is then averaged over the masks. A predicted mask of another size than its label fails the run with "A predicted mask has shape ..., its label ...", and the run counts toward the student's limits. A missing mask scores 0, and so does a pair without any foreground for `mean_iou` and `dice`. Earlier, `pixel_accuracy` counted only the rows of a mask that matched entirely and failed on masks with more than two values, and `mean_iou` and `dice` merged every foreground value into one class, so scores on such masks change when rescored.

---

## 5. Custom Evaluator Scripts Logic and Baseline Verification

### Custom Evaluator Script Architecture

For specialized ML problems where standard metrics are insufficient, admins can upload a custom Python evaluation script (`evaluator.py`).

#### Custom Evaluator Module Contract:
Each custom evaluator script **must** define the following module-level variables and entry-point function:

```python
METRIC_NAME = "custom_f1_score"

SUBMISSION_COLUMNS = [
    {"name": "id", "type": "string"},
    {"name": "prediction", "type": "int"},
]

LABELS_COLUMNS = [
    {"name": "id", "type": "string"},
    {"name": "label", "type": "int"},
]

EVALUATOR_OPTIONS = {
    "beta": 1.0,
}

def evaluate(df_sub, df_labels, options=None):
    """
    Evaluates competitor predictions against ground truth labels.
    
    :param df_sub: pandas.DataFrame loaded from competitor's submission.parquet
    :param df_labels: pandas.DataFrame loaded from hidden labels.parquet
    :param options: dict parsed from task's metrics_config / options_schema
    :return: dict[str, float] mapping metric names to score values
    """
    options = options or EVALUATOR_OPTIONS
    # Join DataFrames on 'id'
    merged = df_sub.merge(df_labels, on="id", suffixes=("_sub", "_gt"))
    
    # Calculate domain-specific metric logic
    correct = (merged["prediction"] == merged["label"]).sum()
    total = len(merged)
    score = float(correct / total) if total > 0 else 0.0
    
    return {METRIC_NAME: score}
```

#### Variable Specifications:
- `METRIC_NAME`: `str` — Identifier key returned in the dictionary and displayed on the leaderboard.
- `SUBMISSION_COLUMNS`: `list[dict]` — Expected columns and data types in `submission.parquet`. Used by UI for schema documentation cards.
- `LABELS_COLUMNS`: `list[dict]` — Expected columns in `labels.parquet`.
- `EVALUATOR_OPTIONS`: `dict` — Optional default parameters passed to `options`.
- `evaluate()`: `function` — Main evaluation logic receiving DataFrames and returning `dict[str, float]`. All returned metric scores are treated as **higher-is-better**.

#### Rules for Results:
- **Complete results:** every configured metric must be present and finite. A crash, a timeout, a malformed result or a missing metric fails the run as an evaluator error (see "When the Evaluator Fails on a Submission" below); a failed metric is never replaced with zero or dropped while the remaining weights are renormalized.
- **Identifiers:** ordinary submissions need unique, non-null IDs whose set and type match the labels exactly. Retrieval submissions need unique `(query_id, doc_id)` pairs and exactly the ground-truth query set.
- **Options:** `options` is the metric's `options` object from the task's metrics configuration, empty when there is none; the evaluator falls back to its own `EVALUATOR_OPTIONS`, as in the example above.

#### Where Evaluators Run:
Custom evaluators run on the server, in the score worker (`celery_score`), for notebook and file tasks alike; never on an evaluation worker or in the contestant image. Each run is an isolated process of the fixed evaluator environment below: it sees only the predictions, the labels and the options, gets at most 1024 MiB of memory, 300 seconds and 16 MiB of output (`CUSTOM_EVALUATOR_MEMORY_MB`, `CUSTOM_EVALUATOR_TIME_LIMIT_SECONDS`, `CUSTOM_EVALUATOR_OUTPUT_BYTES`), and can neither use the network nor start another program (section 6 of the architecture document). This needs a Linux kernel 5.13 or newer with Landlock on the server: `cat /sys/kernel/security/lsm` must list `landlock`. The check of submitted Parquet files and of uploaded labels runs in the same sandbox, so without Landlock file submissions fail as well.

Only the administrator can upload, replace or remove an evaluator, because it runs on the server; the jury sees a note instead of the upload. Every change is recorded in the audit log.

#### The Evaluator Environment:
`evaluate()` can import the Python standard library and only these libraries, at these versions:

| Library | Version |
|---|---|
| NumPy (`numpy`) | 2.5.4 |
| pandas (`pandas`) | 2.3.3 |
| pyarrow (`pyarrow`) | 25.0.0 |
| SciPy (`scipy`) | 1.18.1 |
| scikit-learn (`sklearn`) | 1.9.1 |

Their own dependencies are installed as well, but an evaluator should import only the libraries above. The environment is built once into the backend image, which the score worker uses, and does not change when the platform's own packages are updated, so a score does not move because of an unrelated upgrade.

To add or upgrade a library:
1. Edit `backend/evaluator-requirements.in` in a reviewed pull request.
2. Recompile `backend/evaluator-requirements.txt` with the command in its header (`pip-compile --generate-hashes`).
3. Rebuild the backend image (`make deploy-server`). The build installs the environment with `--require-hashes` and imports every installed package, so a broken environment fails the build, never a scoring run. CI also checks the file with `pip-audit`.

Every run scored with a custom evaluator records the sha256 of the evaluator (`evaluator_sha256`) and of the `evaluator-requirements.txt` it was scored with (`evaluator_env_sha256`); admins and the jury see both in the submission viewer under **Integrity & Execution Audit** (and in the API), so scores from different evaluators or environments can be told apart. A server that lacks the environment (`CUSTOM_EVALUATOR_PYTHON`, default `/opt/evaluator/bin/python`) never falls back to its own Python: the run ends as a platform failure (`failed_infra`), which does not count toward the competitor's limit, an upload is refused with "the evaluator libraries are not installed on this server.", and the server log names the missing interpreter.

#### The Upload Self-Test:
When you save a task with a new evaluator file, LavBench tests the evaluator before it saves anything:

1. It loads the evaluator in the same isolated process that scoring uses.
2. If the task already has `labels.parquet` and predictions to score (a file task's `baseline_submission.parquet`, or the output of a notebook task's latest baseline run), it scores up to 1000 of their ids (`EVALUATOR_SELF_TEST_ROWS`) once for each set of options of your custom metrics, and checks that every custom metric of the metrics configuration comes back. Each run gets 60 seconds (`EVALUATOR_SELF_TEST_TIME_LIMIT_SECONDS`).

When a task is created, the test only loads the evaluator; the baseline run then scores the whole baseline with it (see [Baseline Solution Testing](#baseline-solution-testing-is_baseline)).

If the test fails, nothing is saved and the **Evaluation** tab shows the reason under **Custom Evaluator Script**, starting with "The evaluator failed its self-test:":

| Reason | What to do |
| :--- | :--- |
| "it does not compile or does not define evaluate(submission, labels, options)." | Fix the syntax error, or define `evaluate` at the top level of the script. |
| "it stopped with an error: ..." | The message is the last line of the evaluator's output, usually the exception. Run the evaluator on your own computer with the labels and the baseline predictions, fix it and upload it again. |
| "it did not finish within 60 seconds." | Make it faster. A scoring run of the full data has 300 seconds per set of options (`CUSTOM_EVALUATOR_TIME_LIMIT_SECONDS`). |
| "it must return a dictionary that maps metric names to finite numbers." | Return `{name: float(value)}` for every metric, with no NaN or infinite values. |
| "it did not return the metric(s) ..." | Return every custom metric that the task's metrics configuration names, or remove it from the configuration. |
| "it rejected the baseline predictions: ..." | The evaluator raised `ParticipantVisibleError` on the baseline. Check the baseline file, or the check in the evaluator that refused it. |
| "this server cannot isolate evaluators; it needs a Linux kernel with Landlock (5.13 or newer)." | Run the server on a kernel with Landlock (see "Where Evaluators Run" above). |
| "the evaluator libraries are not installed on this server." | Rebuild and restart the server with `make deploy-server`. |

#### Writing a Robust Evaluator:
1. **Report problems of the submission with `ParticipantVisibleError`.** Check the required columns and values in `df_sub`; when something is wrong, `raise ParticipantVisibleError("Column 'prediction' is missing.")`. The student sees the message (up to 1000 characters) and the run counts as an invalid submission. `ParticipantVisibleError` needs no import; a script that defines its own class with that name, as Kaggle metric scripts do, works too.
2. **Let no other exception escape for a bad submission.** Any other exception, a timeout, an invalid result or a missing metric is treated as a fault of the evaluator (see below): the run does not count, and the student learns nothing about what was wrong with the file.
3. **Reject invalid numbers:** check for `NaN` and infinite values explicitly instead of turning malformed predictions into a favourable score.
4. **Return plain floats:** cast every score with `float(score)`, since `numpy.float64` values can break JSON serialization.
5. **Test with the baseline** before the contest opens (see [Baseline Solution Testing](#baseline-solution-testing-is_baseline) below), and in a practice competition ([Practice Rounds](#practice-rounds)).

#### When the Evaluator Fails on a Submission:
If the evaluator crashes, runs out of time, returns an invalid result or misses a configured metric while scoring a student's submission, the run ends as failed with the verdict `evaluator_error` and the **Platform error** badge. The student sees "The task's scoring script failed on this submission. This is not a problem with your submission, and it does not count toward your submission limits." The student's log names only the error code; the evaluator's output goes to the server log, because it could quote the labels. **System status** names the task in the error alert "The evaluator of task ... in ... failed on ... runs in the last 15 min.", which the jury of that competition sees too. A crash includes an evaluator process ended by a signal, for example by a fault in native code or by running out of memory; the score worker's log then names the signal (`Custom evaluator process crashed`).

1. Read the cause in the score worker's log: `docker compose logs celery_score | grep "Custom evaluator"`.
2. Fix the evaluator and upload it again. This works until the first competitor has submitted to the task; after that the scoring is locked ([Scoring Lock](#scoring-lock)), so test every evaluator in a practice competition before the contest.
3. A baseline that fails this way is not retried automatically, because every run would fail the same way: the task gets `ERR_BASELINE_FAILED` until a fixed evaluator is saved, which queues a new baseline.

#### Templates:
| Template | Use |
| :--- | :--- |
| [`evaluator_custom_template.py`](https://github.com/delyan-boychev/lavbench/blob/main/docs/evaluator_templates/evaluator_custom_template.py) | Reference evaluator: column checks, missing IDs, list coercion, NaN guards and JSON-safe results. |
| [`evaluator_ht1_audio.py`](https://github.com/delyan-boychev/lavbench/blob/main/docs/evaluator_templates/evaluator_ht1_audio.py) | Audio classification (IOAI home task 1): incremental accuracy for old (0-15) and new (16-28) classes. |
| [`evaluator_ht2_delivery.py`](https://github.com/delyan-boychev/lavbench/blob/main/docs/evaluator_templates/evaluator_ht2_delivery.py) | Grid delivery path (IOAI home task 2): multi-step navigation against walls, depots and destinations. |
| [`evaluator_ht3_animal.py`](https://github.com/delyan-boychev/lavbench/blob/main/docs/evaluator_templates/evaluator_ht3_animal.py) | Animal deduction (IOAI home task 3): categorization accuracy. |

Through the API, an administrator sends the script as the `evaluator_script` file when creating (`POST /api/challenges/{id}/tasks`) or updating (`PUT /api/tasks/{id}`) a task, and `delete_evaluator=true` to remove it; the task then reports `evaluator_metric_name` and `evaluator_script_path`. A jury member gets 403 `ERR_FORBIDDEN`.

> [!IMPORTANT]
> Custom evaluator scripts are validated via AST on upload. If required variables (`METRIC_NAME`, `SUBMISSION_COLUMNS`, `LABELS_COLUMNS`, or `evaluate`) are missing, upload returns HTTP 400 with an error description. A script that passes this check but fails the self-test returns HTTP 422 `ERR_EVALUATOR_SELF_TEST_FAILED` with the `reason` from the table above.

### Baseline Solution Testing (`is_baseline`)

Each task's baseline notebook is evaluated automatically to verify the task:
- A baseline run is queued when the task is created, whenever its files or scoring change, and when its stage's environment image has been built; there is no manual toggle. Until the image is built, a notebook task's baseline waits for it. Several changes in a row (a save, then its file uploads) give one run, about 60 seconds after the last change.
- Baseline runs are queued at priority 0, like admin and jury test runs, ahead of every competitor submission.
- Baseline runs never count toward any quota.
- Every way a baseline run ends settles the task the same way: the worker report, the score on the server, a run no worker picked up, a lost worker, the Celery time limit, **Kill**, or **Clear Queue** while it waits. A completed baseline removes `ERR_BASELINE_FAILED` from the task. A failed, killed or cleared baseline sets it, which blocks competitor submissions; saving the task queues a new baseline run.
- A baseline that ends with a platform failure (`detailed_status` `failed_infra`: never picked up, lost worker, GPU, Docker or the Celery time limit) is retried automatically as a new baseline run, at most 2 times (3 attempts in total). Each attempt stays in the submission list with its own logs. After the last retry fails, the task gets `ERR_BASELINE_FAILED`.
- There is no retry when the task already has another problem code, such as a file sync failure, or when scoring the run failed in the task's evaluator (`evaluator_error`) or in the platform (`scoring_error`), because every run would fail the same way: fix the cause and save the task to queue a new baseline. For `scoring_error` the score worker's log has the traceback. There is no retry either when the queue refused the run (the broker was unavailable): save the task again once the queue is back.
- Successfully evaluated baseline solutions populate the downloadable **starter baseline notebook** for competitors and appear as a **Baseline** row on that task's leaderboard tab only, never on the general or stage tabs. The row shows the fixed label "Baseline" and its scores, never the staff account that ran it. It is an unranked reference line placed where its score falls in the task's metric direction (lower-is-better tasks too), so the best competitor is #1 on every tab. It is hidden once the challenge is finalized and results are revealed, because tabs are then ordered by manual points.

---

## 6. User Management, CSV Imports and One-Time Credentials

### Bulk Competitor Onboarding via CSV

Administrators can onboard competitors in bulk via the `/admin` portal using standard CSV files.

#### Required CSV Header Structure:
```text
name,surname,middle_name,birth_date,grade,school,city
```

#### Optional Fields:
`email` and `is_anonymous` can be included in the CSV header.

#### Example CSV Content:
```text
name,surname,middle_name,birth_date,grade,school,city,email,is_anonymous
Alice,Smith,Ivanova,2008-05-12,11,Tech High,Sofia,alice@example.com,false
Bob,Jones,Petrov,2007-09-20,12,Math Gym,Plovdiv,,false
```

### Jury Accounts

1. Open **Admin Panel** → **User Management**.
2. In **Register User Account**, set **Role** to **Jury** and fill in the name.
3. Choose at least one competition in **Assign Competitions**. Without one, the account is refused with "Assign the jury member to at least one competition." under the field, because a jury member without a competition can see nothing.
4. Click **Register User** and hand over the username and password shown.

The same rule applies when you edit an account: removing a jury member's last competition, or changing a competitor to **Jury** without choosing one, is refused with the same message under **Assign Competitions**.

### One-Time Credential Slips

To distribute credentials securely during on-site competitions:

1. Open **Admin Panel** → **Competitor Registrations**.
2. Click **Reset All Passwords in Challenge**, choose the **Competition** in the **Bulk Reset Passwords** dialog, click **Continue**, and confirm in **Confirm Bulk Reset** (3 resets per 300 s).
3. Every competitor in that challenge gets a new random password, and the browser immediately saves a CSV file (`<competition>_competitors_credentials_<date>.csv`) with each competitor's ID, name, middle name, surname, birth date, username and new password.
4. The passwords exist only in that response: the server keeps no copy and the file cannot be downloaded again. Keep it safe; if it is lost, reset the passwords again.

Print a slip per competitor from the CSV. Only administrators can run a bulk reset.

### Resetting One Password

**Reset PW** on a row in **Registered Competitors** gives that competitor a new random password, shown once. Who may reset whose password:

- The administrator: any account except their own (run `setup-admin` for that).
- A jury member: only competitors of a competition they are assigned to, and only before it starts. Never an administrator or another jury member.
- Competitors: nobody.

The button appears only where the reset is allowed. To give a jury account a password of your choice, use **Edit** in **User Management** and fill in **New Password (optional)**.

### Sessions and Login Lockout

- A login lasts `SESSION_LIFETIME_SECONDS`, 24 hours by default. Using the site does not extend it. Students see a warning 10 minutes and 2 minutes before it ends; after that they log in again. Let students log in the day before a contest day to check their credentials.
- 10 failed logins for one username within 10 minutes, from any computer, lock that username for 5 minutes. 500 failed logins within 10 minutes from one address lock that address, so a whole school behind one internet address is locked only by a large guessing attack, not by a few mistyped passwords. A locked login is refused before the password is checked. The login form then shows the exact time left before the next try and counts it down. Successful logins are never limited.

---

## 7. Automated and Manual Backup Retention Rules

LavBench maintains an automated backup subsystem to safeguard competition data. Full archives contain a complete PostgreSQL database dump along with the `uploads/` assets in a `.tar.gz`; database-only archives contain the dump alone.

| Backup Type | Trigger Frequency | Retention Policy | Management & API Constraints |
| :--- | :--- | :--- | :--- |
| **Auto-Backup (full)** | Every **6 hours**, during active competitions and when idle. | Keeps the newest **3** (`BACKUP_RETENTION_COUNT`). Older ones are purged automatically. | System managed (`auto_YYYYMMDD_HHMMSS.tar.gz`). Cannot be deleted manually via API (returns HTTP 403). |
| **Auto-Backup (database only)** | Every **20 minutes** during active competitions. | Keeps the newest **18** (`BACKUP_DB_RETENTION_COUNT`), about 6 hours of history, which reaches back to the previous full backup. | System managed (`auto_db_YYYYMMDD_HHMMSS.tar.gz`). Cannot be deleted manually via API (returns HTTP 403). |
| **Manual Backup** | Triggered on demand via **"Force Backup Now"** button. | Retained **indefinitely**. Never auto-deleted by retention routines. | Administrator managed (`manual_YYYYMMDD_HHMMSS.tar.gz`). Downloadable or deletable via Admin Panel; deleting asks for confirmation first (**Delete backup?**). |

A backup is skipped unless the disk has at least twice the size of the previous backup of the same kind free (and at least `MIN_BACKUP_DISK_GB`). A skipped or failed automatic backup is retried at the next 20-minute check. Rotated log files are not backed up.

---

## 8. Worker Authentication, CLI Setup and SSE Telemetry

### Scoring and Evaluation Workers

Every score is computed on the server, by the score worker `celery_score`, a service of the Docker Compose stack. Evaluation workers only run the notebooks of notebook tasks: they send the `submission.parquet` a notebook writes back to the server and never receive the labels, the evaluator or how a task is scored, so a worker holds no scoring secret and no evaluator libraries. File tasks need no evaluation worker at all.

`make setup` asks whether you will use evaluation workers:

```text
  Will evaluation workers run the notebooks of notebook tasks?
    1) Yes: notebook and file tasks (add workers with make setup-worker)
    2) No:  file tasks only; this server scores every submission itself
```

- **Yes** (`NOTEBOOK_RUNNER=workers`, the default): both task modes are available. Add at least one evaluation worker (below). File tasks are still scored while no worker is online; notebook submissions wait for one.
- **No** (`NOTEBOOK_RUNNER=none`): only file tasks can be created. The task editor offers only **File**, an existing notebook task shows a problem under **Task Problems** and takes no submissions, and the **System status** page does not watch for evaluation workers.

To change the answer later, run `make edit` and choose **Evaluation workers** (or set `NOTEBOOK_RUNNER` in `.env`), then run `make deploy-server`.

**Sizing the score worker.** `celery_score` scores `SCORE_WORKER_CONCURRENCY` submissions at once (default 6), with one CPU per slot and `SCORE_WORKER_MEMORY` (`6g`) in all. Size it with the rule and the measured times in the architecture document (section 11, "Capacity settings"), set the values in `.env` and run `make deploy-server`.

### Ed25519 Asymmetric Worker Authentication

Worker nodes communicate securely with the backend API using asymmetric Ed25519 signature keys:
- The worker node signs requests using its private key.
- Tokens are passed in the `X-Worker-Token` HTTP header.
- The backend verifies worker signatures against registered public keys before accepting job status updates.

### Interactive Worker Setup CLI (`make setup-worker`)

Execution workers are configured and launched using interactive CLI commands:

```bash
# 1. Fetch environment template from server:
scp user@server:~/lavbench/worker.env .

# 2. Run interactive setup wizard:
make setup-worker
```

Update every evaluation worker together with the server: workers on another version do not take every priority of the queue, and the **System status** page marks them **Update needed**.

External workers only run notebooks; they never score. The former `internal` and `both` worker types no longer exist — the internal workers are two services inside Docker Compose: `celery_worker` (`-Q celery,internal`) handles the short system tasks (watchdog, leaderboard recalculation), and `celery_worker_long` (`-Q internal_long`) the long ones (backups, nanoColab syncs), so a backup never delays the leaderboard. Every evaluation worker must run the same LavBench version as the server, because the queue priorities are part of the code. Every evaluation worker consumes `cpu_queue`; a host set up with GPUs (`WORKER_GPU_ID` set) also runs a second worker on `gpu_queue`, with one slot per listed device. The weekly Docker image prune (which also removes the environment images the host has not used for `ENVIRONMENT_IMAGE_KEEP_DAYS`, 14 by default) and the daily task-directory sweep go to the `host_maintenance` broadcast queue, which only the CPU worker of each host consumes (`-Q cpu_queue,host_maintenance`), so each host cleans up after itself once and `cpu_queue` and `gpu_queue` carry only evaluations. A host that is offline when a run is sent misses that run; the next daily or weekly run catches up.

The `make setup-worker` wizard guides you through:
1. **Execution Engine Mode**: Docker sandbox container (recommended) or local environment.
2. **GPU Configuration**: Select GPU IDs detected via `nvidia-smi`, the GPU type as nanoColab names it (`WORKER_GPU_TYPE`, for example `nvidia-l4`), and the cores and RAM per GPU task.
3. **CPU Core Allocation**: Set the cores and RAM per CPU task.

The cores and RAM per task are the size of one sandbox, and a hard limit: a notebook run gets exactly its stage's machine, and a worker whose sandbox is smaller than the machine refuses the run as a platform failure ([Limits of a Run](#limits-of-a-run)). Size them for the largest machine your stages use.
4. **Worker Concurrency**: Auto-calculates optimal worker concurrency based on GPU and CPU availability.

#### Per-Worker Hardening Knobs

Workers are configured **individually** in `worker.env` — there is no server-side inheritance. The wizard and `deploy-worker.sh` recognize the following extra settings:

| Variable | Purpose |
| :--- | :--- |
| `WORKER_GPU_ID` | Comma-separated GPU IDs this worker may use (e.g. `0,1,3`), written by `scripts/setup-worker.sh`. Each GPU run locks one free device in Redis and pins it (`DeviceRequest(device_ids=[...])`), and the host runs one `gpu_queue` slot per listed device. A sandbox never gets every GPU of the host: a GPU run that cannot lock a device (none listed, Redis unavailable, or none free within `GPU_ACQUISITION_TIMEOUT`) ends as a platform failure with the code `gpu_unavailable`, which does not count toward the student's limits, and **System status** shows the worker's problem "no GPU device could be allocated". |
| `WORKER_GPU_TYPE` | The GPU type of those devices, exactly as nanoColab names it (e.g. `nvidia-l4`), written by `scripts/setup-worker.sh`. The competition and stage forms offer only GPU types a live worker reports, and a GPU run on a worker of another type, or without one, is refused as a platform failure. |
| `CPU_RAM_PER_TASK_GB`, `CPU_CORES_PER_TASK`, `GPU_RAM_PER_TASK_GB`, `GPU_CORES_PER_TASK` | The memory and cores of one sandbox, for CPU and GPU runs. A run whose stage's machine needs more is refused as a platform failure; it does not count against the student. |
| `WORKER_SANDBOX_STORAGE_OPT`, `MAX_COLLECT_BUFFER_BYTES`, `MAX_EXTRACT_MEMBER_BYTES` | Per-worker task-execution caps mirroring the server defaults. All are hard limits; the Docker storage driver must enforce `storage-opt`. |
| `MAX_WORKER_LOG_BYTES` | Rotation threshold for the worker remote log (`worker_remote.log` shipped to the server via `/api/workers/logs`). Default 10 MB. |
| `ENVIRONMENT_REGISTRY` | The registry nanoColab pushes the environment images to, exactly as nanoColab names its images (locally `localhost:5050/nanocolab`, in the cloud for example a GCP Artifact Registry repository). Required for notebook runs: the worker runs only images pinned by digest under it. For an Artifact Registry host (`REGION-docker.pkg.dev`), `deploy-worker.sh` configures Docker's credential helper `docker-credential-gcr`, which pulls with the VM's service account: create the worker VM with nanoColab's environment pull service account (the role `roles/artifactregistry.reader` on that repository) and the access scope `cloud-platform`. No key or password is stored. A local registry needs no credentials. |

The compose `celery_worker` service (system tasks only) runs with `init`, `cap-drop: ALL` plus the minimal `CHOWN`/`SETUID`/`SETGID` capabilities needed to drop privileges to `nobody`, `no-new-privileges`, and memory/CPU caps set via `WORKER_MEM_LIMIT`/`WORKER_CPU_LIMIT`. It never executes untrusted submission code: notebooks run in the eval-worker sandboxes, and custom evaluators in the isolated processes of `celery_score`, which runs with no capabilities, `no-new-privileges` and no Docker socket.

> [!NOTE]
> Workers need no Hugging Face access: they download each task's Hugging Face ZIP from the server (see [section 3](#3-hugging-face-data-one-zip-per-task)).

#### Deploying and Editing Workers:

```bash
# Launch worker process:
make deploy-worker

# Re-configure worker parameters via menu editor:
make edit-worker
```

> [!WARNING]
> When running an evaluation worker on the primary web server host, reserve at least 2 CPU cores for Gunicorn, PostgreSQL, and Redis processes.

### System Status

**System status** in the Admin Panel sidebar shows how the platform is doing, with the number of alerts next to it. The page refreshes every 15 seconds while the tab is visible; **Updated ...** says how old the data is and **Refresh now** asks again. When a refresh fails, the page keeps the last data with "Could not refresh. Showing the status from ...", and data older than a minute shows "This status is from ... and may be out of date." The page never asks the workers or nanoColab; everything comes from worker heartbeats, the broker, the database and markers that the periodic jobs leave.

The page has three levels:

- **Alerts** say what to act on, errors first, each with the time it started ("since ...").
- **Components** say what users feel: **Website and API**, **Scoring** and **Workspaces (nanoColab)**, each **Operational**, **Degraded performance**, **Partial outage** or **Major outage**, with the reasons. Workspaces have no status, and the page says why, while nanoColab is not set up (`NANOCOLAB_API_URL` is empty) or no competition or stage with workspaces is open or within `NANOCOLAB_AUTO_PUBLISH_LEAD_HOURS` of its start.
- **Checks** say whether each part is healthy: **Database**, **Broker Redis**, **Cache Redis**, **Scheduler**, **Backups**, **Server disk**, **Workers** and **nanoColab** (only when nanoColab is connected). Each shows **OK**, **Warning**, **Error** or **Unknown**, the values read (for example "Last tick 30 seconds ago") and "Reading from ...", the time of that reading: the last scheduler tick, the last database backup, the last nanoColab contact, or the moment of the check. **No reading** means the value could not be read.

Below them are the **Submissions** counts (collecting files and the oldest of them, queued, running of the slots of the evaluation workers and the score worker, the oldest wait, and completions, failures and platform failures in the last 15 minutes; refused files are not failures and are not counted there), the **Queues** (consumers and waiting runs of `score`, `cpu_queue` and `gpu_queue`, only `score` without evaluation workers, and any other queue a worker reports), the **Workers** (one card per worker with its status, type, queues, version, free disk, last heartbeat, concurrency, CPU cores, RAM, **Each run gets** (the memory and CPU cores of one sandbox), GPU and the last problem; a GPU worker without `WORKER_GPU_TYPE` shows "GPU, type not set (WORKER_GPU_TYPE)") and the **Workspaces** of the competitions. Workers send a heartbeat every 30 seconds (`WORKER_HEARTBEAT_SECONDS`) and count as stale after 90 seconds (`WORKER_HEARTBEAT_STALE_SECONDS`); a worker that stops cleanly removes itself from the list.

#### Alerts

A link under an alert opens the section to act in: **Open the submission queue** (**Submission Queue**), **Open backups** (**Database Backup**) or **Open the competition** (**Manage Competitions & Tasks**, with that competition selected). Alerts about the platform itself have no link.

| Alert | Severity | What to do |
| :--- | :--- | :--- |
| "The database does not answer." | Error | Check the `db` container and its disk. The website and scoring are down. |
| "The broker Redis is down or cannot write." | Error | Check the `redis` container, its memory and its disk. Submissions cannot be queued. |
| "The cache Redis does not answer." | Warning | Restart `redis-cache`. Pages are slower; nothing is lost. |
| "The scoring worker is down: submissions wait in the queue without a score." | Error | No live worker consumes the `score` queue, so nothing is scored. Check `docker compose ps celery_score` and `docker compose logs celery_score`, then restart it with `docker compose up -d celery_score`. Waiting submissions are scored once it is back. |
| "No evaluation worker is online. Notebook submissions wait in the queue until one reports in; file submissions are still scored." | Error | Start or reconnect an evaluation worker. Raised only with evaluation workers (`NOTEBOOK_RUNNER=workers`). |
| "gpu_queue has waiting submissions, but no worker consumes it." | Error | Start a GPU worker. On a stack without GPUs, see the purge note below. |
| "Scoring is stuck" | Error | Submissions wait, the oldest for over 15 minutes, and none finished in 15 minutes. Check the score worker's log (`docker compose logs celery_score`) and the evaluation workers' logs; **Kill** a stuck run in the queue. |
| "The files of ... submissions have waited ... min to be collected. Check the fetch worker and nanoColab." | Error | A workspace file submission has been **Received** for over 15 minutes. Check the fetch worker's log (`docker compose logs celery_fetch`) and whether nanoColab answers; the submissions keep their place and are fetched again every few minutes. To give one up, **Kill** it in the queue: it ends as a platform failure and does not count. |
| "Collecting submitted files fails for a reason only an operator can fix: ..." | Error | nanoColab refused the fetch for a reason it will not retry, for example a wrong key or scope, or an export path the event does not declare. Fix the cause; the waiting submissions are fetched again every few minutes. |
| "Scoring is delayed" | Warning | The oldest run has waited over 10 minutes (`STATUS_QUEUE_DEGRADED_SECONDS`); the alert estimates when the queue clears. Add workers or wait. |
| "... runs failed for platform reasons in the last 15 min." | Warning | At least 3 runs and 20 % of the finished ones (`STATUS_PLATFORM_FAILURE_MIN`, `STATUS_PLATFORM_FAILURE_RATIO`). Read their logs and the workers' last problems. They do not count against the students. A failing custom evaluator has its own alert below. |
| "No periodic job has run for ... min." | Warning, error after five times as long | No tick for 2 minutes (`STATUS_SCHEDULER_STALE_SECONDS`). Check `celery_beat` and the internal worker. |
| "The internal worker is down" | Error | Restart `celery_worker`. Leaderboards and periodic checks stop. |
| "The long-task worker is down" | Warning | Restart `celery_worker_long`. Backups and nanoColab syncs wait. |
| "nanoColab does not answer." | Error | nanoColab failed for over 3 minutes while a workspace window is open. Contact the nanoColab team; consider the emergency upload (section 11). |
| "The workspaces for ... report a problem." | Error | Open the competition's **Workspaces**; the reason is under the chip (section 10). |
| "The workspaces for ... should be published by now" | Error | The stage has started without a publish. Publish it. |
| "The workspaces for ... are not ready yet." | Warning | Published workspaces are still preparing, or their status is out of date. Check nanoColab. |
| "No live evaluation worker can run the notebooks of ... with ... GiB of memory and ... CPU cores per run." (with "on a ... GPU" for a GPU stage) | Error from the stage's start, warning before | No online worker has a sandbox large enough for the stage's machine, or the stage's GPU type. Its runs end as platform errors and do not count. Raise `CPU_RAM_PER_TASK_GB` and `CPU_CORES_PER_TASK` (or `GPU_RAM_PER_TASK_GB`, `GPU_CORES_PER_TASK` and `WORKER_GPU_TYPE`) on a worker, or choose a smaller machine for the stage. The jury of that competition sees this alert too. |
| "The last backup failed." | Error | Read the backend log and click **Force Backup Now**. The alert clears after a successful backup or after 7 days. |
| "The backup disk has ... GiB free" | Error | Free space on the backup disk. |
| "The last database backup is ... min old." | Warning, error after three intervals | Check `celery_beat` and the long-task worker. |
| "The ... disk on the server has ... GiB free." | Warning below 5 GiB or 10 % (`STATUS_DISK_WARN_GIB`), error below 1 GiB | Free space on the uploads or logs disk. |
| "Worker ... stopped sending heartbeats." | Warning | The worker stopped without a clean shutdown. Check that host. |
| "Worker ... runs version ...; the server runs ..." | Warning | Update the worker. It still evaluates; this is only a warning. |
| "Worker ... uses other queue priorities than the server" | Error | Update the worker now: it skips some runs. |
| "Worker ... has ... GiB of disk free." | Warning below 2 GiB (`STATUS_WORKER_DISK_WARN_GIB`), error below 1 GiB | Free space on that worker (Hugging Face cache, environment images). |
| "Worker ... recently failed a run" | Warning | Its last run failed on the platform: the Hugging Face cache, a file sync, the pull of the environment image, a stage's machine or GPU the worker cannot give, or another platform failure. It clears after the worker's next normal run or after an hour. |
| "Task ... in ...: ..." | Error while the competition runs, warning before | The task has a problem under **Task Problems** (section 2). Fix the task. |
| "The evaluator of task ... in ... failed on ... runs in the last 15 min." | Error | The task's custom evaluator stopped with an error, ran out of time or memory, or returned no valid metric; each run's log says which. Correct the evaluator on the task's **Evaluation** tab, where the self-test checks it before saving. These runs have no score and do not count against the students. The jury of that competition sees this alert too. |
| "... messages could not be delivered and wait in the dead-letter list." | Warning | Celery tasks that failed for good in the last 24 hours. Read them with `GET /api/admin/dead-letters`. |

#### Version and Build

The **Version** column compares each worker with the server: the package version plus the build id, for example `<version>+<commit>`. `scripts/deploy-server.sh` and `scripts/deploy-worker.sh` set the build id (`LAVBENCH_BUILD`) to the short git commit they build from. When you build the images yourself, pass it the same way:

```bash
LAVBENCH_BUILD="$(git rev-parse --short HEAD)" docker compose build
docker build -t lavbench-worker -f backend/Dockerfile.worker \
  --build-arg LAVBENCH_BUILD="$(git rev-parse --short HEAD)" backend/
```

A different version or build is only a warning. A worker with other queue priorities is an error and shows **Update needed**.

#### Old Maintenance Messages in `gpu_queue`

Earlier versions sent the weekly image prune and the daily sweep to `gpu_queue` as well. On a stack without a GPU worker these messages were never taken, and the page shows "gpu_queue has waiting submissions, but no worker consumes it." On such a stack only, check the queue and purge it once:

```bash
docker compose exec redis redis-cli LLEN gpu_queue
docker compose exec celery_worker celery -A tasks.celery purge -Q gpu_queue -f
```

> [!CAUTION]
> Purge `gpu_queue` only where no GPU worker exists. Never purge `cpu_queue`: it holds the students' runs.

#### Public Status

`GET /api/status` is a public summary with the same words and `server_time`, the server's clock, which the student pages use for their countdowns. Point an external uptime check at it and alert on `major_outage`. It is sent with `Cache-Control: no-store`; the status itself is cached for 30 seconds (`STATUS_CACHE_SECONDS`). `GET /api/health` stays a liveness check (database, both Redis instances, disk) for the container health checks. Jury members see a reduced page; see the jury guide.

---

## 9. Audit Logging and Score Justification Trail

### Audit Logging System

Every sensitive administrative and jury operation is permanently recorded in the system audit trail (`AuditLog` database table).

- **Tracked Operations**:
  - Challenge, stage, and task creation, modification, or deletion.
  - Lifecycle state transitions (`finalize`, `archive`, `freeze`).
  - Account creation, CSV user imports, and password resets.
  - Manual score modifications, by jury members or admins.
  - **Extend** of a stage or the competition, with the old and new end and the reason, by an administrator or the jury.
  - Workspace environments: **Publish**, **Sync** (a problem that appears or clears, shown as **System**) and **Open workspace**, with the student who opened it as the actor. Changes to the **Student workspaces** setting are logged with the competition's **Update**.

### Post-Finalization Score Modification Justifications

If an administrator or jury member modifies a competitor score after a competition has been finalized (`scores_finalized=True`):

1. The manual points dialog on the **Leaderboard** shows a mandatory **Reason / Changelog note** field.
2. The user must enter a detailed justification reason explaining the adjustment (e.g., *"Re-evaluation approved by jury due to baseline dataset formatting revision"*). Without it, the dialog does not save and shows the message under the field.
3. The backend records an immutable log entry containing:
   - User ID & Role of the editor
   - Target Competitor & Submission ID
   - Original Score vs Updated Score
   - ISO Timestamp
   - Textual Justification Reason

Administrators can inspect these audit trails at any time via **Admin Panel** → **Audit Logs**.

### Official Results and the Scores CSV

- **Finalizing writes the official ranking.** When the jury finalizes a stage or the competition, LavBench stores the ranking by points at that moment (a results snapshot). A points change after finalizing and before the results are revealed stores a new snapshot; after the reveal, points cannot change.
- **Ties.** Competitors with the same value share a rank, and the next rank is skipped (two at 1, then 3). Tied rows are listed in alphabetical order of the name the viewer sees: the alias where names are hidden. Runtime and submission time never break a tie.
- **Scores CSV.** **Scores (CSV)** is available once the competition is finalized and reads the latest snapshot of the competition. Its columns are `Rank`, `Alias ID`, `Name`, `Surname`, `Username`, `Email`, `School`, `City`, `Grade`, then for each task `Points: <task>` and `Score: <task>` (the private score where one exists, else the public one), then `Total Points` and `Total Score` (the sum of the private scores). Numbers have 4 decimals; a competitor without a rank has an empty `Rank`.

---

## 10. Student Workspaces (nanoColab)

When the platform is connected to nanoColab (`NANOCOLAB_API_URL` is set), students can work in a JupyterLab workspace that already holds their task files. Without that connection, no workspace setting or card appears anywhere.

You choose the workspace setting once per competition. Every stage gets its own workspaces from that setting; a competition without stages uses it directly. The workspaces run in the stage's Python environment and on its machine, the same as its notebook runs ([section 2](#2-python-environment-compute-and-the-sandbox)). Each task gets a folder in the workspace root, named by the task's folder name (from its title, for example `image-classification/`), holding the task's public files and its baseline notebook as `solution.ipynb`. Hidden files such as `labels.parquet` never reach the workspaces. Students submit with the green **Run and submit: <folder>** button in JupyterLab: it runs `solution.ipynb` from the top and, only if every cell succeeds, copies it and `submission.parquet` into the hidden `<folder>/.submission/`, the only place LavBench reads from ([section 11](#11-task-evaluation-modes-and-workspace-submissions)).

### Choosing the Setting

1. Open **Admin Panel** → **Create Competition**, or **Manage Competitions & Tasks** → **Edit** on the competition. The **Student workspaces** section is part of the form, below **Python environment and compute**; **Learn more** in its header opens this section of the guide.
2. Turn on **Give students a workspace** and fill in:
   - **Storage per student (GiB)**: the student's own room for files and outputs, from 10 to 100 GiB (the range nanoColab publishes; the task files come on top). It starts at 10 GiB, or at the nearest end of that range when 10 GiB falls outside it. The hint under it shows the disk per student with the task files, for example "Disk with task files: 13 GiB", or a range such as "12-15 GiB" when the stages' task files differ. The task files are each stage's package (the tasks' public files, solution notebooks and unpacked Hugging Face data), rounded up to whole GiB and recomputed when tasks change, until publish.
   - **Publish automatically**, if you want it. The line under it says when: by default "24 h before each stage starts", or "24 h before the competition starts" without stages (the lead is `NANOCOLAB_AUTO_PUBLISH_LEAD_HOURS`).
   - **More options** → **Keep archives until**: optional. Left empty, each stage's archives are kept for 30 days after its end. A chosen date must be after the competition ends and at most 365 days later. A refused date opens **More options** and moves the cursor to the field.
3. Click **Create Competition** or **Save Changes**. The setting is saved with the rest of the form.

The setting applies to every stage; the line under the section title says "Applies to every stage. Published stages keep their settings.", or "Applies to the whole competition." when the competition has no stages. Stages that are not published yet follow later changes; published stages keep the setting they were published with, and the form names them under the storage field, for example "Round 1 is published and keeps 13 GiB". When every stage is published, the section shows "All stages are published, so these settings are locked." (without stages: "The workspaces are published, so these settings are locked.") and its fields are disabled (`ERR_ENVIRONMENT_LOCKED`). While the form is still checking this, the fields stay disabled for a moment. Stages have no workspace setting of their own (only their own environment and compute, [Stage Environment and Compute](#stage-environment-and-compute)): the stage form says "Workspaces use the competition's settings." with an **Edit workspace settings** button that opens the competition's form at its **Student workspaces** section.

Adding the first stage to a competition moves its tasks and its workspaces to the stage ([Stages and Tasks](#stages-and-tasks)). The competition's own workspaces, not published yet, are turned off and kept, so deleting the last stage later turns them on again. Once a competition without stages has published its workspaces, it can no longer get stages (`ERR_ENVIRONMENT_LOCKED`), and once it has started it cannot get its first stage (`ERR_FIRST_STAGE_AFTER_START`).

Turning **Give students a workspace** off before publishing keeps the stage's draft at nanoColab, so you can turn the workspaces on again. When a stage (or a competition without stages) ends without being published, LavBench cancels its draft at nanoColab automatically.

### Publishing

1. On the competition card, click **Workspaces**. The view opens at its top and lists each stage, or the whole competition when it has no stages. **Edit settings** opens the competition's form scrolled to its **Student workspaces** section; **Back** returns to the competition card.
2. Each stage shows a status chip and one line with its phase, see [Status Chip](#status-chip), and its environment with the build badge ([Build States](#build-states)). The chip updates by itself: **Uploading** with a percentage, then **Preparing**, then **Ready**.
3. Click **Publish**, or let automatic publishing do it (the line then says "Publishes automatically on ..."). The dialog **Publish Round 1?** (**Publish the workspaces?** for a competition without stages) shows the **Environment** and the **Disk per student**, says when students can open their workspaces ("right away" once the start has passed) and that settings and task files then lock; it starts on **Cancel**. Click **Publish** to confirm. Publishing cannot be undone.

Workspaces open at each stage's start and close at its end plus the grace period. For each stage the view also shows **Open** (the window, its end including the grace period), **Disk per student**, **Places** (registered students plus a margin) and **Task folders**; **More details** shows **Keep archives until**.

### After Publishing

- The stage's workspace settings, its environment, image and compute, its start, the task folder names, the public task files and the baseline are locked. Hidden files (the labels, the baseline submission) and the evaluator can still be replaced by an administrator with a reason, see [section 11](#11-task-evaluation-modes-and-workspace-submissions).
- To give more time, click **Extend**, choose the **New end** and give a **Reason** of 8 to 2000 characters ([Fixed Times and Extend](#fixed-times-and-extend)). It moves this stage's end later and works only before the workspaces close; students keep working until the new end plus the grace period. The close is fixed at publish: a later change of the grace period does not move it. The reason is saved in the audit log and sent to nanoColab. A refused value is shown under its field.
- **Show student workspaces** lists every registered student: alias and username, **First opened** (or **Not opened**), **Last opened** and the **Latest submission** with its status.
- **Restore task files** on a student's row writes a task's original files back into that student's workspace, for example when they deleted the data by mistake. Choose the task in the dialog (a stage with one task needs no choice) and click **Restore files**; the dialog starts on **Cancel**. All of the task's original files, in every subfolder, replace the student's versions, and deleted ones come back; files the student added and their prepared submissions in `.submission/` stay. A running workspace keeps running, and the row says "Restoring files" until it is done. The button appears once the student has opened their workspace, until the workspace closes; only one restore or restart runs at a time per workspace. Every restore is recorded in the audit log with who asked for it and the task. Students can restore their own task's files from the task page.

### Status Chip

The line under the stage's title says where it is in its life:

| Phase line | Meaning |
| :--- | :--- |
| "Workspaces are off" | No workspaces for this stage or competition. Turn them on with **Edit settings**. |
| "Not published - opens ..." | Not published yet. Publish it once the chip says **Ready**. |
| "Not published yet" | The start has passed and the stage is not published, so students cannot open their workspaces. Publish it as soon as the chip says **Ready**. |
| "Publishes automatically on ..." | Automatic publishing is on and runs at that time, once the chip says **Ready**. |
| "Publishes as soon as it is ready" | The time for automatic publishing has come; it runs at the next check after the chip says **Ready**. |
| "Published - opens ..." | Published; students can open their workspaces from the start. |
| "Open - closes ..." | Students can work now. **Extend** moves the end later. |
| "Ended ..." | The window and its grace period are over. The status chip is no longer shown. |
| "Not published - ended ..." | The stage ended without being published; students never had workspaces for it. |

The chip says how ready nanoColab is; under it, "Checked 20 seconds ago" tells how old the status is and moves on every 30 seconds:

| Chip | Meaning | What to do |
| :--- | :--- | :--- |
| **Off** | No workspaces for this stage or competition. | Turn them on with **Edit settings**. |
| **Uploading** | The task files are being packaged and uploaded. | Wait until **Ready**. |
| **Preparing** (**Preparing for N min** after publishing) | nanoColab is preparing the workspaces. A red flag and "Preparing is taking longer than expected. Check nanoColab." appear after `NANOCOLAB_PREPARING_ALERT_MINUTES` (10 by default). | Wait until **Ready**; if the flag appears, check nanoColab or contact its team. |
| **Ready** | Before publishing: ready to publish. After publishing: students can open their workspaces during the window. | Publish, or let automatic publishing do it. |
| **Problem** | The reason is shown under the chip, with nanoColab's details. | Fix what is shown, often the task files. The next check, within a minute, picks up the fix. For "nanoColab runs a different image in these workspaces than notebook runs use, so runs wait until both match again.", see below. |
| **Unknown** | The status from nanoColab is out of date; the line under the chip says "Last update ..." | It refreshes by itself; if it stays, check that the workers and the beat scheduler run. Students can still try to open their workspace. |

### Errors and Troubleshooting

A refused value in **Student workspaces** is shown under its field and in a notification; the overlap error appears as a notification only. Errors of the environment fields are in [section 2](#environment-errors):

| Message | Cause |
| :--- | :--- |
| "Storage per student must be between 10 and 100 GiB." | The range is the work space nanoColab accepts per student; it adds the task files on top, so they no longer reduce the maximum (`ERR_INVALID_WORKSPACE_SIZE`). |
| "Keep archives until a date after the competition ends, at most 365 days later." | The archive date is out of range (`ERR_INVALID_ARCHIVE_DATE`). |
| "Round 1, Round 2 would have workspaces open at the same time, counting the grace period after each end. A student has one workspace at a time, so leave a gap between them." | Two stages overlap, counting the grace period after each end (`ERR_ENVIRONMENT_OVERLAP`). It is checked when you turn workspaces on, add a stage or move one; move a stage so they leave a gap. |

- **Stuck in Preparing:** the chip flags it after `NANOCOLAB_PREPARING_ALERT_MINUTES`. LavBench cannot fix this itself; check nanoColab.
- **"The workspaces have no free places left."** The places are the registered students plus a `NANOCOLAB_ATTENDANCE_HEADROOM_PERCENT` margin, fixed at publish. Students registered after publishing use up that margin, so register students before you publish.
- **Problem** states name their cause: no task files to package, a package too large, more than 16 tasks, a package nanoColab rejected, a failed environment build ([When a Build Fails](#when-a-build-fails)), or a failed sync with nanoColab's message. Fix the cause; the next check retries.
- **"nanoColab runs a different image in these workspaces than notebook runs use, so runs wait until both match again."** (`ERR_ENVIRONMENT_DIGEST_MISMATCH`) nanoColab reports another image for the published workspaces than the one LavBench's notebook runs use. Notebook submissions and baselines of that stage are paused until the two match again; students' workspaces are not affected. LavBench cannot fix this itself: contact the nanoColab operator, who must restore the image the stage was published with. Before publishing, LavBench builds the image again by itself instead.

---

## 11. Task Evaluation Modes and Workspace Submissions

Every task is scored in one of two modes, chosen first in the task editor (**Evaluation mode**):

| Mode | What the student submits | What LavBench runs |
| :--- | :--- | :--- |
| **Notebook** | Selected cells of an uploaded notebook or, in a competition with workspaces, every code cell of the `solution.ipynb` that **Run and submit** prepared in the task folder's `.submission/` | The cells in the sandbox of an evaluation worker; the server scores the `submission.parquet` they write |
| **File** | `submission.parquet` and `solution.ipynb` that **Run and submit** prepared in the task folder's `.submission/` | No student code: the server checks and scores the Parquet |

The mode is locked once a competitor has submitted to the task: the editor then shows it read-only with "Locked: competitors have already submitted to this task." On a platform without evaluation workers only **File** is offered ([Scoring and Evaluation Workers](#scoring-and-evaluation-workers)).

### Scoring Lock

Once any competitor has submitted to a task, how its runs are scored is fixed, so every run is scored by the same rule. Baselines and your own test runs do not lock it. From then on these changes are refused with "Scoring cannot change after competitors have submitted. Rescoring comes in a later release.":

- the metrics configuration;
- the custom evaluator file (a new upload or its removal);
- the public split percentage;
- the hidden scoring file `labels.parquet` (a new upload or its removal).

The task editor disables these fields and says why. The time limit and the import rules stay editable, because they change which later runs succeed, not how a run is scored. Rescoring existing runs comes in a later release, so check the metrics, the evaluator and the labels with the baseline and in a practice competition, before the first competitor submits.

### Creating a Notebook Task

1. Open **Manage Competitions & Tasks** and click **Add Task** on the competition.
2. Leave **Evaluation mode** on **Notebook**. Fill in the **Task Title**; the **Workspace folder** is made from the title unless you type one. When the competition has stages, choose the **Competition Stage** ([Stages and Tasks](#stages-and-tasks)).
3. Set the scoring in **Evaluation**, and the time limit and the import rules in **Sandbox**. The Python environment, memory, CPU and GPU come from the task's stage ([section 2](#2-python-environment-compute-and-the-sandbox)).
4. In **Files**, drop the baseline notebook and the data students need into **Students get these**, and `labels.parquet` into **Hidden: labels, baseline submission**. Models and datasets go in **Environment** as one ZIP ([section 3](#3-hugging-face-data-one-zip-per-task)).
5. Click **Create Task**. The task is saved with its baseline notebook, then the data files upload in the upload list ([The Upload List](#the-upload-list)). The baseline notebook runs once the stage's environment is **Built** and its machine is checked; the task opens for submissions once it completes.

### Creating a File Task

1. Click **Add Task** and set **Evaluation mode** to **File**. The **Sandbox** tab disappears, and **Environment** keeps only the Hugging Face data.
2. Set the scoring in **Evaluation** as for a notebook task.
3. In **Files**:
   - **Students get these**: the data, and optionally a starter notebook (`.ipynb`), which students find as `solution.ipynb` in the task folder. It should save `submission.parquet` next to itself.
   - **Hidden: labels, baseline submission**: `labels.parquet` and `baseline_submission.parquet`, a correct submission that is scored as the task's baseline. Both are required; until both are uploaded, the task shows them under **Task Problems** and refuses every submission, staff test runs included. `labels.parquet` and `baseline_submission.parquet` always go to the hidden list, even when dropped among the public files.
4. Click **Create Task**. The task is saved, then the files upload in the upload list, `labels.parquet` first. The baseline submission is checked against the labels when it arrives ("baseline_submission.parquet cannot be scored: ..." with the reason in its row when it does not match), and again whenever the labels are replaced, and then scored like a student's file.

File tasks need student workspaces ([section 10](#10-student-workspaces-nanocolab)): students submit from their workspace, and a file task without a published environment refuses submissions (`ERR_TASK_NOT_WORKSPACE_BACKED`).

LavBench reads a student's files only from `<folder>/.submission/`, which the **Run and submit** button fills after a run in which every cell succeeded; a failed or stopped run leaves the previous files there. The button records the Parquet's SHA-256 in the notebook's metadata (`lavbench_submission`), and LavBench refuses a pair that does not match, or a notebook without that record, with "Your prepared files changed or were not made by the Run and submit button. Press it again, then Submit." (`ERR_SUBMISSION_NOT_PREPARED`): nothing is created and no run is used. The button then submits at once through nanoColab's signed call, which LavBench accepts only while `NANOCOLAB_WEBHOOK_SECRET_FILE` holds the secret shared with nanoColab (integration note); without it, or when the call fails, JupyterLab says "Prepared. Submit in LavBench" and the student uses **Submit from workspace**. Each prepared run counts once, whichever place submits it. A notebook task's prepared notebook is shown read-only and sent whole, without cell selection. The emergency upload takes the files directly and has no such check.

### Files and the Workspace Folder

- Public file names must be plain names that a workspace accepts; a name nanoColab would refuse is rejected at upload ("Invalid filename").
- `labels.parquet` is checked when it arrives (the row shows **Checking**). Labels with more ids than a submission can be checked against within `SUBMISSION_CHECK_MAX_MEMORY_MB` (4096 by default) are refused with "labels.parquet holds more ids than a submission can be checked against (4096 MB)." (`ERR_LABELS_TOO_LARGE`), and labels with repeated ids, ids that are not numbers, text, dates or times (true/false values included), or wrong columns with "Invalid labels.parquet schema." (`ERR_INVALID_LABELS_SCHEMA`). Both appear in the file's row of the upload list, and the stored labels stay in use.
- The **Workspace folder** follows the title until you type a name or the workspaces are published. Use lowercase letters, digits and hyphens, at most 40 characters, not `models` or `datasets`. Empty it to go back to the name made from the title.

### Changing Files After Publish

Once the task's workspaces are published:

- **Workspace folder**, **Students get these** and the Hugging Face data are fixed and shown read-only.
- An administrator can still replace or remove hidden files or the evaluator: make the change, fill in **Reason for changing hidden files**, and save. The reason goes with every hidden file uploaded or removed in that save and is kept in the audit log, and the baseline runs again.
- The jury sees the reason field disabled with "Only an administrator can replace hidden files or the evaluator after publish."

### Emergency Uploads During a nanoColab Outage

In a competition with workspaces, competitors submit from their workspace only: a file task takes `submission.parquet` and `solution.ipynb` from the task folder's `.submission/`, and a notebook task takes every code cell of the `solution.ipynb` there. When students cannot reach their workspaces, an administrator can let a task take uploads instead:

1. Open **Edit Config** on the task. In **General**, turn on **Allow the emergency upload (nanoColab outage)**.
2. Type the reason in the confirmation and click **Allow uploads**. The reason is required. The switch applies at once, without **Save Changes**, and is recorded in the audit log.
3. Students then also see an upload area: `submission.parquet` and `solution.ipynb` for a file task, a notebook for a notebook task. The same checks and limits apply, and the submission is marked **Emergency upload**.
4. When the outage is over, turn the switch off and confirm with **Stop uploads**.

The switch exists only in competitions with workspaces, for file and notebook tasks alike. In a competition without workspaces (or on a platform without nanoColab) every task already takes uploads, so the task editor does not show the switch and turning it on is refused ("Emergency upload does not apply to this task: it has no workspace to fall back from.", `ERR_EMERGENCY_NOT_APPLICABLE`). Turning workspaces off, or moving a task to a stage without them, turns its switch off, with an audit log entry naming you and the change. A switch still on where there are no workspaces, for example after nanoColab was removed from the platform, has no effect; the task editor keeps showing it, with "This task has no workspaces now, so its students upload anyway and the switch has no effect. Turn it off.", so you can turn it off.

### Reviewing Submissions

In a submission's details, administrators and the jury see:

- a badge with how it arrived: **Upload** (uploaded in a competition without workspaces, or by staff), **Workspace** or **Emergency upload**;
- for a file submission, **Submitted files**: the time, the size of `submission.parquet`, when **Run and submit** prepared the files and the SHA-256 of both files, with **Download Parquet** and **Download notebook**. The files are named after the alias while the competition is double-blind;
- for a notebook run, **Download executed notebook** next to the submitted code: the notebook as it ran, with each cell's output, also when the run failed. It holds the student's output, so it is only downloaded, never shown in the page. Outputs that would make it larger than 5 MiB (`EXECUTED_NOTEBOOK_MAX_BYTES`) are replaced by a note, largest first;
- **Timing**: **Execution** (the sandbox run, for notebook tasks only) and **Evaluation** (the scoring). Competitors see only the execution time; neither time affects the ranking.

### Errors Students May Report

| Message | Cause |
| :--- | :--- |
| "solution.ipynb of image-classification/ is not ready to submit yet. In JupyterLab, press Run and submit: image-classification, wait for Ready, then Submit again." | Notebook tasks: nothing is in `image-classification/.submission/` yet: the student has not pressed **Run and submit**, or no run has succeeded (`ERR_WORKSPACE_NOTEBOOK_MISSING`). A file task's button reads nothing at once, so there the same situation is the `not_prepared` verdict below. |
| "Your prepared files changed or were not made by the Run and submit button. Press it again, then Submit." | Notebook tasks and uploads: the notebook's `lavbench_submission` record is missing or names another Parquet (`ERR_SUBMISSION_NOT_PREPARED`). Nothing is created and no attempt is used. |
| "This folder is not a task of your competition in this workspace." | JupyterLab's Run and submit named a folder, event or workspace LavBench does not know for that student (`ERR_WORKSPACE_TASK_UNKNOWN`), for example after a task folder was renamed. The student can submit in LavBench. |
| "The notebook has no code cells to submit." | The prepared notebook of a notebook task has no code cell (`ERR_NO_CODE_CELLS`). Nothing is created and no attempt is used. The notebook of a file submission is checked when it is scored (see the refused verdicts below). |
| "Your prepared files changed since this run. Review them again, or press Run and submit again." | A newer run was prepared after the one being submitted (`ERR_WORKSPACE_NOTEBOOK_CHANGED`). Nothing is created and no attempt is used. |
| "The workspace is not running. Open it first." | The student's workspace server is stopped (`ERR_WORKSPACE_NOT_RUNNING`); opening the workspace starts it. |
| "Refused: the file cannot be scored. ..." | The score step refused the file: wrong columns or ids (the verdict gives the counts), a column with nested values, a file too large or too complex to check, or a notebook that cannot be read or has no code cell (`failed` / `refused`, `failure_code` `invalid_file`). The submission stays in the list and uses no attempt. |
| "Refused: Run and submit has not prepared this run, or the notebook does not record preparing this file. ..." | The fetch found no valid `latest.json` in the task folder's `.submission/`, or the stored notebook's `lavbench_submission` record names another run or Parquet (`failed` / `refused`, `failure_code` `not_prepared`). It uses no attempt. |
| "Refused: the files Run and submit prepared were removed before LavBench collected them. ..." | The run's folder was gone when the fetch read it (`files_missing`). It uses no attempt; many at once point at a platform problem, and each is logged. |
| "Refused: the files Run and submit prepared changed after they were submitted. ..." | A file's size or SHA-256 differs from the commitment JupyterLab sent or `latest.json` recorded (`files_changed`). It uses no attempt. |
| "Refused: a file Run and submit prepared is larger than the limit. ..." | Over `NANOCOLAB_EXPORT_MAX_BYTES` (`file_too_large`). It uses no attempt. |
| "Already submitted: this run is your submission #... ..." | Shown with a blue **Already submitted** badge. LavBench's button names no run, so the fetch found that `latest.json` names a run LavBench already accepted, for example one JupyterLab sent first (`already_submitted`). Nothing is wrong: the earlier submission it names stands, and the message shows its status now; when that submission failed, it tells the student to run again. It uses no attempt and does not affect the queue priority. |
| "Refused: this run or this exact file was already submitted for the task. ..." | LavBench's button names no run, so the fetch found that `latest.json` names a run refused before or a Parquet already submitted (`duplicate`); the earlier submission stands. It uses no attempt and does not affect the queue priority. |
| "You already submitted this exact file for this task." | The same Parquet again, from JupyterLab's call (whose commitment names the file) or an upload (`ERR_SUBMISSION_DUPLICATE`). Only a submission that failed with a platform error or was refused can be sent again unchanged. |
| "The file exceeds the 20 MB limit." | An uploaded file, or a file JupyterLab's call commits, over `NANOCOLAB_EXPORT_MAX_BYTES` (`ERR_WORKSPACE_FILE_TOO_LARGE`). |
| "Your workspace files cannot be read right now. Please try again shortly." | The student has not opened a workspace for the task yet, or, for a notebook task, the workspace's archive is not ready; the button waits for the time the server asks, then can be pressed again. |
| "The file could not be checked because of a platform problem. Please try again shortly." | The server could not check an uploaded labels file or baseline, not because of the file (`ERR_SUBMISSION_CHECK_FAILED`); nothing is saved. If it repeats, check the backend logs. Students' files are checked when they are scored. |
| "The task's scoring script failed on this submission. This is not a problem with your submission, and it does not count toward your submission limits." | The task's custom evaluator failed (`evaluator_error`). See "When the Evaluator Fails on a Submission" in [section 5](#5-custom-evaluator-scripts-logic-and-baseline-verification). |
| "The platform could not score this submission. This is not a problem with your submission, and it does not count toward your submission limits." | An unexpected error while scoring a file that passed the check, for example in a built-in metric (`scoring_error`). It is a platform bug: the score worker's log has the traceback, and **System status** counts the run as a platform failure. |
