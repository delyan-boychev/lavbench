#!/usr/bin/env bash
# scripts/notebook-runner.sh — The NOTEBOOK_RUNNER question, sourced by make setup and make edit.

# Ask who runs notebooks, with the current value as the default; sets NOTEBOOK_RUNNER_CHOICE
ask_notebook_runner() {
  local default=1 choice
  [ "${1:-}" = "none" ] && default=2
  echo "  Will evaluation workers run the notebooks of notebook tasks?"
  echo "    1) Yes: notebook and file tasks (add workers with make setup-worker)"
  echo "    2) No:  file tasks only; this server scores every submission itself"
  read -r -p "  Choose [${default}]: " choice
  if [ "${choice:-$default}" = "2" ]; then
    NOTEBOOK_RUNNER_CHOICE="none"
    echo "  → NOTEBOOK_RUNNER=none: notebook tasks are unavailable"
  else
    NOTEBOOK_RUNNER_CHOICE="workers"
    echo "  → NOTEBOOK_RUNNER=workers"
  fi
}
