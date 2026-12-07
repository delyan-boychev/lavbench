#!/usr/bin/env bash
# Start or remove the fake nanoColab API next to a throwaway LavBench stack.
#
#   scripts/loadtest/fake.sh up      # after stack.sh up; the stack calls http://127.0.0.1:8099
#   scripts/loadtest/fake.sh down
#
# It runs in the backend image (Python and pyarrow, the versions the stack itself uses) on the
# stack's network as the caller's user, so it reads the private API key copy in the cache, with
# its control port published on 127.0.0.1:${FAKE_PORT:-8099} only. LavBench allows plain http to
# nanoColab only on a local host, so every stack container that calls nanoColab gets a loopback
# forwarder (forward.py) on its own 127.0.0.1:8099. A container that restarts (the fetch worker
# does when the broker restarts) loses it, so a keeper started by "up" puts it back within 2 s.
set -euo pipefail
cd "$(dirname "$0")/../.."

NAME=lavbench_fake_nanocolab
CACHE="${LOADTEST_DIR:-$HOME/.cache/lavbench-loadtest}"
KEEPER="$CACHE/forward-keeper.pid"

# One forwarder per start of each container that calls nanoColab; "mark" only notes the starts
forward() {
  local c started mode="${1:-start}"
  # shellcheck disable=SC2046
  docker inspect -f '{{.Name}} {{.State.StartedAt}}' \
    $(docker ps -q --filter name='^lavbench_') 2>/dev/null >"$CACHE/forward-starts" || return 0
  while read -r c started; do
    c=${c#/}
    [ "${served[$c]:-}" = "$started" ] && continue
    served[$c]=$started
    [ "$mode" = mark ] && continue
    docker exec "$c" env </dev/null 2>/dev/null | grep -qx 'NANOCOLAB_API_URL=http://127.0.0.1:8099' || continue
    docker exec -d "$c" python3 -c "$(cat scripts/loadtest/forward.py)" </dev/null
    echo "$(date -u +%H:%M:%S) forwarder in $c"
  done <"$CACHE/forward-starts"
}

stop_keeper() {
  [ -f "$KEEPER" ] && kill "$(cat "$KEEPER")" 2>/dev/null || true
  rm -f "$KEEPER"
}

case "${1:-}" in
  up)
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    network=$(docker inspect -f '{{.HostConfig.NetworkMode}}' lavbench_backend)
    docker run -d --name "$NAME" --network "$network" --network-alias fake-nanocolab \
      --cpus 1 --memory 512m --entrypoint python3 --user "$(id -u):$(id -g)" \
      -p "127.0.0.1:${FAKE_PORT:-8099}:8099" \
      -v "$PWD/scripts/loadtest:/work/scripts/loadtest:ro" \
      -v "$CACHE/nanocolab_api_key:/run/loadtest/nanocolab_api_key:ro" \
      lavbench-backend /work/scripts/loadtest/fake_nanocolab.py \
      --api-key-file /run/loadtest/nanocolab_api_key --latency-ms "${FAKE_LATENCY_MS:-20,80}" \
      --export-slots "${FAKE_EXPORT_SLOTS:-32}" --busy-rate "${FAKE_BUSY_RATE:-0}" \
      >/dev/null
    for _ in $(seq 1 30); do
      curl -fsS "http://127.0.0.1:${FAKE_PORT:-8099}/_control" >/dev/null 2>&1 && break
      sleep 1
    done
    stop_keeper
    declare -A served=()
    forward
    nohup "$0" keep >>"$CACHE/forward-keeper.log" 2>&1 &
    echo $! >"$KEEPER"
    curl -fsS "http://127.0.0.1:${FAKE_PORT:-8099}/_control"
    echo
    ;;
  keep)
    declare -A served=()
    forward mark
    while sleep 2; do forward; done
    ;;
  down) stop_keeper; docker rm -f "$NAME" >/dev/null 2>&1 || true ;;
  *) echo "usage: $0 up|down" >&2; exit 2 ;;
esac
