#!/usr/bin/env bash
# Stop what dev-nanocolab.sh started and keep the data; --purge also deletes LavBench's local
# data and nanoColab's cluster with its data and keys (nanoColab's deploy/local/down.sh --purge)
set -euo pipefail

case "${1:-}" in
  "" | --purge) ;;
  *) echo "Usage: $0 [--purge]" >&2; exit 2 ;;
esac
repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
nanocolab_root="${NANOCOLAB_ROOT:-$repo_root/../nano-colab}"
state="$repo_root/.local-nanocolab"

if [[ -f "$state/pids" ]]; then
  while read -r pid; do
    kill -TERM -- "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true
  done < "$state/pids"
  rm -f "$state/pids"
fi
docker rm -f lavbench_nanocolab_eval >/dev/null 2>&1 || true
docker stop lavbench_nanocolab_pg lavbench_nanocolab_redis >/dev/null 2>&1 || true

if [[ "${1:-}" != "--purge" ]]; then
  # nanoColab's down.sh deletes the cluster with its data, so a plain stop leaves it running
  echo "LavBench is stopped; nanoColab's cluster keeps running with its data"
  exit 0
fi
docker rm -fv lavbench_nanocolab_pg lavbench_nanocolab_redis >/dev/null 2>&1 || true
docker volume rm lavbench_nanocolab_task_images lavbench_nanocolab_hf_cache \
  lavbench_nanocolab_workspace >/dev/null 2>&1 || true
rm -rf "$state"
if [[ -x "$nanocolab_root/deploy/local/down.sh" ]]; then
  "$nanocolab_root/deploy/local/down.sh" --purge
else
  echo "No nanoColab checkout at $nanocolab_root (set NANOCOLAB_ROOT); its cluster was left as is" >&2
fi
echo "LavBench and nanoColab are stopped and their local data deleted"
