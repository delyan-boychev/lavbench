# Jury Portal Complete Guide

Welcome to the LavBench Platform Jury Portal. As a member of the competition jury, you oversee competition progress, register competitors, inspect live submission logs, check the build of each stage's Python environment, analyze custom evaluator metrics, conduct score audits, and issue final competition results.

---

## Table of Contents

1. [Jury Role and Permission Matrix](#1-jury-role-and-permission-matrix)
2. [Challenge Assignment and JuryChallenge Mapping](#2-challenge-assignment-and-jurychallenge-mapping)
3. [Competitor Onboarding and One-Time Credential Slips](#3-competitor-onboarding-and-one-time-credential-slips)
4. [Live Submission Tracking and Baseline Verification](#4-live-submission-tracking-and-baseline-verification)
5. [Platform and Task Problems](#5-platform-and-task-problems)
6. [Custom Evaluator Scoring and Leaderboard Inspection](#6-custom-evaluator-scoring-and-leaderboard-inspection)
7. [Manual Scoring and Score Justification Audit Trail](#7-manual-scoring-and-score-justification-audit-trail)
8. [Data Exports](#8-data-exports)
9. [Student Workspaces (nanoColab)](#9-student-workspaces-nanocolab)
10. [Task Evaluation Modes](#10-task-evaluation-modes)

---

## 1. Jury Role and Permission Matrix

Jury members possess specialized operational privileges to manage competitors, review submissions, and audit scores without full administrative system privileges.

### Permission Comparison Matrix

| Feature / Action | Jury Role | Administrator Role |
| :--- | :--- | :--- |
| View assigned competition submissions, code cells & execution logs | **Yes** | **Yes** |
| Register individual competitors & perform bulk CSV onboarding | **Yes** | **Yes** |
| Bulk password reset and its credentials file | **No** | **Yes** |
| Reset one account's password | Competitors of assigned competitions, before the start | Any account except their own |
| Monitor live submission progress & see **System status** | **Yes** (scoring and your competitions) | **Yes** (everything, with workers, queues and checks) |
| Inspect baseline solutions (`is_baseline`) | **Yes** | **Yes** |
| Assign manual score points (0–100) per task | **Yes** | **Yes** |
| View private scores before the results are finalised | **No** | **Yes** |
| Edit finalized scores with mandatory audit justifications | **Yes** | **Yes** |
| Finalize a stage or the whole competition (locks the ranking) | **Yes** | **No** |
| Download Scores CSV and Submissions ZIP archives | **Yes** | **Yes** |
| Create, edit, or delete competitions | **No** | **Yes** |
| Set the Python environment and compute of a competition or stage, or click **Build again** | **No** (read-only in **Workspaces**) | **Yes** |
| Upload, replace or remove a task's custom evaluator | **No** | **Yes** |
| Manage admin or jury user accounts | **No** | **Yes** |
| Trigger database backups or configure worker nodes | **No** | **Yes** |
| View student workspaces (nanoColab): status, details and the workspace list | **Yes** | **Yes** |
| Set up or publish student workspaces | **No** | **Yes** |
| Restore a student's task files in their workspace | **No** | **Yes** |
| Move a started stage's end later (**Extend** in the stage form, with a reason) | **Yes** | **Yes** |
| Move a started competition's end later | **No** | **Yes** |

---

## 2. Challenge Assignment and JuryChallenge Mapping

### Access Scoping via `JuryChallenge`

Access for jury members is strictly controlled by explicit challenge assignments:

- A jury member is linked to specific competitions via the **`JuryChallenge`** mapping database model.
- Upon logging into `/admin` or navigating competition views, jury members can only see and access competitions explicitly assigned to their account.
- Competitions not assigned to the jury member via `JuryChallenge` remain completely hidden and return HTTP 403 Forbidden if accessed directly.
- An administrator creates jury accounts and must assign at least one competition, both when creating and when editing the account.

---

## 3. Competitor Onboarding and One-Time Credential Slips

### CSV Bulk Competitor Onboarding

Jury members can register entire student cohorts or competition teams in bulk using CSV files.

#### CSV Header Format:
```text
name,surname,middle_name,birth_date,grade,school,city
```

#### Optional Header Fields:
`email` and `is_anonymous` may be included in the CSV header.

#### Example CSV Payload:
```text
name,surname,middle_name,birth_date,grade,school,city,email,is_anonymous
Alice,Smith,Ivanova,2008-05-12,11,Tech High,Sofia,alice@example.com,false
Bob,Jones,Petrov,2007-09-20,12,Math Gym,Plovdiv,,false
```

In **Competitor Registrations**, the **Manual Competitor Registration** and **Import Competitors CSV** forms show each problem (for example a missing competition or file) under its field. **Edit** on a registered competitor opens an editor in place of the list, with **Back** and **Cancel**, and **Save Changes** at the bottom; with unsaved changes, leaving asks "Discard unsaved changes?". **Registered Competitors** lists only the competitors of the selected competition; select another competition to see its competitors.

### Generating Printable Credential Slips

For on-site live competitions, an administrator generates the credential slips with a bulk
password reset (**Admin Panel** → **Competitor Registrations** → **Reset All Passwords in
Challenge**, then the competition in the dialog). The browser saves a CSV with each competitor's name, username and new password, and
the server keeps no copy. Only administrators can run it; ask an administrator when slips are needed.

### Resetting One Competitor's Password

When a competitor forgets their password before the competition starts, click **Reset PW** on
their row in **Registered Competitors** and confirm in **Reset Password**. The new password is
shown once. The button appears only where the reset is allowed:

- The account is a competitor (never an administrator or another jury member).
- The competitor belongs to a competition you are assigned to.
- That competition has not started yet; after the start, ask an administrator.

---

## 4. Live Submission Tracking and Baseline Verification

### Double-Blind Privacy Protections

The platform enforces double-blind privacy controls during active competition:

- **Private Score Access**: Jury members see `private_score` values and private metric breakdowns only once a task's scores are final: when its stage or the whole competition is **Finalized**. Until then the Leaderboard, the submission lists and the submission detail show public scores only, so private results cannot steer manual points. Admins see private scores at all times; competitors see them once the results are finalised and revealed.
- **Competitor Anonymity (`double_blind=True`)**: In a double-blind competition, what the jury sees depends on the time, so that it can never match an alias to a name:
  - **Before the start:** real names, without the alias, for example to register competitors and reset passwords.
  - **From the start until the scores are final:** only the alias (`alias_id`), with no names and no user id, in the leaderboard, the submissions, the queue, the workspace list and file names.
  - **Once the competition is Finalized** (`scores_finalized=True`): real names again.

  Admins see real names at all times.

### Live Submission Log Streaming

1. Navigate to the **Submissions** tab.
2. View real-time state changes (`Queued` → `Running` → `Evaluating` → `Completed` / `Failed`).
   A failure caused by the platform rather than the competitor's code (the submission could not be
   enqueued, no worker took it, its worker was lost, its worker cannot give the stage's machine, or the
   environment could not be prepared) also
   shows a **Platform error** badge (`failed_infra`); it never counts toward the competitor's limits.
   So does a run that the task's custom evaluator failed to score (`evaluator_error`): the competitor
   sees "The task's scoring script failed on this submission." **System status** names the task in an
   alert. Tell an administrator, who reads the cause in the server log. An unexpected error of the
   platform while scoring (`scoring_error`) also shows **Platform error** and does not count: the
   competitor sees "The platform could not score this submission."
   A file the score step could not score (wrong ids or columns, nested values, a notebook without
   code) shows only a **Refused** badge, not **Failed**, with the reason, and does not count either.
   A press of LavBench's button for a run already submitted shows a blue **Already submitted**
   badge naming the earlier submission; it does not count either.
3. Click any submission entry to show it in the submission viewer, which scrolls into view when it is below the list (on narrow screens):
   - The code cells executed in the container (**Submitted Code**).
   - The **Execution Log**: stdout and stderr streaming live from the worker sandbox while it runs, the stored log once it has finished.
   - **Timing**: **Execution**, the sandbox run of a notebook task, and **Evaluation**, the scoring of any task. Competitors see only the execution time; neither time affects the ranking.
   - A badge with how the submission arrived: **Upload** (uploaded in a competition without workspaces, or by staff), **Workspace** or **Emergency upload**.
   - For a task with a custom evaluator, under **Integrity & Execution Audit**: the SHA-256 of the evaluator that scored the run and of its environment, so scores from different evaluator versions can be told apart.

### System Status

**System status** in the sidebar shows how scoring and the workspaces of your competitions are doing, with the number of alerts next to it. It refreshes every 15 seconds while the tab is visible and says how old the data is. The jury sees a reduced view:

- the overall status and the components **Website and API**, **Scoring** and **Workspaces (nanoColab)**, each **Operational**, **Degraded performance**, **Partial outage** or **Major outage**, with the reasons;
- the scoring alerts ("The scoring worker is down", "No evaluation worker is online.", "Scoring is stuck", "Scoring is delayed", runs that failed for platform reasons) and the workspace, task, failing-evaluator and "No live evaluation worker can run the notebooks of ..." alerts of your own competitions, with **Open the submission queue** or **Open the competition** where there is something to look at;
- the **Submissions** counts: queued, running, the oldest wait, and completions, failures (refused files not included) and platform failures in the last 15 minutes;
- the **Workspaces** of your own competitions.

Workers, queues, checks and backups are for administrators; tell an administrator about an alert you cannot act on.

### File-Task Submissions

A file task scores the `submission.parquet` a student submits from the workspace, together with the `solution.ipynb` that made it. In the submission's details, **Submitted files** shows:

1. the time, the size of `submission.parquet`, when the student's **Run and submit** button prepared the files, and the SHA-256 of both files, to check that a file is the one the student sent;
2. **Download Parquet** and **Download notebook**. While the competition is double-blind, the files are named after the student's alias, for example `Quiet-Owl_image-classification_sub_<id>.parquet`.

A notebook run offers **Download executed notebook** next to the submitted code: the notebook as it ran, with each cell's output, also when the run failed. Open it in Jupyter to see what the student's code printed; the page never shows it.

### Baseline Solution Verification (`is_baseline`)

Jury members can review organizer baseline submissions:
- Baseline entries are flagged with `is_baseline=True`.
- Reviewing baseline runs enables the jury to verify that dataset paths, evaluation metric scripts, and starter baseline notebooks execute without error prior to competition launch.
- Baseline runs are queued ahead of every competitor submission, like admin and jury test runs.
- A baseline that ends with a **Platform error** (`failed_infra`) is retried automatically as a new baseline run, at most 2 times; each attempt stays in the submission list with its own logs. A baseline that fails, is killed or is cleared from the queue (or whose last retry fails) sets `ERR_BASELINE_FAILED` on the task, which blocks competitor submissions until a later baseline run completes.

---

## 5. Platform and Task Problems

During competition monitoring, jury members must quickly identify whether a failure comes from the competitor's code or from the platform.

| Diagnostic Parameter | Competitor Submission Error | Platform or Task Problem |
| :--- | :--- | :--- |
| **Failure Scope** | Isolated to a single competitor submission or notebook file. | Affects **all** notebook submissions of a stage, or **all** submissions of one task. |
| **Status Indicator** | Marked as `Failed` on the submission list view. | The stage's environment shows **Build failed**, or the task lists problem codes such as `ERR_BASELINE_FAILED` or `ERR_TASK_FILE_SYNC_FAILED` and refuses submissions with `ERR_TASK_NOT_READY`. A run that failed on the platform's side shows **Platform error**. |
| **Root Causes** | Syntax errors, unhandled Python exceptions, missing `submission.parquet`, kernel OOM, or wall-clock runtime timeouts. | The stage's Python environment could not be built, a worker could not pull the environment image or sync the task's files, or the baseline failed. |
| **Log Locations** | **Execution Log** in the submission viewer (notebook stdout/stderr output inside container). | The build message under the stage in **Workspaces**, the task's **Task Problems**, or the **Execution Log** of a **Platform error** run. |
| **Quota Impact** | The submission counts toward the competitor's limits. A notebook rejected by AST validation creates no submission and does not count. | Submissions are blocked before they are created, so nothing counts. A run that failed on the platform's side (**Platform error**, `failed_infra`) never counts either. |

### Checking a Problem Step by Step

1. **Check the environment.** Open **Workspaces** on the competition card (section 9). Until a stage's environment is **Built** and its machine is checked (not "Machine not checked yet"), its notebook tasks show "The Python environment for this task is not built yet. Please try again once it is ready." under **Task Problems** and refuse submissions; **Build failed** shows nanoColab's message, and a **Problem** chip with "nanoColab runs a different image in these workspaces than notebook runs use, so runs wait until both match again." pauses the stage's notebook runs until the nanoColab operator restores the image. Only an administrator changes an environment or clicks **Build again**.
2. **Check the task.** Open the task's **Edit Config**. **Task Problems** lists its problem codes; **`ERR_BASELINE_FAILED`** means the baseline run failed, was killed or was cleared from the queue.
3. **Read the logs.** Click the failed submission row to show it in the submission viewer and read its **Execution Log**. A **Platform error** run names the step that failed, for example "The environment image is not available".
4. **Tell an administrator.** Copy the build message, the problem code or the log line. When the environment is built again, or the task is fixed and saved, the baseline runs again, and its success clears the task's baseline problem.

---

## 6. Custom Evaluator Scoring and Leaderboard Inspection

For tasks employing custom evaluation scripts (`evaluator.py`), jury members must understand how score values are computed and presented across the platform.

### Custom Evaluator Scoring Logic

Custom evaluators run dynamic Python functions (`evaluate(predictions_df, labels_df, options)`) on the server, in an isolated process (administrator guide, section 5). Only an administrator can upload, replace or remove an evaluator.

- **Primary Metric Output**: The score value associated with `METRIC_NAME` forms the competitor's primary task score.
- **Directionality Convention**: All evaluation metrics on LavBench are normalized such that **higher values represent better performance**.
- **Secondary Metrics**: Custom scripts may compute auxiliary indicators (e.g., `raw_accuracy`, `latency_penalty`, `f1_score`, `precision`).
- **Problems and failures**: a problem of the submission that the evaluator reports reaches the competitor and counts; a failure of the evaluator itself shows as **Platform error** and does not count (see section 4).

---

### Viewing Custom Metrics on Leaderboard & Submission Views

1. **Public Leaderboard View**:
   - Displays the primary score key (`METRIC_NAME`) for each competitor's counted submission per task: the selected final one, else the best public score.
   - Columns dynamically update based on task configuration.
   - Ties: competitors with the same value share a rank, and the next rank is skipped (two at 1, then 3). Tied rows are listed alphabetically by the name you see, the alias while the competition is double-blind. Runtime and submission time never break a tie.
   - Pages: the table shows 100 rows per page, on every tab; the page buttons under it move between pages. Ranks count every competitor, so a tie can continue on the next page with the same rank. The live update reloads only the page you are on.
2. **Submission Viewer**:
   - Clicking any completed submission entry on the **Submissions** page shows it in the submission viewer, which scrolls into view.
   - The viewer shows the **Public Score** (and the **Private Score** once the scores are final), the execution log and the submitted code.

---

### Verifying Baseline Solutions (`is_baseline=True`)

Jury members should verify custom evaluator scoring using organizer baseline runs:
- Ensure the **Baseline** row on the task's leaderboard tab displays non-zero, plausible metric values. The row has no rank, never appears on the general or stage tabs, and is hidden once the results are finalized and revealed.
- Validate that secondary metric keys align with competition rules before competition launch.

---

## 7. Manual Scoring and Score Justification Audit Trail

### Assigning Manual Score Points (0–100)

For tasks incorporating subjective or qualitative evaluation (e.g., code efficiency review, architecture analysis):

1. Open the **Leaderboard** tab.
2. Locate the competitor row and task column; use the page buttons under the table to reach rows past the first 100.
3. Click the points (with a pencil icon, for example **0 pts**). The **Grading Competitor** dialog opens.
4. Enter a point value between **0 and 100**, with up to 2 decimal places (e.g. `87.5` or `12.25`). An invalid value is shown under the field.
5. Click **Save** or press Enter in the points field — the score will be weighted into the competitor's composite stage total according to task rules.

> [!NOTE]
> Manual scoring requires at least one completed submission for the corresponding task.

### Finalizing a Stage or the Competition

1. Open **Manage Competitions & Tasks**. Each competition and stage shows the badge of its window as the server reports it (for example **Grace period**, **Results pending** or **Results published**). Once the deadline and its grace period are over, a stage shows **Finalize** on its row and the competition shows **Finalize** on its card. The competition does not wait for its stages to be finalized.
2. Click **Finalize**. A dialog opens over the list (**Finalize Stage** or **Finalize Competition** with its title).
3. Choose with the switch whether competitors see the results now (for a stage: **Reveal results and points to competitors (otherwise finalization is jury-internal only)**, on by default; for the competition: **Reveal private scores and competitor identities immediately**, off by default).
4. Click **Finalize Stage** or **Finalize** to confirm, or **Cancel**.

Finalizing is possible only when all of these hold, and until then the dialog says which one is missing, with the time from which finalizing becomes possible, and **Finalize** stays disabled:

- the deadline and its grace period are over;
- no student run of the stage or competition is still waiting or running (your own test runs and baselines do not count);
- every student's final-selection window has closed: 5 minutes after the deadline and its grace period, or after that student's last run sent before it finished, whichever is later.

Finalizing stores the ranking by points at that moment as the official ranking. Changing points after finalizing, while the results are not revealed yet, stores a new official ranking; the Scores CSV reads the latest one.

The submission that counts for each student is the one they selected as final; without a selection, the one with the best public score (private scores never decide it). Only the student chooses their final submission: administrators and the jury see the selection but can never select or change it, and nobody can change it once the stage or competition is finalized.

### Post-Finalization Score Modifications & Audit Justifications

Jury members and admins can both assign and change manual points; every change is recorded in the audit log.

Once a competition transitions to the **Finalized** state (`scores_finalized=True`), leaderboard rankings lock. Once its results are revealed, points can no longer change. If a score correction is required (e.g., post-competition appeal review):

1. Clicking the points opens the same **Grading Competitor** dialog, now with a mandatory **Reason / Changelog note** field.
2. The jury member or admin must enter a textual justification reason; without it the dialog does not save and shows the message under the field.
3. Upon confirmation, the backend records an immutable log entry in the **`AuditLog`** table containing:
   - The acting jury member's or admin's user ID
   - Target Competitor & Submission ID
   - Original Score vs Updated Score
   - ISO Timestamp
   - Textual Justification Reason

---

## 8. Data Exports

Exports are available only once the results allow it:

- **Scores CSV**: Click **Scores (CSV)** in Challenge Management once the competition is **Finalized**; before that the download is refused (`ERR_SCORES_NOT_FINALIZED`). It reads the latest official ranking. Its columns are `Rank`, `Alias ID`, `Name`, `Surname`, `Username`, `Email`, `School`, `City`, `Grade`, then for each task `Points: <task>` and `Score: <task>` (the private score where one exists, else the public one), then `Total Points` and `Total Score` (the sum of the private scores).
- **Submissions ZIP**: Click **Download Submissions ZIP** once the competition (or, for a single stage, that stage) has ended or been finalised. Until the competition is finalised the notebooks are anonymised.

---

## 9. Student Workspaces (nanoColab)

When the platform is connected to nanoColab, students can work in a JupyterLab workspace per stage, or per competition when it has no stages. The jury sees the workspaces read-only; only administrators set them up and publish them. The jury can still give a stage more time with **Extend** in the stage form, see below.

- **Where:** click **Workspaces** on the competition card in **Manage Competitions & Tasks**. The view lists each stage, or the whole competition when it has no stages, opening at its top; **Back** returns to the competition card.
- **Status chip and phase line:** the same as the administrators see. The chip is **Off**, **Uploading**, **Preparing**, **Ready**, **Problem** or **Unknown**, with how old the status is ("Checked 20 seconds ago"); the line under the stage's title gives the phase, for example "Not published - opens ...", "Not published yet" (the start has passed without a publish), "Open - closes ..." or "Ended ..." (an ended stage shows no chip). For a problem the jury sees the reason without nanoColab's technical details; ask an administrator to fix it.
- **Environment:** the Python version, the machine and the GPU with the build badge (for example **Building**, **Built** or **Build failed**), and whether the stage uses the competition's environment and compute or its own.
- **Facts:** **Open** (the window, its end including the grace period), **Disk per student**, **Places** and **Task folders**; **More details** shows **Keep archives until**. The jury has no **Publish**, **Extend**, **Build again** or **Edit settings** buttons here.
- **Show student workspaces:** every registered student with **First opened** (or **Not opened**), **Last opened** and the **Latest submission**. While the competition is double-blind, students appear by alias only.

### Giving a Stage More Time

Once a stage has started, or its workspaces are published, its start and end are fixed, with or without workspaces. Its form in **Manage Competitions & Tasks** (**Edit** on the stage) greys them out with "The start and end are fixed once it starts or its workspaces are published. Use Extend to move the end later." and an **Extend** button.

1. Click **Extend**. The dialog **Move the end later** opens.
2. Choose the **New end**, in the competition's time zone, and give a **Reason** of 8 to 2000 characters. The audit log keeps it, and for published workspaces nanoColab receives it too.
3. Click **Extend**. Students keep working until the new end plus the grace period.

Extend works until the stage's end plus the grace period ("The end and its grace period have passed, so it can no longer be extended."). A stage cannot end after the competition ("Stage timeline must be within competition bounds."); only an administrator can extend the competition.

---

## 10. Task Evaluation Modes

Jury members create and edit tasks like administrators. The task editor starts with **Evaluation mode**: **Notebook** (the student's submitted cells run in the sandbox) or **File** (the student's `submission.parquet` is scored directly). The steps are in the administrator guide, section 11; in short:

- A file task needs `labels.parquet` and `baseline_submission.parquet` in **Hidden: labels, baseline submission**; a notebook task needs `labels.parquet` there and a baseline notebook in **Students get these**. A missing file shows under **Task Problems** until it is uploaded; until then the task refuses every submission, your test runs included.
- Saving sends the settings and notebooks first; the **Uploads** list at the top of the editor then removes the files marked for deletion and uploads the data files and the Hugging Face ZIP, one at a time, with progress, **Cancel** and **Retry** per row (administrator guide, "The Upload List").
- The **Environment** tab holds the task's **Hugging Face data**, one ZIP of `models/<org>/<name>` and `datasets/<org>/<name>` folders (administrator guide, section 3). The jury can upload and remove it like an administrator until the workspaces are published; **Remove** takes effect on **Save Changes**.
- The mode is locked once a competitor has submitted. So is the scoring: the metrics, the custom evaluator file, the public split percentage and `labels.parquet` are refused with "Scoring cannot change after competitors have submitted." and the editor disables them. The time limit and the import rules stay editable. Rescoring comes in a later release, so check the scoring with the baseline and in a practice competition first.
- After the workspaces are published, the folder and the public files are fixed, and only an administrator can replace hidden files. The jury sees **Reason for changing hidden files** disabled; ask an administrator for such a fix.
- Only an administrator can upload, replace or remove the custom evaluator, at any time, because it runs on the server.
- Assigned jury members can download every task file, hidden ones included, at any time.

