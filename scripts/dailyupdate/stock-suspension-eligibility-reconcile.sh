#!/usr/bin/env bash
set -Eeuo pipefail

runtime_root="${MARKETHUB_RUNTIME_ROOT:-/data/markethub}"
env_path="${MARKETHUB_ENV_PATH:-$runtime_root/env/markethub.env}"
if [ -f "$env_path" ]; then
    set -a
    . "$env_path"
    set +a
fi
lock_path="${MARKETHUB_GLOBAL_UPDATE_LOCK_PATH:-$runtime_root/locks/global-data-update.lock}"
lock_timeout="${MARKETHUB_GLOBAL_UPDATE_LOCK_TIMEOUT_SECONDS:-60}"
if ! [[ "$lock_timeout" =~ ^[0-9]+$ ]]; then
    echo "MARKETHUB_GLOBAL_UPDATE_LOCK_TIMEOUT_SECONDS must be a nonnegative integer" >&2
    exit 64
fi
mkdir -p -- "$(dirname "$lock_path")"
exec 9>>"$lock_path"
if ! flock -w "$lock_timeout" 9; then
    echo "global update lock is busy; suspension reconciliation did not start" >&2
    exit 75
fi
exec "${MARKETHUB_PYTHON:-$runtime_root/.venv/bin/python}" "$runtime_root/scripts/reconcile-stock-intraday-suspensions.py"
