# Submit load test

Tooling for the deadline load test of LavBench's student submit path (burst design section 10,
master plan phase 6). It drives a throwaway LavBench stack with the three submit paths, keeps the
students' task pages open, plays nanoColab's export API, and checks the pass criteria P1-P9.

| File | What it does |
|---|---|
| `fake_nanocolab.py`, `fake.sh` | Fake nanoColab export API on the stack's network: `latest.json` and the run files by `run_id`, with Content-Length and Repr-Digest; latency, 32 export slots (503 `EXPORTS_BUSY`), a 503 window and `ARCHIVE_NOT_READY` switched at run time |
| `forward.py` | Loopback relay from each stack container's 127.0.0.1:8099 to the fake, since LavBench allows plain http to nanoColab only on a local host; `fake.sh` starts it and puts it back after a container restart |
| `shared.py` | Paths and the run files, derived from ids, so the generator's commitment and the fake's bytes always agree |
| `seed.py` | `prepare`: throwaway API key and webhook secret, `.env`; `seed`: one competition, a file task, N students, the published workspaces, the emergency upload, the deadline |
| `locustfile.py` | The students (one-click, button, upload) and their open task pages, in the deadline shape |
| `collect.py` | `sample` during the run, `report` afterwards: writes `report.md` with P1-P9 |
| `chaos.sh` | The chaos hooks of P5, plus the archive phase after the deadline |

Credentials, secrets and results stay in `~/.cache/lavbench-loadtest/` (`LOADTEST_DIR`); each run's
files are in `runs/$LOADTEST_RUN/`. Never point any of this at a stack whose data you want to keep.

## What it sends

- **Mix** (per 20 students): 12 one-click, 5 LavBench button, 3 emergency upload. Of all
  students, 10% resend the same run after a lost answer and 5% submit a second run with the same
  Parquet (refused as a duplicate). Without the emergency upload the upload students skip.
- **One-click** is the signed `POST /api/nanocolab/workspace-submissions` nanoColab's API sends:
  the nine fields, Standard Webhooks v1 headers (`webhook-id: msg_<run_id>`), no cookies, a 10 s
  limit. A 5xx, 429, 401 or timeout is resent once after `min(max(Retry-After, 5) + random(0, 5),
  10)` s; if that fails too, the student presses the button 5-15 s later, as "Prepared. Submit in
  LavBench." asks (contract 2.3.1, sections 4 and 6).
- **Button** is `POST /api/tasks/<id>/submit-workspace` with `{}` and the CSRF header, as
  `FileSubmit.jsx` sends it; the fetch then reads `latest.json`, which names the student's run 0.
- **Upload** is the multipart `POST /api/tasks/<id>/submit-file` with both files.
- **Task pages**: one per student, logged in, on `/api/challenges/<id>/environment/live`; each
  update refetches the task's environment and first submissions page about 2 s later. Every fifth
  page is a leaderboard on `/leaderboard/live`, refetching within 10 s, as the frontend does.
- **Deadline shape**: `LOADTEST_SCALE` x 2,000 submits (default 0.2: 400). 10% over the four
  minutes before the last minute, 80% in the last minute with rising density, 10% in its last
  second (40 at 0.2, 200 at full scale), all ending 10 s before the deadline.

## How each criterion is measured

| # | Measured from | Locally |
|---|---|---|
| P1 | Every submit answer (`requests-*.jsonl`): any 503, other 5xx, timeout, `ERR_SERVICE_BUSY`, `ERR_QUEUE_FULL`, `ERR_SUBMIT_LOCKED` or `EXPORTS_BUSY` fails it, and so does a refusal that is not a student reason (window, quota, duplicate, size). Counted per attempt, and separately what JupyterLab would show after its resend | Yes |
| P2 | Client-side accept latency per path, accepted answers only: one-click p95/p99, button p95, upload; "Submitted" = first send to accepted answer, resend included | LavBench's side only: the Hub and API hops of "Submitted in JupyterLab" are not in it |
| P3 | Rows of the task versus accepted submission ids; no two rows with one `(user, run_id)`; no student with the same Parquet counted twice or over the daily limit; `my-status` of the first 100 students (`--runs-left-sample`) against their counted rows | Yes |
| P4 | Final rows: none active; drain W = last finish minus last accept; per submission and fetch (received to queued) percentiles; no `received` row in samples 20 min after the last accept | Yes; the scaled drain is shorter than the full one |
| P5 | `chaos.log` plus P3 and P4 of that run (`--drain-minutes 35`); fetch retries counted in the fetch worker's log | Yes |
| P6 | `pg_stat_activity` every 5 s (connections against `max_connections`, lock waits, idle in transaction), dead tuples and autovacuum workers; Postgres log lines for lock and statement timeouts and idle-in-transaction terminations; LavBench log lines for pool timeouts | Pool wait itself is not exposed; pool timeouts (logged, or 503 `ERR_SERVICE_BUSY` after #276) stand in for it |
| P7 | `docker inspect` OOM kills and restarts, `docker stats` memory, broker `used_memory` against `maxmemory`, both breaker keys (`opened`) | Yes, at the local container limits |
| P8 | Streams that ended with `evicted`; leaderboard GET p95 between the first accept and the last finish | Yes; 2,000 pages only on GCP |
| P9 | `FILES_NOT_COLLECTED` in the admin system status | The alert needs a `received` row older than 15 min, so a 60 s outage alone never raises it; record what is seen |

Not covered: the start shape (2,000 launches), nanoColab's own breakers and export capacity
(only emulated), and JupyterLab's own timings; those need the end-to-end run against nanoColab.

## Scaled local run (400 students)

Only with the owner's go-ahead, since the demo must be stopped first. One heavy job at a time:
check `uptime` (1-minute load under about 12) and that no other stack, UI check or full test
suite runs. Hold `~/.cache/heavy-job.lock` with `flock` for the image builds only, never around
the stack or Locust, which would keep the lock for as long as they run.

```bash
cd <worktree>                                   # the repository root
PY="micromamba run -n lavbench_backend python"
micromamba run -n lavbench_backend pip install -r scripts/loadtest/requirements.txt

$PY scripts/loadtest/seed.py prepare            # secrets/ copies and .env (git-ignored)
# Add the settings under test to .env now (see "Defaults against fail-fast")
NGINX_PORT=9080 HTTPS_PORT=9443 NOTEBOOK_RUNNER=none scripts/ui_check/stack.sh up
scripts/loadtest/fake.sh up                     # FAKE_LATENCY_MS=200,1500 for slower exports
$PY scripts/loadtest/seed.py seed --students 400 --deadline-minutes 10

export LOADTEST_RUN=$(date +%m%d-%H%M)-defaults
$PY scripts/loadtest/collect.py sample &        # stop it after the drain (kill %1)
micromamba run -n lavbench_backend locust -f scripts/loadtest/locustfile.py --headless \
  --only-summary --csv "$HOME/.cache/lavbench-loadtest/runs/$LOADTEST_RUN/locust"
```

Locust starts every student and page at once (`LOADTEST_SPAWN_RATE`, default 10 a second, so
about 80 s for 800 users), waits for each submit time, and stops `LOADTEST_TAIL_SECONDS` (600)
after the deadline. Watch the drain on the admin System status page or in `samples.jsonl`; once
no row is active, stop the sampler and write the report:

```bash
kill %1
$PY scripts/loadtest/collect.py report          # runs/$LOADTEST_RUN/report.md
```

Each run needs a fresh seed (a new competition and deadline); reseed and set a new
`LOADTEST_RUN` before the next one. Afterwards: `scripts/loadtest/fake.sh down`,
`scripts/ui_check/stack.sh down`, and remove `.env` and `secrets/loadtest_*`.

## Chaos run

A separate seed and run, with `--drain-minutes 35` for the report. Trigger the hooks in the last
minute before the deadline (time them from `seed.json`'s `deadline`), one after another. P5 asks
that nothing is lost: P3 and P4 must pass; the chaos itself may cost a few retried answers.

| Hook | Expected (pass table) |
|---|---|
| `chaos.sh kill-fetch` | The killed fetch is redelivered (`acks_late`, `reject_on_worker_lost`) or re-sent by the watchdog; its row ends terminal; nothing lost or counted twice (P3, P4) |
| `chaos.sh restart-broker` | While Redis restarts, rate limits and session checks fail closed: a few 503 `ERR_SERVICE_BUSY` with Retry-After, absorbed by JupyterLab's one resend (they still count against P1, so judge this run by P3 and P4); a fetch publish lost in the restart is re-sent by the watchdog within 5 min; nothing lost or counted twice |
| `chaos.sh restart-web` | Requests in flight on the killed worker fail at nginx; a one-click attempt is resent and replayed by `run_id` (200), a button press is retried by the student; no duplicate rows (P3) |
| `chaos.sh nanocolab-503 60` | Fetches retry with backoff and Retry-After; rows wait in `received` and drain afterwards; the export breaker does not open (Retry-After answers are not counted); retries visible in the fetch log (P4, P7) |
| `chaos.sh hang-web 20` | Fail-fast (#276): one-click calls in the hang time out at nanoColab's 10 s and are resent once, then fall back to the button; LavBench never commits a submit after its 8 s budget, so a resend submits as new or replays; no lost or double rows (P3) |
| `chaos.sh archive 120` | After the deadline (workspaces stopped): `ARCHIVE_NOT_READY` with Retry-After 30 for 2 min, then files from the archive; late fetches wait and finish (P4, decision 19) |

## Defaults against fail-fast

Run the same seed size twice on fresh stacks, once at today's defaults and once with the
fail-fast settings of PR #276 (they exist only once it has merged), and compare the two
`report.md` files:

```bash
# .env additions for the fail-fast run (decision 21: pool wait 3 s, lock wait 2 s, 8 s budget)
DB_POOL_TIMEOUT_SECONDS=3
PG_LOCK_TIMEOUT_MS=2000
WORKSPACE_SUBMIT_BUDGET_SECONDS=8
```

Name the runs (`LOADTEST_RUN=...-defaults`, `...-failfast`) so the reports sit side by side.
Compare P1 (busy answers should be rare and fast, never slow 500s), P2 (p99 within 1 s) and P6
(no pool timeouts at the defaults would mean the pool is not the bottleneck at this size).

## Full run on GCP (2,000 students)

A throwaway VM sized as phase 5 (Postgres, broker, fetch and score settings in `.env`) runs the
stack with `stack.sh` and the fake with `fake.sh`; seed with `--students 2000
--deadline-minutes 20`. Run Locust from a second VM so it does not share the stack's CPUs, with
`LOADTEST_SCALE=1`, `--host` set to the stack's address, and several processes
(`--processes 4` together with `LOADTEST_PROCESSES=4`); copy `~/.cache/lavbench-loadtest/` there
first. The sampler and the report need Docker access, so they run on the stack's VM with the
Locust VM's `runs/$LOADTEST_RUN/requests-*.jsonl` copied back before the report.
