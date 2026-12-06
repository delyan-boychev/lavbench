#!/bin/bash
set -e

# Ensure persistent storage dirs exist (named volumes are auto-created by
# Docker, but keep this defensive for bind/local setups). Best-effort: legacy
# root-owned volumes are fixed up by deploy-worker.sh before starting.
for dir in /var/lib/lavbench/task_images /var/lib/lavbench/workspace /var/lib/lavbench/hf_cache; do
  if [ ! -d "$dir" ]; then
    mkdir -p "$dir" 2>/dev/null || echo "WARNING: cannot create '$dir'"
  fi
done

# One GPU slot per device in WORKER_GPU_ID, so every GPU run can lock a device of its own
GPU_SLOTS=$(echo "${WORKER_GPU_ID:-}" | tr ',' '\n' | grep -c '[^[:space:]]' || true)
CPU_WORKER_CONCURRENCY="${CPU_WORKER_CONCURRENCY:-1}"
HOST=$(hostname)

if [ "$GPU_SLOTS" -gt 0 ]; then
    echo "  → GPU worker: concurrency=$GPU_SLOTS (queue: gpu_queue)"
    celery -A tasks.celery worker -Q gpu_queue -c "$GPU_SLOTS" \
        --loglevel=info --hostname="gpu@${HOST}" &
    PID_GPU=$!
else
    echo "  → No GPU worker"
    PID_GPU=""
fi

# The CPU worker alone takes the per-host maintenance broadcast, so each host runs it once
echo "  → CPU worker: concurrency=$CPU_WORKER_CONCURRENCY (queues: cpu_queue, host_maintenance)"
celery -A tasks.celery worker -Q cpu_queue,host_maintenance -c "$CPU_WORKER_CONCURRENCY" \
    --loglevel=info --hostname="cpu@${HOST}" &
PID_CPU=$!

cleanup() {
    [ -n "$PID_GPU" ] && kill "$PID_GPU" 2>/dev/null
    kill "$PID_CPU" 2>/dev/null
    wait 2>/dev/null
}
trap cleanup SIGTERM SIGINT

wait
