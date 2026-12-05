#!/usr/bin/env bash
# Run the full UI visual check against a running throwaway stack (see stack.sh), or
# re-capture single scenarios. Output: index.html, sheets/, shots/, report.json.
#
#   scripts/ui_check/run.sh                      # seed, every phase
#   scripts/ui_check/run.sh --only KEY[,KEY...]  # re-capture scenarios ("role--name")
#
# Environment: UI_CHECK_OUT (default ui-check-output), UI_CHECK_BASE (default
# http://localhost:80), UI_CHECK_WORKERS (parallel browsers, default 6), PYTHON (a Python
# with pandas and pyarrow for the host-side scripts), NOTEBOOK_RUNNER (none adds the
# no-workers scenarios; the stack must run with the same value).
set -euo pipefail
cd "$(dirname "$0")/../.."
ROOT=$(pwd)
OUT=$(realpath -m "${UI_CHECK_OUT:-ui-check-output}")
BASE="${UI_CHECK_BASE:-http://localhost:80}"
PY="${PYTHON:-python3}"
IMAGE="lavbench-ui-check"
TOOL="scripts/ui_check"

capture() {
  docker run --rm --network host --user "$(id -u):$(id -g)" -e HOME=/tmp \
    -e UI_CHECK_WORKERS="${UI_CHECK_WORKERS:-6}" -e NOTEBOOK_RUNNER="${NOTEBOOK_RUNNER:-workers}" \
    -v "$ROOT/$TOOL:/tool:ro" -v "$ROOT/frontend/public/locales:/locales:ro" -v "$OUT:/out" \
    "$IMAGE" python /tool/capture.py "$1"
}

state() { $PY "$TOOL/states.py" --out "$OUT" "$1"; }

# The capture image: Playwright plus the pinned packages, cached after the first build
docker build -q -t "$IMAGE" "$TOOL" >/dev/null

curl -fsS "$BASE/api/health" >/dev/null || { echo "no stack at $BASE (see stack.sh)" >&2; exit 1; }
[ -f admin_credentials.txt ] || { echo "admin_credentials.txt missing (stack.sh up writes it)" >&2; exit 1; }

if [ "${1:-}" = "--only" ]; then
  # A targeted run seeds once and reuses that seed on later targeted runs
  if [ ! -f "$OUT/seed.json" ]; then
    mkdir -p "$OUT"
    $PY "$TOOL/seed.py" --base "$BASE" --out "$OUT"
  fi
  capture "only:$2"
  exit 0
fi

rm -rf "$OUT"
mkdir -p "$OUT"

$PY "$TOOL/seed.py" --base "$BASE" --out "$OUT"
capture main
state live
capture live
state stop-live
capture actions
state freeze
capture frozen
state unfreeze
state grace
capture grace
# The archived phase runs while the grace window closes
state archive-empty
capture archived
# Then show that the grace submission is still viewable once the window has closed
wait_s=$($PY -c "import json,time;print(max(0,int(json.load(open('$OUT/seed.json'))['grace_ends_at']-time.time())+5))")
sleep "$wait_s"
capture after-grace
state finalize-stage
capture ended
state finalize
capture final
echo "visual check done: $OUT/index.html"
