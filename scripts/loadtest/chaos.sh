#!/usr/bin/env bash
# Chaos hooks for a running load test (design section 10, P5); each appends to chaos.log.
#
#   chaos.sh kill-fetch        kill -9 one prefork child of the fetch worker
#   chaos.sh restart-broker    restart the broker Redis once
#   chaos.sh restart-web       kill -9 one gunicorn worker; the master starts a new one
#   chaos.sh nanocolab-503 [S] the fake nanoColab answers 503 for S seconds (default 60)
#   chaos.sh hang-web [S]      freeze the web container for S seconds (default 20)
#   chaos.sh archive [S]       workspaces stopped at the deadline: ARCHIVE_NOT_READY for S
#                              seconds (default 120), then files come from the archive
#
# Expected outcomes are in README.md. Never point this at a stack whose data you want to keep.
set -euo pipefail

CACHE="${LOADTEST_DIR:-$HOME/.cache/lavbench-loadtest}"
RUN_DIR="$CACHE/runs/${LOADTEST_RUN:-default}"
FAKE="http://127.0.0.1:${FAKE_PORT:-8099}/_control"
mkdir -p "$RUN_DIR"

note() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*" | tee -a "$RUN_DIR/chaos.log"; }

# The first process in a container whose parent's command line matches an extended regular
# expression (the images have no ps); anchoring on python skips docker-init and shells
child_of() {
  docker exec "$1" sh -c "for s in /proc/[0-9]*; do
    parent=\$(sed -n 's/^PPid:[[:space:]]*//p' \$s/status 2>/dev/null)
    [ -n \"\$parent\" ] && [ \"\$parent\" != 0 ] || continue
    { tr '\\0' ' ' < /proc/\$parent/cmdline; } 2>/dev/null | grep -Eq '$2' &&
      { echo \${s#/proc/}; break; }
  done"
}

case "${1:-}" in
  kill-fetch)
    # A prefork pool process is a child of the celery main process
    pid=$(child_of lavbench_fetch '^[^ ]*python[^ ]* [^ ]*celery .*-Q fetch')
    [ -n "$pid" ] || { echo "no fetch pool process found" >&2; exit 1; }
    docker exec lavbench_fetch sh -c "kill -9 $pid"; note "kill-fetch killed pool process $pid"
    ;;
  restart-broker)
    note "restart-broker start"; docker restart lavbench_redis >/dev/null; note "restart-broker done"
    ;;
  restart-web)
    worker=$(child_of lavbench_backend '^[^ ]*python[^ ]* [^ ]*gunicorn')
    [ -n "$worker" ] || { echo "no gunicorn worker found" >&2; exit 1; }
    docker exec lavbench_backend sh -c "kill -9 $worker"; note "restart-web killed gunicorn worker $worker"
    ;;
  nanocolab-503)
    seconds="${2:-60}"
    curl -fsS -X POST -H 'Content-Type: application/json' \
      -d "{\"unavailable_seconds\": $seconds, \"retry_after\": 5}" "$FAKE" >/dev/null
    note "nanocolab-503 for ${seconds}s"
    ;;
  hang-web)
    seconds="${2:-20}"
    trap 'docker unpause lavbench_backend >/dev/null 2>&1 || true' EXIT
    note "hang-web start (${seconds}s)"; docker pause lavbench_backend >/dev/null
    sleep "$seconds"
    docker unpause lavbench_backend >/dev/null; note "hang-web end"
    ;;
  archive)
    seconds="${2:-120}"
    curl -fsS -X POST -H 'Content-Type: application/json' \
      -d "{\"archive_not_ready_seconds\": $seconds, \"archive_at\": $(date +%s)}" "$FAKE" >/dev/null
    note "archive: ARCHIVE_NOT_READY for ${seconds}s, then ARCHIVE"
    ;;
  *) sed -n '2,13p' "$0" >&2; exit 2 ;;
esac
