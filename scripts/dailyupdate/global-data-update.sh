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
MARKETHUB_GLOBAL_UPDATE_LOCK_PATH="${MARKETHUB_GLOBAL_UPDATE_LOCK_PATH:-$RUNTIME_ROOT/locks/global-data-update.lock}"
# This script is also used by schedules that do not gate a publication.  Those
# schedules must enqueue due work instead of holding their systemd unit open
# while unrelated historical backlog is replayed.
MARKETHUB_CAPTURE_ENDPOINT="${MARKETHUB_CAPTURE_ENDPOINT:-/api/admin/capture/run-due-async}"
MARKETHUB_CHECKPOINT_RESUME_ENDPOINT="${MARKETHUB_CHECKPOINT_RESUME_ENDPOINT:-/api/admin/capture-runs/concepts.members/resume}"
MARKETHUB_REQUIRED_CAPTURE_CAPABILITIES="${MARKETHUB_REQUIRED_CAPTURE_CAPABILITIES:-}"
MARKETHUB_REQUIRED_CAPTURE_RETRIES="${MARKETHUB_REQUIRED_CAPTURE_RETRIES:-12}"
MARKETHUB_REQUIRED_CAPTURE_RETRY_DELAY_SECONDS="${MARKETHUB_REQUIRED_CAPTURE_RETRY_DELAY_SECONDS:-300}"
MARKETHUB_ENABLE_ASYNC_DUE_CAPTURE="${MARKETHUB_ENABLE_ASYNC_DUE_CAPTURE:-0}"
receipt_dir=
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

    if [ -n "${MARKETHUB_DUE_CAPTURE_PENDING_PATH:-}" ] &&
        { [ "$MARKETHUB_ENABLE_ASYNC_DUE_CAPTURE" != 1 ] ||
            [ "$MARKETHUB_CAPTURE_ENDPOINT" != /api/admin/capture/run-due ] ||
            [ "${MARKETHUB_REQUIRE_DUE_CAPTURE_SUCCESS:-}" != 1 ]; }; then
        log "capture_event=invalid_due_owner_configuration"
        return 64
    fi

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
                local owner_dir
                owner_dir=$(dirname "$MARKETHUB_DUE_CAPTURE_PENDING_PATH")
                mkdir -p "$owner_dir"
                receipt_dir=$(mktemp -d "$owner_dir/due-owner.XXXXXXXXXX")
                printf '%s\n' "${receipt_dir##*/}" > "$receipt_dir/owner"
                ln -T -- "$receipt_dir/owner" "$MARKETHUB_DUE_CAPTURE_PENDING_PATH"
                RESULT_PATH="$receipt_dir/response.tmp"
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
            if [ -n "$receipt_dir" ]; then
                # A parseable temporary file can still come from a failed transfer.
                mv -T -- "$RESULT_PATH" "$receipt_dir/response.json"
                RESULT_PATH="$receipt_dir/response.json"
                sha256sum < "$RESULT_PATH" > "$receipt_dir/response-complete.tmp"
                mv -T -- "$receipt_dir/response-complete.tmp" "$receipt_dir/response-complete"
            fi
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
        if not payload:
            raise SystemExit("同步到期采集没有运行项")
        failed = [
            f"{item.get('capability_id', '')}:{item.get('status', '')}" if isinstance(item, dict) else "invalid_result"
            for item in payload
            if not isinstance(item, dict)
            or item.get("status") != "success"
            or not isinstance(item.get("capability_id"), str)
            or not item["capability_id"].strip()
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

complete_due_owner() (
    # Serialize marker removal even if recovery is invoked outside the wrapper.
    exec {archive_lock_fd}>"$MARKETHUB_DUE_CAPTURE_PENDING_PATH.archive.lock" || return 75
    flock -n "$archive_lock_fd" || return 75
    # The marker must still refer to the owner whose response was validated.
    [ "$receipt_dir/owner" -ef "$MARKETHUB_DUE_CAPTURE_PENDING_PATH" ] || return 75
    mv -T -- "$MARKETHUB_DUE_CAPTURE_PENDING_PATH" "$receipt_dir/completed-owner"
)

recover_due_owner() {
    local owner
    local response_digest
    if [ ! -f "${MARKETHUB_DUE_CAPTURE_PENDING_PATH:-}" ] ||
        [ -L "$MARKETHUB_DUE_CAPTURE_PENDING_PATH" ]; then
        return 75
    fi
    owner=$(cat -- "$MARKETHUB_DUE_CAPTURE_PENDING_PATH") || return 75
    [[ "$owner" =~ ^due-owner\.[A-Za-z0-9]{10}$ ]] || return 75
    receipt_dir="$(dirname "$MARKETHUB_DUE_CAPTURE_PENDING_PATH")/$owner"
    RESULT_PATH="$receipt_dir/response.json"
    if [ -L "$receipt_dir" ] || [ -L "$receipt_dir/owner" ] ||
        [ -L "$RESULT_PATH" ] || [ ! -f "$RESULT_PATH" ] ||
        [ -L "$receipt_dir/response-complete" ] || [ ! -f "$receipt_dir/response-complete" ] ||
        ! [ "$receipt_dir/owner" -ef "$MARKETHUB_DUE_CAPTURE_PENDING_PATH" ]; then
        return 75
    fi
    response_digest=$(sha256sum < "$RESULT_PATH") || return 75
    [ "$response_digest" = "$(cat -- "$receipt_dir/response-complete")" ] || return 75
    MARKETHUB_REQUIRE_DUE_CAPTURE_SUCCESS=1 postprocess || return 75
    complete_due_owner || return 75
    log "capture_event=due_owner_recovered result=$RESULT_PATH"
}

main() {
    log "预处理：检查 API 和运行环境"
    preprocess
    log "核心执行：运行当前发布依赖并入队到期采集"
    core_execute
    log "后处理：校验采集结果"
    postprocess
    if [ -n "${MARKETHUB_DUE_CAPTURE_PENDING_PATH:-}" ]; then
        complete_due_owner
    fi
    log "完成每日数据更新 result=$RESULT_PATH"
}

resume_capture_checkpoint() {
    local capability_id="${1:-}"
    local source_run_id="${2:-}"
    local response_path="${3:-}"
    local status=0
    local marker_digest
    if [ -z "$capability_id" ] || [ -z "$source_run_id" ] || [ -z "$response_path" ] ||
        ! [[ "$source_run_id" =~ ^[1-9][0-9]*$ ]]; then
        log "capture_event=checkpoint_resume_rejected reason=invalid_arguments"
        return 64
    fi
    if [ "$capability_id" != "concepts.members" ]; then
        log "capture_event=checkpoint_resume_rejected reason=unsupported_capability capability_id=$capability_id"
        return 64
    fi
    if [ -L "${MARKETHUB_DUE_CAPTURE_PENDING_PATH:-}" ] || [ ! -f "${MARKETHUB_DUE_CAPTURE_PENDING_PATH:-}" ]; then
        log "capture_event=checkpoint_resume_rejected reason=due_owner_marker_missing_or_invalid"
        return 75
    fi
    marker_digest=$(sha256sum < "$MARKETHUB_DUE_CAPTURE_PENDING_PATH" | cut -d ' ' -f 1) || return 75
    mkdir -p "$(dirname "$response_path")"
    if [ -e "$response_path" ] || [ -L "$response_path" ] ||
        [ -e "${response_path}.sha256" ] || [ -L "${response_path}.sha256" ] ||
        [ -e "${response_path}.http-status" ] || [ -L "${response_path}.http-status" ]; then
        log "capture_event=checkpoint_resume_rejected reason=response_path_already_exists path=$response_path"
        return 73
    fi
    local temporary_path
    temporary_path=$(mktemp "$(dirname "$response_path")/.checkpoint-resume.XXXXXXXX") || return 1
    local response_http_status=""
    log "capture_event=checkpoint_resume_started capability_id=$capability_id source_run_id=$source_run_id"
    if response_http_status=$(curl --fail-with-body --silent --show-error --connect-timeout 10 --max-time "${MARKETHUB_CAPTURE_TIMEOUT_SECONDS:-3600}" \
        -X POST "$MARKETHUB_BASE_URL$MARKETHUB_CHECKPOINT_RESUME_ENDPOINT?source_run_id=$source_run_id" \
        -o "$temporary_path" --write-out '%{http_code}'); then
        :
    else
        status=$?
        local http_status_path="${response_path}.http-status"
        printf '%s\n' "$response_http_status" > "$http_status_path"
        if [ -s "$temporary_path" ]; then
            mv -T -- "$temporary_path" "$response_path"
            local failed_digest_path="${response_path}.sha256"
            local failed_digest_temporary_path
            failed_digest_temporary_path=$(mktemp "$(dirname "$failed_digest_path")/.checkpoint-resume-digest.XXXXXXXX") || return 1
            sha256sum < "$response_path" > "$failed_digest_temporary_path"
            mv -T -- "$failed_digest_temporary_path" "$failed_digest_path"
            log "capture_event=checkpoint_resume_failed capability_id=$capability_id source_run_id=$source_run_id reason=curl_exit_$status http_status=$response_http_status response=$response_path digest=$failed_digest_path"
        else
            rm -f -- "$temporary_path"
            log "capture_event=checkpoint_resume_failed capability_id=$capability_id source_run_id=$source_run_id reason=curl_exit_$status http_status=$response_http_status"
        fi
        return "$status"
    fi
    mv -T -- "$temporary_path" "$response_path"
    local digest_path="${response_path}.sha256"
    local http_status_path="${response_path}.http-status"
    printf '%s\n' "$response_http_status" > "$http_status_path"
    local digest_temporary_path
    digest_temporary_path=$(mktemp "$(dirname "$digest_path")/.checkpoint-resume-digest.XXXXXXXX") || return 1
    sha256sum < "$response_path" > "$digest_temporary_path"
    mv -T -- "$digest_temporary_path" "$digest_path"
    if [ -L "$MARKETHUB_DUE_CAPTURE_PENDING_PATH" ] || [ ! -f "$MARKETHUB_DUE_CAPTURE_PENDING_PATH" ] ||
        [ "$(sha256sum < "$MARKETHUB_DUE_CAPTURE_PENDING_PATH" | cut -d ' ' -f 1)" != "$marker_digest" ]; then
        log "capture_event=checkpoint_resume_failed capability_id=$capability_id source_run_id=$source_run_id reason=due_owner_marker_changed response=$response_path digest=$digest_path"
        return 75
    fi
    if "$MARKETHUB_PYTHON" - "$response_path" "$capability_id" "$source_run_id" <<'PY'
import json
import sys
from pathlib import Path

payload = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
if not isinstance(payload, dict):
    raise SystemExit("checkpoint resume response is not an object")
detail = payload.get("detail_json")
detail = detail if isinstance(detail, dict) else {}
source_run_id = payload.get("source_run_id", detail.get("source_run_id", detail.get("resume_source_run_id")))
if payload.get("capability_id") != sys.argv[2] or source_run_id != int(sys.argv[3]):
    raise SystemExit("checkpoint resume response identity mismatch")
if payload.get("status") not in {"partial", "success"}:
    raise SystemExit(f"checkpoint resume returned non-terminal status: {payload}")
PY
    then
        :
    else
        status=$?
        log "capture_event=checkpoint_resume_failed capability_id=$capability_id source_run_id=$source_run_id reason=invalid_response response=$response_path digest=$digest_path"
        return "$status"
    fi
    log "capture_event=checkpoint_resume_completed capability_id=$capability_id source_run_id=$source_run_id response=$response_path digest=$digest_path marker_unchanged=true"
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    if [ "${1:-}" = "--resume-capture-checkpoint" ]; then
        if [ "$#" -ne 4 ]; then
            log "capture_event=checkpoint_resume_rejected reason=invalid_arguments"
            exit 64
        fi
        mkdir -p "$(dirname "$MARKETHUB_GLOBAL_UPDATE_LOCK_PATH")"
        exec {resume_lock_fd}>"$MARKETHUB_GLOBAL_UPDATE_LOCK_PATH"
        if ! flock -n "$resume_lock_fd"; then
            log "capture_event=checkpoint_resume_blocked reason=global_update_lock_busy"
            exit 75
        fi
        resume_capture_checkpoint "$2" "$3" "$4"
        exit $?
    fi
    if [ "${1:-}" = "--recover-due-owner" ]; then
        mkdir -p "$(dirname "$MARKETHUB_GLOBAL_UPDATE_LOCK_PATH")"
        exec {recovery_lock_fd}>"$MARKETHUB_GLOBAL_UPDATE_LOCK_PATH"
        if ! flock -n "$recovery_lock_fd"; then
            log "capture_event=due_owner_recovery_blocked reason=global_update_lock_busy"
            exit 75
        fi
        recover_due_owner
    else
        mkdir -p "$LOG_ROOT"
        main 2>&1 | tee -a "$LOG_PATH"
    fi
fi
