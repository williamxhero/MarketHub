#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUNTIME_ROOT="${MARKETHUB_RUNTIME_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
ENV_PATH="${MARKETHUB_ENV_PATH:-$RUNTIME_ROOT/env/markethub.env}"

if [ -f "$ENV_PATH" ]; then
    set -a
    . "$ENV_PATH"
    set +a
fi

MARKETHUB_HOST="${MARKETHUB_HOST:-127.0.0.1}"
MARKETHUB_PORT="${MARKETHUB_PORT:-8803}"
MARKETHUB_BASE_URL="${MARKETHUB_BASE_URL:-http://${MARKETHUB_HOST/0.0.0.0/127.0.0.1}:$MARKETHUB_PORT}"
MARKETHUB_PYTHON="${MARKETHUB_PYTHON:-$RUNTIME_ROOT/.venv/bin/python}"
# This script is also used by schedules that do not gate a publication.  Those
# schedules must enqueue due work instead of holding their systemd unit open
# while unrelated historical backlog is replayed.
MARKETHUB_CAPTURE_ENDPOINT="${MARKETHUB_CAPTURE_ENDPOINT:-/api/admin/capture/run-due-async}"
MARKETHUB_REQUIRED_CAPTURE_CAPABILITIES="${MARKETHUB_REQUIRED_CAPTURE_CAPABILITIES:-}"
MARKETHUB_REQUIRED_CAPTURE_RETRIES="${MARKETHUB_REQUIRED_CAPTURE_RETRIES:-12}"
MARKETHUB_REQUIRED_CAPTURE_RETRY_DELAY_SECONDS="${MARKETHUB_REQUIRED_CAPTURE_RETRY_DELAY_SECONDS:-300}"
MARKETHUB_ENABLE_ASYNC_DUE_CAPTURE="${MARKETHUB_ENABLE_ASYNC_DUE_CAPTURE:-0}"
RUN_ROOT="${MARKETHUB_DATA_UPDATE_ROOT:-$RUNTIME_ROOT/data-update}"
LOG_ROOT="${MARKETHUB_LOG_ROOT:-$RUNTIME_ROOT/logs}"
RUN_ID="$(date '+%Y%m%d_%H%M%S')"
RESULT_DIR="$RUN_ROOT/results"
RESULT_PATH="$RESULT_DIR/$RUN_ID.json"
LOG_PATH="$LOG_ROOT/global-data-update.log"

log() {
    printf '[%s] %s\n' "$(date '+%F %T')" "$1"
}

preprocess() {
    mkdir -p "$RESULT_DIR"
    test -x "$MARKETHUB_PYTHON"
    curl --fail --silent --show-error --connect-timeout 10 --max-time 30 "$MARKETHUB_BASE_URL/api/health" >/dev/null
}

core_execute() {
    local capability_id
    local capture_path
    local attempt_path
    local safe_capability_id
    local attempt
    local max_attempts
    local retry_delay
    local status
    local reason

    IFS=',' read -r -a required_capabilities <<< "$MARKETHUB_REQUIRED_CAPTURE_CAPABILITIES"
    max_attempts="$MARKETHUB_REQUIRED_CAPTURE_RETRIES"
    retry_delay="$MARKETHUB_REQUIRED_CAPTURE_RETRY_DELAY_SECONDS"
    if ! [[ "$max_attempts" =~ ^[1-9][0-9]*$ ]]; then
        log "无效的 MARKETHUB_REQUIRED_CAPTURE_RETRIES=$max_attempts"
        return 64
    fi
    if ! [[ "$retry_delay" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
        log "无效的 MARKETHUB_REQUIRED_CAPTURE_RETRY_DELAY_SECONDS=$retry_delay"
        return 64
    fi
    for capability_id in "${required_capabilities[@]}"; do
        capability_id="$(printf '%s' "$capability_id" | xargs)"
        [ -n "$capability_id" ] || continue
        safe_capability_id="${capability_id//[^A-Za-z0-9_.-]/_}"
        capture_path="$RESULT_DIR/$RUN_ID.required-$safe_capability_id.json"
        log "capture_event=required_started capability_id=$capability_id max_attempts=$max_attempts timeout_seconds=${MARKETHUB_REQUIRED_CAPTURE_TIMEOUT_SECONDS:-3600}"
        for ((attempt = 1; attempt <= max_attempts; attempt++)); do
            attempt_path="$capture_path.attempt-$attempt"
            log "capture_event=required_attempt capability_id=$capability_id attempt=$attempt/$max_attempts"
            if curl --fail --silent --show-error --connect-timeout 10 --max-time "${MARKETHUB_REQUIRED_CAPTURE_TIMEOUT_SECONDS:-3600}" \
                -X POST "$MARKETHUB_BASE_URL/api/admin/capture-runs/$capability_id" \
                -o "$attempt_path"; then
                if "$MARKETHUB_PYTHON" - "$attempt_path" "$capability_id" <<'PY'
from __future__ import annotations

import json
import sys
from pathlib import Path

payload = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
capability_id = sys.argv[2]
if not isinstance(payload, dict) or payload.get("status") != "success":
    raise SystemExit(f"required capture failed capability_id={capability_id} payload={payload}")
print(f"capture_event=required_completed capability_id={capability_id} capture_run_id={payload.get('id', '')}")
PY
                then
                    cp -- "$attempt_path" "$capture_path"
                    log "capture_event=required_completed capability_id=$capability_id attempt=$attempt/$max_attempts"
                    break
                else
                    status=$?
                    reason="capture_status_failed"
                fi
            else
                status=$?
                reason="curl_exit_$status"
                [ "$status" -eq 28 ] && reason="timeout"
            fi
            log "capture_event=required_failed capability_id=$capability_id reason=$reason attempt=$attempt/$max_attempts"
            if [ "$attempt" -eq "$max_attempts" ]; then
                return "$status"
            fi
            log "capture_event=required_retry_scheduled capability_id=$capability_id delay_seconds=$retry_delay"
            sleep "$retry_delay"
        done
    done

    case "$MARKETHUB_ENABLE_ASYNC_DUE_CAPTURE" in
        0)
            printf '%s\n' '{"accepted":true,"skipped":true,"reason":"declared_dependencies_completed"}' > "$RESULT_PATH"
            log "capture_event=due_enqueue_skipped reason=declared_dependencies_completed"
            ;;
        1)
            log "capture_event=due_enqueue_started endpoint=$MARKETHUB_CAPTURE_ENDPOINT timeout_seconds=${MARKETHUB_CAPTURE_TIMEOUT_SECONDS:-60}"
            if [ -n "${MARKETHUB_DUE_CAPTURE_PENDING_PATH:-}" ]; then
                mkdir -p "$(dirname "$MARKETHUB_DUE_CAPTURE_PENDING_PATH")"
                printf 'capture_endpoint=%s started_at=%s\n' "$MARKETHUB_CAPTURE_ENDPOINT" "$(date '+%F %T')" > "$MARKETHUB_DUE_CAPTURE_PENDING_PATH"
            fi
            curl --fail --silent --show-error --connect-timeout 10 --max-time "${MARKETHUB_CAPTURE_TIMEOUT_SECONDS:-60}" \
                -X POST "$MARKETHUB_BASE_URL$MARKETHUB_CAPTURE_ENDPOINT" \
                -o "$RESULT_PATH" || {
                    local status=$?
                    local reason="curl_exit_$status"
                    [ "$status" -eq 28 ] && reason="timeout"
                    log "capture_event=due_enqueue_failed endpoint=$MARKETHUB_CAPTURE_ENDPOINT reason=$reason"
                    return "$status"
                }
            ;;
        *)
            log "invalid MARKETHUB_ENABLE_ASYNC_DUE_CAPTURE=$MARKETHUB_ENABLE_ASYNC_DUE_CAPTURE"
            return 64
            ;;
    esac
}

postprocess() {
    "$MARKETHUB_PYTHON" - "$RESULT_PATH" <<'PY'
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

payload = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
require_success = os.environ.get("MARKETHUB_REQUIRE_DUE_CAPTURE_SUCCESS") == "1"
if isinstance(payload, dict):
    if require_success:
        raise SystemExit("同步到期采集未返回完整运行结果")
    if payload.get("accepted") is not True:
        raise SystemExit("到期采集异步请求未被接受")
    print(f"capture_event=due_enqueued accepted=true detail={json.dumps(payload, ensure_ascii=False, sort_keys=True)}")
elif isinstance(payload, list):
    if require_success:
        failed = [
            f"{item.get('capability_id', '')}:{item.get('status', '')}" if isinstance(item, dict) else "invalid_result"
            for item in payload
            if not isinstance(item, dict) or item.get("status") != "success"
        ]
    else:
        failed = [str(item.get("capability_id", "")) for item in payload if isinstance(item, dict) and item.get("status") == "failed"]
    if failed:
        message = "到期采集未完全成功" if require_success else "到期采集失败"
        raise SystemExit(f"{message}: {','.join(failed)}")
    print(f"due_capture_completed=true runs={len(payload)}")
else:
    raise SystemExit("到期采集接口返回值无效")
PY
}

main() {
    log "预处理：检查 API 和运行环境"
    preprocess
    log "核心执行：运行当前发布依赖并入队到期采集"
    core_execute
    log "后处理：校验采集结果"
    postprocess
    if [ -n "${MARKETHUB_DUE_CAPTURE_PENDING_PATH:-}" ]; then
        mv -- "$MARKETHUB_DUE_CAPTURE_PENDING_PATH" "$MARKETHUB_DUE_CAPTURE_PENDING_PATH.completed-$RUN_ID"
    fi
    log "完成每日数据更新 result=$RESULT_PATH"
}

mkdir -p -- "$LOG_ROOT"
main 2>&1 | tee -a "$LOG_PATH"
