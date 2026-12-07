#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUNTIME_ROOT="${MARKETHUB_RUNTIME_ROOT:-}"
PYTHON_BIN="${MARKETHUB_PYTHON:-$RUNTIME_ROOT/.venv/bin/python}"
if [[ ! -x "$PYTHON_BIN" ]]; then
    echo "MARKETHUB_PYTHON is not executable: $PYTHON_BIN" >&2
    exit 64
fi
exec "$PYTHON_BIN" -I -B "$SCRIPT_DIR/run_stock_backfill_pair.py" "$@"
