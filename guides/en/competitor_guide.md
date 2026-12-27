# Competitor Complete Guide

Welcome to the LavBench Platform! This guide walks you through everything you need to compete — from logging in to navigating competition stages, submitting Jupyter notebooks, monitoring real-time execution logs, and choosing your final submission.

---

## Table of Contents

1. [Getting Started and Interface Navigation](#1-getting-started-and-interface-navigation)
2. [Stages, Times and Limits](#2-stages-times-and-limits)
3. [Baseline Notebooks and Output Schema](#3-baseline-notebooks-and-output-schema)
4. [Notebook Submission Workflow and AST Rule Checks](#4-notebook-submission-workflow-and-ast-rule-checks)
5. [Submission Pipeline and Live Streaming Logs](#5-submission-pipeline-and-live-streaming-logs)
6. [Leaderboard, Double-Blind Privacy and Final Selection](#6-leaderboard-double-blind-privacy-and-final-selection)
7. [Troubleshooting and Error Matrix](#7-troubleshooting-and-error-matrix)
8. [Your Workspace (nanoColab)](#8-your-workspace-nanocolab)
9. [File Tasks: Submitting from the Workspace](#9-file-tasks-submitting-from-the-workspace)

---

## 1. Getting Started and Interface Navigation

### Logging In

1. Open the LavBench web application in your browser.
2. Enter the username and password provided by your competition organizer or jury. Both use Latin letters: if you type Cyrillic letters, a hint under the password asks you to switch the keyboard to English.
3. The eye button in the password field shows what you typed; click it again to hide it.
4. Upon authentication, you will be redirected to the main competition dashboard.

After too many failed attempts, the login is locked for a while. The page says **Too many failed login attempts.** and counts down to the exact time you can try again; the **Sign In** button stays disabled until then.

### Your Session

A login lasts 24 hours. Ten minutes before it ends, a notice under the header says when your session ends; two minutes before, the notice turns red. When it ends, LavBench opens the login page with **Your session ended; log in again.** Log out and back in before an important deadline so the session does not end in the middle of it. Your workspace and its files are not affected.

When you press **Log out** on a computer where you opened your workspace, LavBench also signs you out of the workspace, so the next person at a shared computer cannot open it. The browser then shows a workspace page that asks you to open JupyterLab from your competition page; your files are kept. On a shared computer, also close the browser when you leave.

### The Competition Bar

The bar under the header holds:

- **Competition name**: your assigned competition.
- **Navigation Tabs**:
  - **Challenge**: the stages and their times, task descriptions, data files, the starter notebook and the **Submit Solution** panel.
  - **Leaderboard**: ranks and scores, per task and per stage.
  - **Submissions**: your runs, their logs and results, and the final choice.
- **? (How this stage works)**: reopens the panel that sums up the rules of the current stage (see [section 2](#2-stages-times-and-limits)).

### The Server Clock and the Countdown

The header shows two things on every page, also on phones:

- **The server clock**: the time of day on the server, in the competition's timezone. Every deadline follows this clock, even when your computer's clock is wrong. Phones show hours and minutes; wider screens add the seconds.
- **The stage state and its countdown**:

| State | Countdown | Meaning |
| :--- | :--- | :--- |
| **Not started** | "Opens in" | Submissions open when the countdown ends. |
| **Open** | "Ends in" | You can submit. The countdown ends at the deadline. |
| **Grace period** | "Closes in" | The deadline has passed, but runs sent now are still accepted, to absorb network delays. Do not plan on it. |
| **Frozen** | none | The organisers have paused submissions. Wait for them to resume. |
| **Results pending** | none | Submissions are closed and the jury is preparing the results. |
| **Results published** | none | The jury has published the results; see the **Leaderboard**. |

The countdown always shows its units: hours and minutes ("47 h 45 min"), minutes and seconds in the last hour ("12 min 05 s"), and seconds in the last minute ("55 s"). Wide screens put the label, such as "Ends in", before it.

Screen readers announce the state when it changes, and the 10-minute and 1-minute marks before the end.

> [!WARNING]
> When the grace period ends, new submissions are rejected. A run accepted before then still runs to the end, and you can follow it and see its result like any other.

---

## 2. Stages, Times and Limits

### How This Stage Works

On your first visit to each stage, the **How this stage works** panel opens above the competition overview. In a stage with workspaces it starts with **How to submit**, four numbered steps: open your workspace, work in `<folder>/solution.ipynb` so that it saves `submission.parquet`, press the green **Run and submit** button in the notebook, which runs it and submits it (see [Run and Submit](#run-and-submit)), and, only if JupyterLab says "Prepared. Submit in LavBench", submit on the task here. It then lists the rules of the stage with the values set for it:

- when the stage opens and ends, and how long the grace period lasts;
- how many runs you have per task per day, and when the next day's runs start;
- the task's own limit over a period of hours, if it has one;
- how many of your runs can wait or run at the same time;
- where you submit from (your workspace, an upload, or both) and what you send: code cells in a notebook task, `submission.parquet` with `solution.ipynb` in a file task;
- which runs count toward your limits, which submission counts for your result, and how ties are ranked;
- when results appear.

Click **Got it** to close it. The **?** in the competition bar opens it again at any time; **Read the competitor guide** opens this section.

### Stages and Tasks

The **Challenge** page lists the competition's stages, each with its state (see [the countdown](#the-server-clock-and-the-countdown)) and its start and end in the competition's timezone. The task list shows the tasks you can open; tasks of a stage that has not started yet appear when it opens.

Clicking a task displays full details (on a narrow screen such as a phone, the page scrolls down to them):
- **Problem Description & Rules**: Target objectives, input formats, evaluation metric weighting.
- **Resource Limits**: the time limit of a run. Notebook runs use the stage's Python environment and machine, as your workspace does.
- **Security & Import Rules**: Banned modules (e.g., `os, sys, subprocess, requests`) or strict whitelisted libraries.
- **Downloadable Assets**: Training/test datasets and the starter notebook.
- **Hugging Face data**: models and datasets the organisers prepared for the task, listed with the path your notebook opens them by (see [Hugging Face Models and Datasets](#hugging-face-models-and-datasets)).

> [!NOTE]
> `labels.parquet` contains hidden ground-truth target values. It stays on the LavBench server, which scores every submission; it never reaches your code or the machines that run it.

### Runs Left

The **Submit Solution** panel shows how many runs you have left, as the server counts them:

- "2 of 5 runs left today on this task; new runs from 00:00." The daily limit is per task and resets at midnight in the competition's timezone.
- If the task also has a limit over a period of hours, a second line shows how many of its runs you have used.
- When the server would refuse a new run, a notice takes the place of these lines and the submit buttons are disabled. It says which limit is used up: the daily limit and when new runs start, the period limit and when the next run frees up, or your runs waiting or running. The panel updates on its own at that time.

What counts:

- Failed runs and runs you stopped count toward your limits.
- Runs the platform fails (shown as **Platform error**) do not count.
- Code refused by the AST rule checks (see [section 4](#4-notebook-submission-workflow-and-ast-rule-checks)) creates no run and uses nothing.
- At most 2 of your runs can wait or run at the same time, across all tasks.

---

## 3. Baseline Notebooks and Output Schema

### Baseline Notebook Usage

Each task includes a starter notebook, `solution.ipynb`, downloadable from the task assets panel (in a workspace it is already in the task folder).

- The baseline notebook provides starter code for loading test data, initializing standard baselines, and building the required output format.
- The cell generating `submission.parquet` is pre-configured with the exact required schema. **Do not modify the schema generation structure in this cell.**

### Output File Schema (`submission.parquet`)

Your submitted code must write a file named exactly **`submission.parquet`** into the current working directory.

#### Required Columns:
1. **`id`**: Integer identifiers exactly matching row order and keys of the test dataset.
2. **Prediction Column(s)**: Model predictions matching target column names specified in task details (e.g., `prediction`, `label`, class probabilities).

### Python Schema Code Examples

#### Single Target Classification / Regression:
```python
import pandas as pd

# Load test dataset
test_df = pd.read_csv("test.csv")

# Run inference with your trained model
predictions = model.predict(test_df)

# Construct submission DataFrame
submission = pd.DataFrame({
    "id": test_df["id"],
    "prediction": predictions
})

# Save to parquet (must disable index)
submission.to_parquet("submission.parquet", index=False)
```

#### Multi-Column / Probabilistic Output:
```python
# Multi-class probability predictions
prob_scores = model.predict_proba(test_df)

submission = pd.DataFrame({
    "id": test_df["id"],
    "prob_class_0": prob_scores[:, 0],
    "prob_class_1": prob_scores[:, 1],
    "prob_class_2": prob_scores[:, 2]
})

submission.to_parquet("submission.parquet", index=False)
```

---

## 4. Notebook Submission Workflow and AST Rule Checks

### Step-by-Step Submission Process

The **Submit Solution** panel sits right under the **Workspace** card, above the task description. It offers what the stage allows: in a workspace competition, the workspace button; otherwise, the upload. When the organisers allow an emergency upload during a workspace outage, both appear, with a notice above the upload.

**From your workspace** (see [section 8](#8-your-workspace-nanocolab)):

1. In JupyterLab, press the green **Run and submit: <folder>** button in `solution.ipynb` (see [Run and Submit](#run-and-submit)). When JupyterLab says "Submitted (N runs left today)", you are done: the run appears on the **Submissions** page.
2. Only if JupyterLab says "Prepared. Submit in LavBench": on the task page, click **Review solution.ipynb from your workspace**. The prepared notebook appears read-only, with the time it was prepared ("Prepared 14:05 by Run and submit"): its code cells and their saved outputs, collapsed; click a cell to open it.
3. Click **Submit this notebook for Evaluation**. Every code cell is sent; markdown cells never are. To leave a cell out, change the notebook and press **Run and submit** again.

If you press **Run and submit** again after reviewing the notebook, the submit is refused with "Your prepared files changed since this run. Review them again, or press Run and submit again." Click **Load solution.ipynb again**, check it and submit again. A run is counted once, whichever place you submit it from: submitting it again in LavBench says "This run was already submitted, so no run was used."

**By upload**:

1. Download the task's data and `solution.ipynb`, and develop your solution in your own Jupyter environment.
2. In the **Submit Solution** panel, click **Upload Jupyter Notebook (.ipynb)** (or drag the file onto it) and select your `.ipynb` file (max 16 MB, including saved outputs such as plots).
3. Every code cell is selected. **Select all code** and **Clear** change the whole selection; untick the cells you do not want to send.
4. Click **Submit N cells for Evaluation**.

After a submit, the **Submissions** page opens on your new run and shows its place in the queue (see [section 5](#5-submission-pipeline-and-live-streaming-logs)). A refusal shows in red under the cell picker, next to the button, with a countdown when you have to wait before trying again.

```
[ Load or upload .ipynb ] ➔ [ Review code cells ] ➔ [ AST rule checks ] ➔ [ Queue ]
```

### How Your Notebook Runs

The run works like your workspace after **Restart Kernel and Run All Cells**:

- The ticked cells run in order, in one fresh Python kernel, as in JupyterLab: variables carry over from cell to cell, and magics such as `%time` and shell commands such as `!ls` work unless the task bans them.
- Only those cells are graded. The rest of your workspace folder does not come along: a helper file such as `utils.py`, a file you downloaded or a data file you edited is not there. Put every piece of code the solution needs in the cells you send.
- The notebook runs in its task folder, `/workspace/<folder>/`, next to fresh copies of the task's public files, so `pd.read_csv("train.csv")` works as in the workspace. Use the file names as they are, without a folder such as `data/`. In your workspace, `/competition/<folder>/` is only a read-only view of `/workspace/<folder>/`, so it shows your own changes too; the run always starts from fresh copies of the task's files.
- Write `submission.parquet` in the task folder: `submission.to_parquet("submission.parquet", index=False)`.
- There is no internet and nobody to type: `input()` raises an error.
- The time limit shown under **Resource Limits** on the task page covers the whole run; cells have no limit of their own.
- Thread settings such as `OMP_NUM_THREADS` match the CPU cores of the stage, so libraries do not start more threads than the run has cores.
- Only the packages of the stage's environment are there: `pip install` cannot download anything, and packages in `~/.local` are ignored.

### AST Rule Checks

Before your code is queued, the server checks it against the task's rules by reading its syntax tree (AST); nothing runs yet:

- **IPython magics**: shell commands and magics (`!ls`, `%matplotlib inline`, `%timeit`) run as in JupyterLab, unless the task bans them; then the code is refused. `!pip install` cannot work, because the run has no internet.
- **Rules**: the code must parse, must not import banned modules or call forbidden functions or attributes, and in a task with a list of allowed libraries may import only those.

A refusal names the rule, for example "Your code breaks a rule of this task: Importing requests is not on the task's list of allowed libraries."

> [!IMPORTANT]
> **No run is used**: code refused by the AST rule checks creates no submission and does not count toward your limits. A run that fails because of the platform (shown as **Platform error**) does not count either.

---

## 5. Submission Pipeline and Live Streaming Logs

### Submission Status Lifecycle

Track your submission progress on the **Submissions** tab:

```
┌──────────┐     ┌──────────┐     ┌────────────┐     ┌───────────┐
│  Queued  │ ──► │  Running │ ──► │ Evaluating │ ──► │ Completed │
└──────────┘     └──────────┘     └────────────┘     └───────────┘
                                                           │
                                                           ▼
                                                     ┌───────────┐
                                                     │  Failed   │
                                                     └───────────┘
```

| Status | Meaning |
| :--- | :--- |
| **Received** | File tasks submitted from the workspace: LavBench has your submission and is collecting its files from your workspace ("Received. LavBench is collecting your files from the workspace; scoring starts once they arrive."). The time you pressed the button counts, so a submission received before the deadline is scored even if its files arrive later. |
| **Queued** | Waiting for its turn: a notebook for a free evaluation worker, a file for scoring. The list and the viewer show your place: "About N runs ahead of you" or "Next in the queue". A submission sent before the deadline is scored even if its turn comes after the deadline. |
| **Running** | Code executing inside the isolated Docker sandbox environment. |
| **Evaluating** | `submission.parquet` generated; server evaluating public & private metrics against ground-truth labels. |
| **Completed** | Pipeline finished successfully; public score calculated and displayed. |
| **Failed** | The run failed. The viewer shows a one-line verdict above the log (see below). |
| **Stopped** | You or an organiser stopped the run with **Stop run**. It counts toward your limits, unless it was still **Received**: a submission stopped before its files were collected does not count. |
| **Refused** | Your file could not be scored, for example wrong ids or columns, or a notebook without code. The verdict says why. It shows only the **Refused** badge, not **Failed**, and does not count toward your submission limits; fix the file and submit again. |
| **Already submitted** | You pressed **Submit from workspace** for a run LavBench had already received. The message names that submission and its status; this entry does not count toward your limits. |
| **Platform error** | The platform could not run or score the submission (for example, no worker took it, the environment could not be prepared, the task's scoring script failed, or the platform could not score it). It is shown as failed but does not count toward your submission limits; submit again. |

### Why a Run Failed

A failed run shows one line that says why:

| Verdict | What to do |
| :--- | :--- |
| Time limit exceeded | Make the code faster, for example with smaller batches or a lighter model. |
| Memory limit exceeded | The log names the cell that was running. Free intermediate data, or process the test data in smaller batches. |
| Your code raised an error | The log names the cell and line, for example "Error in cell 3 of 5 (line 2): ...". Fix it, then check with **Restart Kernel and Run All Cells**. |
| Your code did not write submission.parquet | Save `submission.parquet` in the task folder at the end of the selected cells. |
| The output file does not have the expected format | Compare its columns and ids with the task description. |
| A required metric could not be computed | Check the prediction columns the task asks for. |
| Refused: the file cannot be scored | The verdict says what is wrong, for example how many ids are missing or unexpected, a column with nested values, or a notebook without code cells. Fix the file and submit again; a refused file does not count. |
| Refused: Run and submit has not prepared this run, or the notebook does not record preparing this file | Press **Run and submit** again, then submit. A refused file does not count. |
| Refused: the files Run and submit prepared were removed before LavBench collected them | Press **Run and submit** again, then submit. Leave the `.submission` folder alone until the submission is **Queued**. |
| Refused: the files Run and submit prepared changed after they were submitted | As above. |
| Refused: a file Run and submit prepared is larger than the limit | Write a smaller file, for example without extra columns. |
| Already submitted: this run is your submission #... (status) | Shown with a blue **Already submitted** badge. You pressed **Submit from workspace** for a run LavBench had already received, for example from JupyterLab. Nothing more is needed: the earlier submission it names is the one that is scored, and this entry does not count. |
| Already submitted: this run is your submission #..., which failed | The same, but the earlier submission of this run failed. Press **Run and submit** again to send a new run. This entry does not count. |
| Refused: this run or this exact file was already submitted for the task | Your earlier submission of this run, or of the same file, is in the list. Change your solution and press **Run and submit** again to send a new one. |

When the task's scoring script finds a problem in your file, the log below gives its message. A platform failure has its own notice and does not count. If the task's own scoring script failed, the notice says so: "The task's scoring script failed on this submission. This is not a problem with your submission, and it does not count toward your submission limits." Tell an organiser. If the platform itself could not score the file, the notice says "The platform could not score this submission." and the run does not count either. If the worker that took the run cannot give it the stage's machine, the notice says "The worker that took this submission cannot give it the stage's memory, CPU cores or GPU. This is not a problem with your submission, and it does not count toward your submission limits." Submit again later, and tell an organiser if it repeats.

### Stopping a Run

While your run waits or runs, **Stop run** in the viewer ends it. A stopped run still counts toward your limits, except one still **Received**, whose files were never collected.

### Live Streaming Logs

Click any submission to show it in the submission viewer, with its log. The page scrolls to the viewer when it is out of view (on narrow screens it is below the list):
- While the submission is running, the output of each cell streams live under a line such as `--- Cell 2 of 5 ---`: prints, warnings, results and errors. A picture or other rich output shows as a placeholder such as `[image/png output]`. A cell that prints more than 2,000 lines is cut in the log.
- A finished submission shows its stored log.
- The Submissions list refreshes by itself every 15 to 30 seconds while one of your submissions is queued or running; the open submission's status updates as soon as its run ends.
- You can have at most 2 submissions queued or running at once, across all tasks. Submit the next one when one of them finishes. **Runs left** in the **Submit Solution** panel updates as your runs start and end.
- Students who have sent fewer submissions today to a task are scored first, so your first tries of the day wait less than later ones. Refused files count here too, although they do not count toward your limits.
- Your submissions, their logs and their results stay viewable until the competition is finalised, including submissions sent during the grace period.

---

## 6. Leaderboard, Double-Blind Privacy and Final Selection

### Pseudonyms & Double-Blind Privacy

- During active competitions, competitors appear on leaderboards under auto-generated pseudonyms (e.g., `Quantum-Falcon-402`).
- Real competitor names and institutional affiliations remain hidden from peer competitors to maintain double-blind fairness.
- Real identities are revealed on public leaderboards only after official competition **Finalization**, and only as name and surname. The leaderboard never shares other competitors' email, username, school, city, grade or other profile details.

### Public vs Private Scores

- **Public Score**: Calculated on a subset split of test labels (`public_eval_percentage`). Visible on the live leaderboard during the competition.
- **Private Score**: Calculated on the remaining hidden test split. It stays hidden until the results are finalised and revealed. After finalisation, the leaderboard ranks competitors by the points the jury awards for each task.

### Pages and Your Row

The leaderboard shows 100 rows per page; the page buttons under the table move between pages, and every tab (general, stages and tasks) has its own pages. Ranks count every competitor, so rank 451 on page 5 is your place among everyone.

Your own row shows your name to you, with "Others see you as" and your pseudonym under it: that is how the other competitors see you until the results are published. When your row is on another page, it is pinned at the top of the table with your rank on that tab:

1. Read **Your row is on page N** above the table.
2. Click **Jump to my row**. The table opens that page and scrolls to your row.

### Choosing Your Final Submission

Without a choice, your best public score counts. When you have **two or more scored runs** on a task, you can choose which one counts instead:

1. Open the **Submissions** tab.
2. Click the completed run you want, to show it in the submission viewer.
3. Turn on **Select as final submission (enforces anti-overfitting rules).**
4. The viewer shows **FINAL SELECTION** and the list marks the run with a star and **Final**.

With a single scored run there is nothing to choose, and the switch does not appear. A run sent after the deadline and its grace period cannot be chosen.

> [!IMPORTANT]
> **Which submission counts**: only completed runs sent before the deadline and its grace period
> count. A chosen run always counts. Without a choice, the run with the best public score counts,
> before and after the private results are revealed (private scores never decide it); equal
> public scores go to the faster run, then to the earlier one. You can change the choice until a
> few minutes after the deadline and its grace period, or after your last run sent before it
> finished, whichever is later, so you always see that run's result first. **How this stage
> works** says how many minutes and when the grace period ends; the **Submissions** page shows
> the time left and the run that counts now.

### Ties

Competitors with equal scores (or, after finalisation, equal points) share a rank, for example 1, 1, 3, and are listed alphabetically. Execution runtime matters only when the platform picks which of your own runs counts (see above).

Competitors without a scored submission have no rank; after finalisation, a competitor with jury
points is ranked. Each task's tab also shows a **Baseline** row with the score of the organisers'
baseline notebook. It has no rank and sits where its score falls, so the best competitor is always
#1. It does not appear on the general or stage tabs and is hidden once the results are finalised
and revealed.

### Results Pending and Published

When a stage closes, its state turns to **Results pending** while the jury checks the runs and awards points. The leaderboard keeps showing public scores. When the jury publishes the results, the state turns to **Results published** and the leaderboard shows the final ranks.

---

## 7. Troubleshooting and Error Matrix

| Error Message / Code | Root Cause | Solution & Troubleshooting |
| :--- | :--- | :--- |
| "The run ended without writing submission.parquet in `<folder>/`." | All cells ran, but none wrote `submission.parquet` in the task folder. | Ensure `submission.to_parquet("submission.parquet", index=False)` executes at the end of your selected cells. |
| `FileNotFoundError` with "Hint: the run sees only solution.ipynb and the task files in ..." | The notebook opened a path that is not in the run, for example `data/train.csv` or a file you made by hand in the workspace. | Open the task files by their names, as the hint lists them, and create any other file in an earlier cell. |
| `Submission schema validation failed` | Output file exists but has incorrect columns, missing `id` column, or bad dtypes. | Compare your output DataFrame schema against task description specifications and baseline starter code. |
| `TIMEOUT EXPIRED` | Wall-clock execution exceeded task time limit. | Optimize inference code, reduce batch overhead, or switch to lighter pre-trained backbone models. |
| "The run ran out of memory (limit N MiB): the system stopped the kernel while cell X of Y ran." | The run used more memory than the stage's compute allows. | Free intermediate tensors, invoke `gc.collect()`, or process test data in smaller batches. |
| "Your code breaks a rule of this task: ..." (banned import, forbidden call or attribute, library not allowed) | The AST rule checks refused the code. No submission is created. | Remove what the message names. Use the libraries the task allows. |
| `ImportError: No module named 'X'` | The library is not in the stage's Python environment. | Use the libraries your workspace has: runs use the same environment. Installing packages in a run is impossible (`--network none`); ask the organisers if a library is missing. |
| "This task is not ready for submissions yet. The organisers are preparing it; check back later." | The organisers are still preparing the task, for example its Python environment is still being built. Nothing is created, and no run is used. | Try again later. |
| "Your code breaks a rule of this task: The code has a syntax error ..." | Selected cells contain invalid Python. No submission is created. | Run the notebook cleanly before submitting. |
| "You have used all N runs for this task today. You can submit again from DATE, HH:MM (timezone)." / "... of this task's period ..." | The daily limit of the task, or its limit over a period of hours, is used up. | Wait until the date and time the message gives, in the competition's timezone. |
| `ERR_TASK_NOT_READY` | The organisers' setup for this task has a recorded problem (for example, its reference solution failed). | Wait; the organisers fix the task and submissions open again. |
| `ERR_TOO_MANY_ACTIVE_RUNS` | You already have 2 submissions waiting or running. No submission is created and nothing counts toward your limits. | Submit again when one of them finishes. |
| "Your prepared files changed since this run. Review them again, or press Run and submit again." | You pressed **Run and submit** again after reviewing the notebook. Nothing is submitted. | Click **Load solution.ipynb again**, check the cells, submit again. |
| `ERR_QUEUE_FULL` | Too many evaluations are waiting. | Try again in a few minutes. |
| `ERR_SERVICE_BUSY` | The server is busy for a moment. Nothing is created. | Try again in a few seconds. |
| `ERR_STAGE_DEADLINE_PASSED` / `ERR_COMPETITION_ENDED` | The deadline and its grace period are over. | Submissions are closed for this stage or competition. The **Submit Solution** panel says so before you try. |
| **Platform error** (failed) | The platform could not run or score the submission. | Submit again; it did not count toward your limits. |
| "The workspace is being prepared. Please try again shortly." | Your workspace is still starting. | Wait until **Open workspace** is available again, then click it. |
| "The workspace is not running. Open it first." | LavBench reads your files from your running workspace, and it is stopped. | Click **Open workspace**, wait until JupyterLab opens, then submit again. |
| "Your prepared files changed or were not made by the Run and submit button. Press it again, then Submit." | The files in `<folder>/.submission/` do not come from the same **Run and submit**, for example because they were edited by hand. Nothing is created and no run is used. | Press **Run and submit** in JupyterLab, wait for **Ready**, then submit again. |
| "The workspaces have no free places left." | Every workspace place is taken. | Tell an organiser. |
| "The workspace service is unavailable. Please try again shortly." | nanoColab did not answer. | Try again in a minute; tell an organiser if it keeps failing. |

---

## 8. Your Workspace (nanoColab)

When the organisers give your stage a workspace, the task page shows a **Workspace** card above the task description. It is a JupyterLab in your browser that already holds the task files. If you see no card, the stage has no workspace.

### The Card

The card shows one status and one line under it; it updates by itself:

| Status | Line | Meaning |
| :--- | :--- | :--- |
| **Not open yet** | "Opens ..." | The workspace opens at that time. Without a time, the organisers have not opened it yet; check again later. |
| **Preparing** | "Starting your workspace" | Your workspace is being prepared. |
| **Ready** | "Files in `image-classification/` · Workspace closes at ..." | Click **Open workspace**. The workspace closes at that time, which includes the grace period. |
| **Unknown** | "Status unavailable. You can still try to open it." | You can still click **Open workspace**. |
| **Closed** | "Workspace closed at ..." | The stage and its grace period are over, or the stage's results are final. |

When the organisers pause submissions (the stage shows **Frozen**), the card adds "Submissions paused". Your workspace stays open: keep working, and submit once they resume.

The countdown in the navbar shows how long the stage stays open.

### Opening the Workspace

1. Click **Open workspace** (the arrow icon means it opens in a new tab). JupyterLab opens in a new tab. If your browser blocks the tab, the card asks you to allow pop-ups for this site; allow them and click **Open workspace** again.
2. The first start takes about a minute on the progress page. Later openings are quicker and bring back your files as you left them.
3. Keep LavBench open in its own tab. Click **Open workspace** again whenever you closed the JupyterLab tab.

### Your Files

- The workspace root holds one folder per task. The card names the folder of the task you are viewing, for example `image-classification/`.
- Each folder holds the task's public files and `solution.ipynb`, the starter notebook. Work in that folder and keep relative paths, so your notebook finds its data. A submission runs in the same folder layout (see [How Your Notebook Runs](#how-your-notebook-runs)).
- JupyterLab saves your notebook automatically every few minutes; save it yourself (**Ctrl+S**) before the end.

### Restoring the Task Files

If you changed or deleted a task file by mistake, you can bring back the originals:

1. On the task page, click **Restore task files** on the **Workspace** card. The button appears after you have opened the workspace once, while it is open.
2. The dialog **Restore this task's files?** explains what happens; it starts on **Cancel**. Click **Restore files** to confirm.
3. All of this task's original files, in every subfolder, are written back into the task folder: your versions of them are replaced and files you deleted come back. Files you added yourself stay, and so do your prepared submissions in `.submission/`.
4. Your workspace keeps running. The card says "Restoring the task files..." for about a minute. Then reload any notebook you have open in JupyterLab, because saving the open copy would replace the restored file.

Restoring cannot be undone: copy any of your own changes you want to keep into a new file first. Only one restore or restart runs at a time; if one is already running, try again when it ends.

### Hugging Face Models and Datasets

Some tasks come with Hugging Face models or datasets. The task page then shows **Hugging Face data** with one line per folder, for example `../models/demo-org/tiny-model`.

- In the workspace, these folders sit at the root next to the task folders: `models/<org>/<name>/` and `datasets/<org>/<name>/`.
- Open them by the path shown, relative to your task folder, for example `AutoModel.from_pretrained("../models/demo-org/tiny-model")` or `load_dataset("../datasets/demo-org/tiny-data")`. The same relative path works when your notebook runs for scoring, so do not use absolute paths.
- Do not change the files in these folders: they are read-only when your notebook runs for scoring. Save anything you produce in your task folder; caches that `datasets` writes for itself, for example after `map`, are fine.
- Everything works offline: there is no internet, so nothing can be downloaded from the Hugging Face Hub. Load only the folders listed for the task.

### Run and Submit

LavBench never reads the notebook you are editing. It reads the copy that the green **Run and submit: <folder>** button in JupyterLab prepares, so what you submit is always a notebook that ran from top to bottom:

1. Open `<folder>/solution.ipynb` and press **Run and submit: <folder>**.
2. The button saves the notebook, restarts the kernel and runs every cell from the top, as the graded run does.
3. If every cell succeeds and the notebook wrote `submission.parquet` in this run, the button copies `solution.ipynb` and `submission.parquet` into the hidden folder `<folder>/.submission/` and submits them to LavBench. JupyterLab shows "Submitted (N runs left today)", or LavBench's reason for a refusal; your score appears in LavBench.
4. If JupyterLab says "Prepared. Submit in LavBench", it could not reach LavBench: submit on the task page in LavBench as below. The same run never counts twice.

A run that fails, that you stop or that loses its kernel changes nothing: the files of the last successful run stay in `.submission/`. JupyterLab does not show `.submission/` and cannot open, change or delete it. Do not change it from the terminal or from code either: LavBench checks that its notebook and its Parquet come from the same run and otherwise refuses them, without using a run.

How you submit depends on the task:

- **Notebook task** (the task page shows **Review solution.ipynb from your workspace**): if JupyterLab says "Prepared. Submit in LavBench", click that button on the task page, check the prepared notebook and click **Submit this notebook for Evaluation**, as in [section 4](#4-notebook-submission-workflow-and-ast-rule-checks). An upload appears only while the organisers allow an emergency upload.
- **File task** (the task page shows **Submit from workspace**): see [section 9](#9-file-tasks-submitting-from-the-workspace).

---

## 9. File Tasks: Submitting from the Workspace

In a file task your notebook runs in your workspace, not on LavBench. You submit the file it writes, `submission.parquet`, together with the notebook that made it, `solution.ipynb`. LavBench takes both from the copy that **Run and submit** prepared in the task's folder, for example `image-classification/.submission/` (see [Run and Submit](#run-and-submit)).

### Step by Step

1. On the task page, click **Open workspace** on the **Workspace** card.
2. In JupyterLab, open `solution.ipynb` in the task folder and write your solution so that it saves `submission.parquet` next to the notebook. Then press **Run and submit: <folder>**. When JupyterLab says "Submitted (N runs left today)", go to step 4.
3. Only if JupyterLab says "Prepared. Submit in LavBench": back on the LavBench tab, click **Submit from workspace** under **Submit Solution**. LavBench takes the files of your newest **Run and submit** at the moment it collects them, so do not press **Run and submit** again until the submission shows **Queued**.
4. The **Submissions** page opens on your new submission. It is **Received** at once, and the moment you submitted is what counts for the deadline. LavBench then collects both files from your workspace, usually within seconds, and the status moves to **Queued** and on to **Completed** with a score. **Submitted files** is your receipt: the time, the size of `submission.parquet` and when **Run and submit** prepared the files. Below it, **Submitted Code** lists the prepared notebook's code cells; open a cell to see its saved output.

Only `submission.parquet` is scored. LavBench also keeps your whole `solution.ipynb` and its code cells with it, so the jury can read the code that made your file and run it again. Keep that code in `solution.ipynb`: a notebook without code cells is refused.

### Competitions Without Workspaces

When a competition has no workspaces, the task page has no **Submit from workspace** button: you submit a file task by uploading both files.

1. Run your notebook so that it saves `submission.parquet`.
2. Under **Submit Solution**, choose your `submission.parquet` and your `solution.ipynb` in the two upload areas (or drag them there).
3. Click **Upload and submit**. The same checks and limits apply as from a workspace, and the **Submissions** page opens on your new submission.

### When Submit Does Not Work

Pressing **Submit from workspace** does not wait for your files, so it is refused at once only by the competition's rules, for example when the task is closed or you have no submissions left today; the reason appears next to the button, and nothing is submitted. A problem with the files themselves shows later as a **Refused** verdict on the submission (see [Why a Run Failed](#why-a-run-failed)); it does not count.

| Message | What to do |
| :--- | :--- |
| "Your workspace files cannot be read right now. Please try again shortly." | You have not opened your workspace for this task yet. Click **Open workspace**, press **Run and submit** there, then submit. |
| "You already submitted this exact file for this task." | JupyterLab shows it when the file of a new run is the same as one you already submitted. Change your solution first; the same file is not scored twice. |

### Emergency Upload During an Outage

If the workspaces are down, the organisers can allow an emergency upload for the task. In a notebook task, the notebook upload then appears under the workspace button with a notice (see [section 4](#4-notebook-submission-workflow-and-ast-rule-checks)). In a file task, a notice appears under **Submit from workspace**:

1. Choose your `submission.parquet` and your `solution.ipynb` in the two upload areas (or drag them there).
2. Click **Upload and submit**. The same checks and limits apply, and the **Submissions** page opens as above.

