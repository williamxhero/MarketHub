#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUNTIME_ROOT="${MARKETHUB_RUNTIME_ROOT:-}"
if [[ "$RUNTIME_ROOT" != /* || "$RUNTIME_ROOT" == */ ]]; then
    echo "MARKETHUB_RUNTIME_ROOT must be an explicit absolute directory" >&2
    exit 64
fi
PYTHON_BIN="${MARKETHUB_PYTHON:-$RUNTIME_ROOT/.venv/bin/python}"
if [[ ! -x "$PYTHON_BIN" ]]; then
    echo "MARKETHUB_PYTHON is not executable: $PYTHON_BIN" >&2
    exit 64
fi
# Operator-owned bounds and durable state are mandatory; never default to a full backfill.
START_DATE="${MARKETHUB_MONEY_FLOW_START_DATE:-}"
END_DATE="${MARKETHUB_MONEY_FLOW_END_DATE:-}"
STATE_PATH="${MARKETHUB_MONEY_FLOW_STATE_PATH:-}"
SOURCE_PACKAGE="${MARKETHUB_MONEY_FLOW_SOURCE_PACKAGE:-}"
BATCH_DAYS="${MARKETHUB_MONEY_FLOW_BATCH_DAYS:-1}"
SLEEP_SECONDS="${MARKETHUB_MONEY_FLOW_SLEEP_SECONDS:-10}"
SOURCE_ARGS=()

if [[ -n "${MARKETHUB_BACKFILL_WORKER_RUN_ID:-}" && -n "${MARKETHUB_BACKFILL_INPUT_BUNDLE:-}" ]]; then
    # The paired worker validates the provider recorded in its pinned input bundle.
    :
else
    if [[ -z "$SOURCE_PACKAGE" || "${SOURCE_PACKAGE,,}" == "tushare" ]]; then
        echo "MARKETHUB_MONEY_FLOW_SOURCE_PACKAGE must name an enabled non-Tushare source package" >&2
        exit 64
    fi
    SOURCE_ARGS=(--source-package "$SOURCE_PACKAGE")
fi

for bound in "$START_DATE" "$END_DATE"; do
    if ! [[ "$bound" =~ ^[0-9]{8}$ ]] ||
        [[ "$(date -d "${bound:0:4}-${bound:4:2}-${bound:6:2}" +%Y%m%d 2>/dev/null)" != "$bound" ]]; then
        echo "Invalid or missing explicit start/end date (YYYYMMDD)" >&2
        exit 64
    fi
done
if [[ "$START_DATE" > "$END_DATE" ]]; then
    echo "start date must not follow end date" >&2
    exit 64
fi
if [[ "$STATE_PATH" != /* || "$STATE_PATH" == */ || -d "$STATE_PATH" ]] ||
    [[ -e "$STATE_PATH" && ! -f "$STATE_PATH" ]]; then
    echo "An explicit absolute state file path is required" >&2
    exit 64
fi
if ! mkdir -p -- "$(dirname "$STATE_PATH")"; then
    echo "Invalid state parent directory" >&2
    exit 64
fi

# Same advisory lock as the stock-bar maintenance writers; hold across all batches.
LOCK_PATH="${MARKETHUB_STOCK_BAR_MAINTENANCE_LOCK:-$RUNTIME_ROOT/audit/stock-bar-maintenance.lock}"
if [[ "$LOCK_PATH" != /* || "$LOCK_PATH" == */ ]]; then
    echo "MARKETHUB_STOCK_BAR_MAINTENANCE_LOCK must be an absolute file path" >&2
    exit 64
fi
mkdir -p -- "$(dirname "$LOCK_PATH")"
exec 9>>"$LOCK_PATH"
lock_status_fd="${MARKETHUB_BACKFILL_LOCK_STATUS_FD:-}"
if ! flock -n 9; then
    if [[ "$lock_status_fd" =~ ^[1-9][0-9]+$ ]]; then
        printf 'shared-lock-busy\n' >&"$lock_status_fd"
    fi
    echo "stock-bar maintenance writer already active" >&2
    exit 75
fi
unset MARKETHUB_BACKFILL_LOCK_STATUS_FD

# Check while holding the writer lock, before starting this batch's first worker.
if [[ "${MARKETHUB_BACKFILL_REQUIRE_FRESH_STATE:-}" == "1" && ( -e "$STATE_PATH" || -L "$STATE_PATH" ) ]]; then
    echo "Paired money-flow backfill requires a new state file: $STATE_PATH" >&2
    exit 64
fi
unset MARKETHUB_BACKFILL_REQUIRE_FRESH_STATE

while true; do
    output=$("$PYTHON_BIN" "$SCRIPT_DIR/backfill_stock_money_flow.py" --start-date "$START_DATE" --end-date "$END_DATE" --batch-days "$BATCH_DAYS" --state-path "$STATE_PATH" "${SOURCE_ARGS[@]}")
    printf '%s\n' "$output"
    if [[ "$output" == *"stock_money_flow_backfill=complete"* ]]; then
        if [[ "$lock_status_fd" =~ ^[1-9][0-9]+$ && -n "${MARKETHUB_BACKFILL_EXPECTED_CHECKPOINT_SHA256:-}" ]]; then
            printf 'checkpoint-sha256 %s\n' "$MARKETHUB_BACKFILL_EXPECTED_CHECKPOINT_SHA256" >&"$lock_status_fd"
        fi
        exit 0
    fi
    if [[ -n "${MARKETHUB_BACKFILL_WORKER_RUN_ID:-}" ]]; then
        if [[ "$output" =~ (^|$'\n')stock_backfill_checkpoint_sha256=([a-f0-9]{64})($'\n'|$) ]]; then
            export MARKETHUB_BACKFILL_EXPECTED_CHECKPOINT_SHA256="${BASH_REMATCH[2]}"
        else
            echo "Paired money-flow worker did not report a checkpoint hash" >&2
            exit 65
        fi
    fi
    sleep "$SLEEP_SECONDS"
done
