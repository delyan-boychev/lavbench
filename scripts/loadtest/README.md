# Submit load test

Tooling for the load tests of LavBench's student paths (burst design sections 6 and 10, master
plan phase 6). It drives a throwaway LavBench stack in one of two phases, set by
`LOADTEST_PHASE` when seeding: the **deadline** (the three submit paths, the students' open task
pages, nanoColab's export API; pass criteria P1-P9) or the **start** (logins and workspace
launches; S1-S5).

| File | What it does |
|---|---|
| `fake_nanocolab.py`, `fake.sh` | Fake nanoColab API on the stack's network: exports (`latest.json` and the run files by `run_id`, with Content-Length and Repr-Digest, 32 export slots with 503 `EXPORTS_BUSY`), and the workspace create, launch and list calls of a launch; latency, a busy share of workspace calls, a 503 window and `ARCHIVE_NOT_READY` switched at run time |
| `forward.py` | Loopback relay from each stack container's 127.0.0.1:8099 to the fake, since LavBench allows plain http to nanoColab only on a local host; `fake.sh` starts it and puts it back after a container restart |
| `shared.py` | Paths and the run files, derived from ids, so the generator's commitment and the fake's bytes always agree |
| `seed.py` | `prepare`: throwaway API key and webhook secret, `.env`; `seed`: one competition, a file task, N students, the published environment (with the students' workspaces at the deadline, none at the start), the emergency upload, the deadline or the start |
| `locustfile.py` | The students and their open task pages: at the deadline one-click, button and upload submits; at the start logins and launches. Writes its share of the plan to `plan-<process>.json` |
| `collect.py` | `sample` during the run, `report` afterwards: writes `report.md` with the criteria and a timeline |
| `chaos.sh` | The chaos hooks of P5, plus the archive phase after the deadline |

Credentials, secrets and results stay in `~/.cache/lavbench-loadtest/` (`LOADTEST_DIR`, kept at
mode 0700 with its `runs/` folders); each run's files are in `runs/$LOADTEST_RUN/`. The Postgres and
broker URLs are never written there: they live only in the environment of the shell that runs
`collect.py`. Never point any of this at a stack whose data you want to keep.

## What it sends at the deadline

- **Mix** (per 20 students): 12 one-click, 5 LavBench button, 3 emergency upload. Of all
  students, 10% resend the same run after a lost answer and 5% submit a second run with the same
  Parquet (refused as a duplicate). Without the emergency upload the upload students skip.
- **One-click** is the signed `POST /api/nanocolab/workspace-submissions` nanoColab's API sends:
  the nine fields, Standard Webhooks v1 headers (`webhook-id: msg_<run_id>`), no cookies, a 10 s
  limit. A 5xx, 429, 401 or timeout is resent once, at random 5 to 10 s later (not before its
  Retry-After; none after one above 10 s), as the submit add-on does; if that fails too, the
  student presses the button 5-15 s later, as "Prepared. Submit in LavBench." asks (contract
  2.3.1, sections 4 and 6).
- **Button** is `POST /api/tasks/<id>/submit-workspace` with `{}` and the CSRF header, as
  `FileSubmit.jsx` sends it; the fetch then reads `latest.json`, which names the student's run 0.
- **Upload** is the multipart `POST /api/tasks/<id>/submit-file` with both files.
- **Pressing again**: after a 5xx, 429 or no answer, a button or upload student presses again
  once the page allows it (Retry-After, when sent) plus 2-6 s to notice, at most three presses in
  all. Each further press is logged as `<kind>_retry` (`button_retry`, `upload_retry`,
  `oneclick_fallback_button_retry`). An accepted press then refetches My submissions' first page
  and `my-status`, as `useSubmitted` does.
- **Task pages**: one per student, logged in, on `/api/challenges/<id>/environment/live`; each
  update refetches the task's environment and first submissions page about 2 s later. Every fifth
  page is a leaderboard on `/leaderboard/live`, refetching within 10 s, as the frontend does.
- **Stream reconnects**, as `useSSE` and `useSSEInvalidation`: a stream that drops after it was
  open is opened again after the server's `retry` (5 s, plus or minus 30%) and refetched once
  open; a refused one (any non-200, such as the stream cap) backs off 1 s doubling to 30 s for 8
  tries, then waits 60 s; while not connected the page polls its queries every 15 s. An evicted
  stream is not reopened; that page polls until the end.
- **Deadline shape**: `LOADTEST_SCALE` x 2,000 submits (default 0.2: 400). 10% over the four
  minutes before the last minute, 80% in the last minute with rising density, 10% in its last
  second (40 at 0.2, 200 at full scale), all ending 10 s before the deadline. The first submits
  are due 310 s before the deadline, so every user must be spawned by then.
- **Pessimistic on connections**: each student's page and submit are separate Locust users with
  their own login and HTTP session, and nothing caps a browser's requests in flight (six
  connections per host in HTTP/1.1), so the stack sees at least as many connections and requests
  as real browsers would make.

## What it sends at the start

`LOADTEST_SCALE` x 2,000 students (default 0.2: 400), each at a random moment of the first
minute after the start:

1. **Login** as the frontend does it (CSRF token, `POST /api/auth/login`), pressed again like a
   button after a busy or failed answer.
2. **Landing**: `GET /api/auth/me`, `/api/challenges`, `/api/challenges/<id>/my-status` and
   `/api/status`, then the task page's `/api/tasks/<id>/environment` and first submissions page.
3. **Open workspace** 2-20 s later: `POST /api/tasks/<id>/environment/launch`, as
   `WorkspaceCard.jsx` sends it, pressed again after a busy or failed answer. LavBench calls
   nanoColab twice for it (`PUT /v1/events/<event>/workspaces/<user>`, then
   `POST /v1/workspaces/<id>/launch`); the environment GET reads the event's workspace list
   (`GET /v1/events/<event>/workspaces`) at most every 15 s. The browser's POST of the launch
   token to the Hub is nanoColab's side and not sent.
4. **Task page** kept open on the live stream, as at the deadline, until `LOADTEST_TAIL_SECONDS`
   after the start.

The fake answers the three workspace calls after its latency (`FAKE_LATENCY_MS`, default 20-80
ms) and answers a share of them (`FAKE_BUSY_RATE`, default 0) with 503 `SERVICE_UNAVAILABLE` and
Retry-After 2 at once, as nanoColab does at its call limit. Both change at run time through
`POST /_control` (`{"latency_ms": [200, 1500]}`, `{"busy_rate": 0.05}`).

## How each criterion is measured

| # | Measured from | Locally |
|---|---|---|
| P1 | Every submit answer (`requests-*.jsonl`): any 503, other 5xx, timeout, `ERR_SERVICE_BUSY`, `ERR_QUEUE_FULL`, `ERR_SUBMIT_LOCKED` or `EXPORTS_BUSY` fails it, and so does a refusal that is not a student reason (window, quota, duplicate, size). Counted per attempt, and separately what JupyterLab would show after its resend | Yes |
| P2 | Client-side accept latency per path, accepted answers only, retries included: one-click p95/p99 of first accepts (202; replays answer 200 from the stored row and are left out), button p95, upload; "Submitted" = first send to accepted answer, resend included | LavBench's side only: the Hub and API hops of "Submitted in JupyterLab" are not in it |
| P3 | Rows of the task versus accepted submission ids; no two rows with one `(user, run_id)`; no student with the same Parquet counted twice or over the daily limit; `my-status` of the first 100 students (`--runs-left-sample`) against their counted rows | Yes |
| P4 | Final rows: none active; drain W = last finish minus last accept; per submission and fetch (received to queued) percentiles; no `received` row in samples 20 min after the last accept | Yes; the scaled drain is shorter than the full one |
| P5 | `chaos.log` plus P3 and P4 of that run (`--drain-minutes 35`); fetch retries counted in the fetch worker's log | Yes |
| P6 | `pg_stat_activity` every 5 s: connections under 80% of `max_connections` and no sample refused with "too many clients"; no lock timeout or idle-in-transaction termination in the Postgres log; no `Database busy on <method> <path>: <reason>` line (pool, lock or statement timeout, each a 503) in the web log and no `QueuePool limit` in the fetch and score logs. Lock waits and idle-in-transaction sessions over 20% of the connections are flagged, not judged; statement timeouts in the Postgres log, dead tuples and autovacuum workers are shown | Pool wait itself is not exposed; the 503s for a busy database stand in for it |
| P7 | No OOM kill and no container at or over 90% of its memory limit (`docker stats`) during the run, broker `used_memory` under half its `maxmemory`, neither breaker key `opened` in any sample; restarts since the sampler started are shown. Without Docker, without a broker `maxmemory` or without broker samples it is not measured | Yes, at the local container limits |
| P8 | Streams that ended with `evicted`; leaderboard GET p95 between the first accept and the last finish | Yes; 2,000 pages only on GCP |
| P9 | `FILES_NOT_COLLECTED` in the admin system status, judged only after `chaos.sh nanocolab-503` of 900 s or more; otherwise informational | The alert needs a `received` row older than 15 min, so a 60 s outage alone never raises it |

A start run is judged by its own criteria. The design sets the start's targets only for
nanoColab (all 2,000 workspaces ready within 10 min, no Hub 429 pages); the LavBench latency
limits below are this tool's proposal.

| # | Criterion | Measured from |
|---|---|---|
| S1 | Every student got a launch token; no timeout or 5xx without Retry-After on a login or launch | `login` and `launch` events; busy answers with Retry-After are counted, since the student presses again |
| S2 | Login p95 < 2 s and p99 < 5 s (the password hash is most of it) | Accepted login attempts |
| S3 | Launch p95 < 2 s and p99 < 5 s, nanoColab's latency included | Accepted launch attempts |
| S4 | As P6 | Sampler and logs |
| S5 | As P7 (the launch path's breaker included) | Sampler and Docker |

Every criterion also needs the planned load. `report.md` has a "Planned load" table: the
students and pages of every process's `plan-<process>.json` against the ones that sent or
opened, late starts, stream refusals, errors and evictions, malformed log lines, and the Locust
processes that ended and those that logged Locust's "CPU usage above 90%" warning. When a plan
file is missing, a planned student or page never started, a user started over 5 s late, a
process passed 90% CPU or did not end, the generator fell short: a criterion that would pass
then shows "not measured" (a failure stays a failure). The "Sampler" section counts the samples
each source (Postgres, broker, Docker, the admin API) missed and why; a criterion without
samples of its source is not measured.

Not covered: the Hub's spawns after the launch, nanoColab's own breakers and export capacity
(only emulated), and JupyterLab's own timings; those need the end-to-end run against nanoColab.

## The timeline

`report.md` has a table of 10 s buckets, in seconds from the deadline (or the start): requests,
submits (or launches) with p50, p95 and max answer times, busy, other 5xx and timed-out answers of
every request, and the sampler's peaks in the bucket (Postgres connections, lock waits, the
task's rows in `received` and `queued`, oldest `received` row). Chaos events from `chaos.log` are marked in their bucket.
A bucket gets its own row when it holds a failure, a chaos event or at least 1% of the submits
(or launches); the quiet stretches between them collapse into one row per minute with their
totals and peaks. An empty sampler cell means no sample landed in that bucket, for example while
the web container was frozen.

## Postgres, the broker and the logs

The sampler and the report reach Postgres and the broker Redis by URL, the same code locally and
on GCP: `LOADTEST_DATABASE_URL` and `LOADTEST_BROKER_URL`, set in the shell that runs
`collect.py` (both `sample` and `report`) and nowhere else. Every query is read-only with a 10 s
statement timeout, and the sampler keeps one connection, left out of the counts and opened again
after an error. Each source is read on its own: a failing one is left out of that sample, with
its error (passwords taken out) in the sample and on stderr. Container memory, restarts and OOM
kills come from Docker on the machine running `collect.py`; restarts are counted from the
sampler's start (`restarts_before.json`). Without the containers there they are skipped and the
report says so (P7 and S5 are then not measured).

The log counts (lock, statement and pool timeouts, idle terminations, breaker openings, fetch
retries) are read from `<container>.log` in the run folder: `lavbench_db.log`,
`lavbench_backend.log`, `lavbench_fetch.log` and `lavbench_score.log`. The launch path's breaker
logs nothing in the web container; both breakers are read from their broker keys every sample,
and a breaker stays open for its 30 s cool-down, longer than the 5 s interval. When a file is missing, `report` writes it from
`docker logs` if that container runs on the machine; otherwise that count shows "not read" and
P6 or S4 is not measured. On GCP the LavBench containers run on the stack's VM, so their logs
come from Docker there; Cloud SQL's log comes from Cloud Logging:

```bash
gcloud logging read --order=asc --format='value(textPayload)' \
  'logName="projects/<project>/logs/cloudsql.googleapis.com%2Fpostgres.log"
   AND resource.labels.database_id="<project>:<instance>"
   AND timestamp>="<the run start, RFC 3339>"' \
  > "$HOME/.cache/lavbench-loadtest/runs/$LOADTEST_RUN/lavbench_db.log"
```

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

$PY scripts/loadtest/seed.py seed --students 400 --minutes 10

# For collect.py (sample and report): Postgres has no host port, but the containers'
# addresses on the compose network are reachable
addr() { docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$1"; }
export LOADTEST_DATABASE_URL="postgresql://lavbench_user:ui-check-password@$(addr lavbench_db)/lavbench_db"
export LOADTEST_BROKER_URL="redis://:ui-check-redis@$(addr lavbench_redis):6379/0"

export LOADTEST_RUN=$(date +%m%d-%H%M)-defaults
$PY scripts/loadtest/collect.py sample &        # stop it after the drain (kill %1)
micromamba run -n lavbench_backend locust -f scripts/loadtest/locustfile.py --headless \
  --only-summary --csv "$HOME/.cache/lavbench-loadtest/runs/$LOADTEST_RUN/locust"
```

Locust starts every student and page at once (`LOADTEST_SPAWN_RATE`, default 10 a second per
process, so about 80 s for 800 users), waits for each submit time, and stops
`LOADTEST_TAIL_SECONDS` (600) after the deadline. Start it at least the spawn time plus 310 s
before the deadline, when the first submits are due; later ones show as late starts. Watch the
drain on the admin System status page or in `samples.jsonl`; once no row is active, stop the
sampler and write the report:

```bash
kill %1
$PY scripts/loadtest/collect.py report          # runs/$LOADTEST_RUN/report.md
```

Each run needs a fresh seed (a new competition and deadline); reseed and set a new
`LOADTEST_RUN` before the next one. Afterwards: `scripts/loadtest/fake.sh down`,
`scripts/ui_check/stack.sh down`, and remove `.env` and `secrets/loadtest_*`.

## Start run

The same stack, fake and sampler, with a seed whose start lies ahead. Leave the spawn time
before the start: every student is spawned first and waits for its login moment (400 at 10 a
second take 40 s, 2,000 take 200 s).

```bash
FAKE_BUSY_RATE=0.02 FAKE_LATENCY_MS=100,600 scripts/loadtest/fake.sh up
LOADTEST_PHASE=start $PY scripts/loadtest/seed.py seed --students 400 --minutes 5
export LOADTEST_RUN=$(date +%m%d-%H%M)-start
$PY scripts/loadtest/collect.py sample &
LOADTEST_TAIL_SECONDS=300 micromamba run -n lavbench_backend locust \
  -f scripts/loadtest/locustfile.py --headless --only-summary \
  --csv "$HOME/.cache/lavbench-loadtest/runs/$LOADTEST_RUN/locust"
kill %1
$PY scripts/loadtest/collect.py report          # S1-S5 and the timeline from the start
```

## Chaos run

A separate seed and run, with `--drain-minutes 35` for the report. Trigger the hooks in the last
minute before the deadline (time them from `seed.json`'s `deadline`), one after another. P5 asks
that nothing is lost: P3 and P4 must pass; the chaos itself may cost a few retried answers. The
timeline shows each hook in its bucket next to the answers around it.

| Hook | Expected (pass table) |
|---|---|
| `chaos.sh kill-fetch` | The killed fetch is redelivered (`acks_late`, `reject_on_worker_lost`) or re-sent by the watchdog; its row ends terminal; nothing lost or counted twice (P3, P4) |
| `chaos.sh restart-broker` | While Redis restarts, rate limits and session checks fail closed: a few 503 `ERR_SERVICE_BUSY` with Retry-After, absorbed by JupyterLab's one resend (they still count against P1, so judge this run by P3 and P4). The fetch worker exits on the lost connection (celery/celery#11054, fixed in kombu but not released) and Docker restarts it. With #279 (fetch watchdog every minute) the fetches it held are sent again about a minute after it is back, at most about 2.5 minutes while it stays down, and a fetch publish lost before any worker took it after 10 minutes; without #279 they wait about 10 minutes, as measured locally. Nothing lost or counted twice |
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
stack with `stack.sh` and the fake with `fake.sh`; seed with `--students 2000 --minutes 20`. Run
Locust from a second VM so it does not share the stack's CPUs, with `LOADTEST_SCALE=1` and
`--host` set to the stack's address. Copy only what Locust reads, into a folder of mode 0700:
`seed.json`, `students.json` and `nanocolab_webhook_secret` (not the API key, the admin
credentials or the database and broker URLs).

Several Locust processes are independent headless runs, one per CPU, each with its own
`LOADTEST_PROCESS` (0 to n-1) and the same `LOADTEST_PROCESSES` (n); process i takes every n-th
student and page, so together they run each exactly once. Locust's own `--processes` and
`--master`/`--worker` are refused: its dispatcher hands the user classes out alternately, which
with equal counts gave one process all the students and the other all the pages, so each ran
only its own half of the plan.

```bash
export LOADTEST_RUN=<the run> LOADTEST_SCALE=1 LOADTEST_PROCESSES=4
for i in 0 1 2 3; do
  LOADTEST_PROCESS=$i locust -f scripts/loadtest/locustfile.py --headless --only-summary \
    --host <stack address> > "locust-$i.log" 2>&1 &
done
wait
```

At full scale each process spawns its 1,000 users at `LOADTEST_SPAWN_RATE` (10 a second: 100 s),
and the first submits are due 310 s before the deadline: start the processes at least 7 minutes
before it (about 10 minutes with the seed's 20 minutes leaves margin), or raise the spawn rate.

With Cloud SQL and Memorystore, set the URLs in the sampler's shell on the stack's VM (which
reaches their private addresses), never on the Locust VM:

```bash
export LOADTEST_DATABASE_URL="postgresql://<user>:<password>@<Cloud SQL IP>/lavbench_db?sslmode=require"
export LOADTEST_BROKER_URL="rediss://:<AUTH string>@<Memorystore IP>:6378/0?ssl_ca_certs=<server-ca.pem>"
```

Use LavBench's own database user, which sees its sessions in `pg_stat_activity`. Run the sampler
and the report on the stack's VM, so Docker gives container memory, restarts and the LavBench
logs; add the Cloud SQL log as above, and copy the Locust VM's `runs/$LOADTEST_RUN/plan-*.json`
and `requests-*.jsonl` back before the report.
