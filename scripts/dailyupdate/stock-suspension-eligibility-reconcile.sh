#!/usr/bin/env bash
set -Eeuo pipefail

runtime_root="${MARKETHUB_RUNTIME_ROOT:-/data/markethub}"
env_path="${MARKETHUB_ENV_PATH:-$runtime_root/env/markethub.env}"
if [ -f "$env_path" ]; then
    set -a
    . "$env_path"
    set +a
fi
exec "${MARKETHUB_PYTHON:-$runtime_root/.venv/bin/python}" "$runtime_root/scripts/reconcile-stock-intraday-suspensions.py"
