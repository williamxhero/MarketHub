#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUNTIME_ROOT="${MARKETHUB_RUNTIME_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
ENV_PATH="${MARKETHUB_ENV_PATH:-$RUNTIME_ROOT/env/markethub.env}"

# A health wrapper sourcing the recovery functions already has its locked
# configuration. A child process must not silently switch away from it.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    declare -A requested=()
    for key in MARKETHUB_INHERITED_UPDATE_FD MARKETHUB_RUNTIME_ROOT MARKETHUB_DATA_UPDATE_ROOT MARKETHUB_GLOBAL_UPDATE_LOCK_PATH MARKETHUB_DUE_CAPTURE_PENDING_PATH \
        MARKETHUB_CAPTURE_ENDPOINT MARKETHUB_REQUIRE_DUE_CAPTURE_SUCCESS MARKETHUB_ENABLE_ASYNC_DUE_CAPTURE \
        MARKETHUB_ENABLE_FAILED_OWNER_SEAL MARKETHUB_REQUIRED_CAPTURE_CAPABILITIES \
        MARKETHUB_CHECKPOINT_RESUME_ENDPOINT; do
        if [[ -v "$key" ]]; then requested[$key]="${!key}"; fi
    done
    if [[ -f "$ENV_PATH" ]]; then
        set -a
        . "$ENV_PATH"
        set +a
    elif [[ -n "${MARKETHUB_ENV_PATH:-}" ]]; then
        echo "MARKETHUB_ENV_PATH does not name a file: $ENV_PATH" >&2
        exit 64
    fi
    for key in "${!requested[@]}"; do
        if [[ "${!key-}" != "${requested[$key]}" ]]; then
            echo "Conflicting $key in $ENV_PATH" >&2
            exit 64
        fi
    done
    RUNTIME_ROOT="${MARKETHUB_RUNTIME_ROOT:-$RUNTIME_ROOT}"
    [[ "$RUNTIME_ROOT" == /* ]] || exit 64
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
MARKETHUB_REQUIRED_CAPTURE_RETRIES="${MARKETHUB_REQUIRED_CAPTURE_RETRIES:-2}"
MARKETHUB_REQUIRED_CAPTURE_RETRY_DELAY_SECONDS="${MARKETHUB_REQUIRED_CAPTURE_RETRY_DELAY_SECONDS:-300}"
MARKETHUB_ENABLE_ASYNC_DUE_CAPTURE="${MARKETHUB_ENABLE_ASYNC_DUE_CAPTURE:-0}"
MARKETHUB_ENABLE_FAILED_OWNER_SEAL="${MARKETHUB_ENABLE_FAILED_OWNER_SEAL:-0}"
MARKETHUB_REQUIRED_CAPTURE_FAILED=0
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

check_owner_lock() {
    local path=$1
    [[ ! -L "$path" && ( ! -e "$path" || -f "$path" ) ]] &&
        [[ ! "$path" -ef "${MARKETHUB_DUE_CAPTURE_PENDING_PATH:-}" ]] &&
        [[ ! "$path" -ef "$RUNTIME_ROOT/data-update/pending-required-owner" ]] &&
        [[ ! -e "$path" || "$(stat -c %h -- "$path")" == 1 ]]
}

acquire_update_lock() {
    local path="$MARKETHUB_GLOBAL_UPDATE_LOCK_PATH" marker="${MARKETHUB_DUE_CAPTURE_PENDING_PATH:-}"
    local canonical="$RUNTIME_ROOT/data-update/pending-due-owner"
    [[ "$path" == /* && "$RUN_ROOT" == /* ]] || return 64
    # Bash -e cannot distinguish an absent owner from an inaccessible directory.
    "$MARKETHUB_PYTHON" -I -S - "$RUNTIME_ROOT/data-update" "$RUN_ROOT" <<'PY' || return 64
import os
import sys

for root in set(sys.argv[1:]):
    try:
        os.lstat(os.path.join(root, "pending-required-owner"))
    except FileNotFoundError:
        if os.path.islink(root) and not os.path.isdir(root):
            raise SystemExit("invalid data update directory")
PY
    if [[ "$1" == recovery ]]; then
        [[ -f "$marker" && ! -L "$marker" ]] || return 75
        if [[ -e "$canonical" || -L "$canonical" ]]; then
            [[ ! -L "$canonical" && "$marker" -ef "$canonical" ]] || return 75
        fi
    fi
    local lock_path required_path pending
    lock_path=$(realpath -m -- "$path") || return 75
    for pending in "$canonical" "$marker"; do
        [[ -n "$pending" ]] || continue
        required_path=$(realpath -m -- "$pending") || return 75
        [[ "$lock_path/" != "$required_path/"* && ! "$path" -ef "$pending" ]] || return 75
    done
    for pending in "$RUNTIME_ROOT/data-update/pending-required-owner" "$RUN_ROOT/pending-required-owner"; do
        if [[ -e "$pending" || -L "$pending" ]]; then
            log "capture_event=recovery_blocked reason=previous_required_owner_unknown"
            return 75
        fi
        required_path=$(realpath -m -- "$pending") || return 75
        [[ "$lock_path/" != "$required_path/"* ]] || return 75
    done
    mkdir -p -- "$(dirname -- "$path")" || return 75
    check_owner_lock "$path" || return 75
    # A wrapper holds this open file description through health and publication.
    # Reacquire on the same descriptor. A descriptor number alone is not ownership.
    if [[ "$1" == normal && -n "${MARKETHUB_INHERITED_UPDATE_FD:-}" ]]; then
        update_lock_fd="$MARKETHUB_INHERITED_UPDATE_FD"
        [[ "$update_lock_fd" =~ ^[0-9]+$ && "$path" -ef "/proc/$BASHPID/fd/$update_lock_fd" ]] || return 75
    else
        exec {update_lock_fd}>>"$path" || return 75
    fi
    flock -n "$update_lock_fd" || return 75
    check_owner_lock "$path" && [[ "$path" -ef "/proc/$BASHPID/fd/$update_lock_fd" ]] || return 75
}

preprocess() {
    mkdir -p "$RESULT_DIR"
    test -x "$MARKETHUB_PYTHON"
    curl --disable --globoff --fail --silent --show-error --connect-timeout 10 --max-time 30 "$MARKETHUB_BASE_URL/api/health" >/dev/null
}

required_capture_result() {
    "$MARKETHUB_PYTHON" - "$1" "$2" "$3" <<'PY'
import json
from pathlib import Path
import sys

def unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def reject_constant(value):
    raise ValueError(value)


path, http, capability_id = sys.argv[1:]
try:
    payload = json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=unique_keys, parse_constant=reject_constant)
except (OSError, ValueError):
    payload = None
if not isinstance(payload, dict):
    print("unknown")
elif http != "200" and any(key in payload for key in ("id", "status", "capability_id")):
    print("unknown")
elif http == "503" and payload.get("code") == "CAPTURE_POLICY_UNAVAILABLE":
    print("policy_unavailable")
elif http == "404" and payload.get("code") == "UNKNOWN_RESOURCE" and (
    payload.get("message") == f"未知 capture 策略: {capability_id}"
):
    print("policy_missing")
elif http == "200" and "code" not in payload and payload.get("capability_id") == capability_id and (
    type(payload.get("id")) is int and 0 < payload["id"] < 2**63
) and payload.get("status") in ("success", "partial", "failed", "skipped"):
    print(payload["status"], payload["id"])
else:
    print("unknown")
PY
}

core_execute() {
    local capability_id
    local capture_path
    local attempt_path
    local attempt
    local max_attempts
    local retry_delay
    local status
    local reason

    # Direct synchronous callers need the same durable, cross-run proof as the wrapper.
    if [[ "$MARKETHUB_ENABLE_ASYNC_DUE_CAPTURE" == 1 && "${MARKETHUB_REQUIRE_DUE_CAPTURE_SUCCESS:-}" == 1 ]]; then
        MARKETHUB_DUE_CAPTURE_PENDING_PATH="${MARKETHUB_DUE_CAPTURE_PENDING_PATH:-$RUNTIME_ROOT/data-update/pending-due-owner}"
    fi
    if [ -n "${MARKETHUB_DUE_CAPTURE_PENDING_PATH:-}" ] &&
        { [ "$MARKETHUB_ENABLE_ASYNC_DUE_CAPTURE" != 1 ] ||
            [ "$MARKETHUB_CAPTURE_ENDPOINT" != /api/admin/capture/run-due ] ||
            [ "${MARKETHUB_REQUIRE_DUE_CAPTURE_SUCCESS:-}" != 1 ]; }; then
        log "capture_event=invalid_due_owner_configuration"
        return 64
    fi

    local REQUIRED_CAPTURE_OWNER="$RUNTIME_ROOT/data-update/pending-required-owner"
    local http_code result outcome capture_run_id
    local -a required_capabilities
    local pending
    for pending in "$REQUIRED_CAPTURE_OWNER" "$RUN_ROOT/pending-required-owner" \
        "$RUNTIME_ROOT/data-update/pending-due-owner" "${MARKETHUB_DUE_CAPTURE_PENDING_PATH:-}"; do
        if [[ -e "$pending" || -L "$pending" ]]; then
            log "capture_event=required_blocked reason=previous_owner_unknown path=$pending"
            return 75
        fi
    done
    mkdir -p -- "$RUNTIME_ROOT/data-update"
    IFS=',' read -r -a required_capabilities <<< "$MARKETHUB_REQUIRED_CAPTURE_CAPABILITIES"
    max_attempts="$MARKETHUB_REQUIRED_CAPTURE_RETRIES"
    retry_delay="$MARKETHUB_REQUIRED_CAPTURE_RETRY_DELAY_SECONDS"
    if ! [[ "$max_attempts" =~ ^[1-9][0-9]{0,17}$ ]]; then
        log "无效的 MARKETHUB_REQUIRED_CAPTURE_RETRIES=$max_attempts"
        return 64
    fi
    if ! [[ "$retry_delay" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
        log "无效的 MARKETHUB_REQUIRED_CAPTURE_RETRY_DELAY_SECONDS=$retry_delay"
        return 64
    fi
    local -A seen_capabilities=() seen_runs=()
    local -a requested_capabilities=()
    if [[ "$MARKETHUB_REQUIRED_CAPTURE_CAPABILITIES" == *$'\n'* || "$MARKETHUB_REQUIRED_CAPTURE_CAPABILITIES" == *, ]]; then
        return 64
    fi
    for capability_id in "${required_capabilities[@]}"; do
        if ! [[ "$capability_id" =~ ^[[:blank:]]*([A-Za-z0-9_][A-Za-z0-9_.-]*)[[:blank:]]*$ ]]; then
            return 64
        fi
        capability_id="${BASH_REMATCH[1]}"
        [[ ! -v "seen_capabilities[$capability_id]" ]] || return 64
        seen_capabilities[$capability_id]=1
        requested_capabilities+=("$capability_id")
    done
    for capability_id in "${requested_capabilities[@]}"; do
        capture_path="$RESULT_DIR/$RUN_ID.required-$capability_id.json"
        log "capture_event=required_started capability_id=$capability_id max_attempts=$max_attempts timeout_seconds=${MARKETHUB_REQUIRED_CAPTURE_TIMEOUT_SECONDS:-3600}"
        for ((attempt = 1; attempt <= max_attempts; attempt++)); do
            if ! mkdir -- "$REQUIRED_CAPTURE_OWNER"; then
                log "capture_event=required_blocked reason=required_owner_unavailable path=$REQUIRED_CAPTURE_OWNER"
                return 75
            fi
            attempt_path=$(mktemp -- "$capture_path.attempt-$attempt.XXXXXXXX")
            printf 'capability_id=%s\nstarted_at=%s\nattempt_path=%s\n' "$capability_id" \
                "$(date -u '+%FT%TZ')" "$attempt_path" > "$REQUIRED_CAPTURE_OWNER/request"
            log "capture_event=required_attempt capability_id=$capability_id attempt=$attempt/$max_attempts"
            status=0
            http_code=$(curl --disable --globoff --fail-with-body --silent --show-error --write-out '%{http_code}' \
                --connect-timeout 10 --max-time "${MARKETHUB_REQUIRED_CAPTURE_TIMEOUT_SECONDS:-3600}" \
                -X POST "$MARKETHUB_BASE_URL/api/admin/capture-runs/$capability_id" \
                -o "$attempt_path") || status=$?
            outcome=unknown
            printf 'http_status=%s\ncurl_exit=%s\n' "$http_code" "$status" > "$attempt_path.transport"
            if [[ ( "$status" == 0 && "$http_code" == 200 ) ||
                  ( "$status" == 22 && ( "$http_code" == 404 || "$http_code" == 503 ) ) ]]; then
                result=$(required_capture_result "$attempt_path" "$http_code" "$capability_id")
                read -r outcome capture_run_id <<< "$result"
                if [[ -n "$capture_run_id" ]]; then
                    if [[ -v "seen_runs[$capture_run_id]" ]]; then
                        outcome=unknown
                    else
                        seen_runs[$capture_run_id]=1
                    fi
                fi
            elif [ "$status" -eq 7 ] && [ "$http_code" = "000" ]; then
                outcome=connect_failed
            fi
            case "$outcome" in
                success)
                    # Preserve every attempt, including same-second invocations.
                    local summary_path
                    summary_path=$(mktemp -- "$capture_path.XXXXXXXX")
                    cp -- "$attempt_path" "$summary_path"
                    mv -T -- "$summary_path" "$capture_path"
                    ;;
                partial|failed|skipped)
                    status=1
                    reason="capture_status_$outcome"
                    ;;
                policy_missing|policy_unavailable)
                    reason="capture_$outcome"
                    ;;
                connect_failed)
                    reason="$outcome"
                    ;;
                *)
                    # A recent run row without a request ID cannot prove who owns this POST.
                    curl --disable --globoff --fail --silent --show-error --connect-timeout 5 --max-time 10 --get \
                        --data-urlencode "capability_id=$capability_id" --data-urlencode 'limit=20' \
                        "$MARKETHUB_BASE_URL/api/admin/capture-runs" \
                        -o "$REQUIRED_CAPTURE_OWNER/recent-runs.json" || true
                    [ "$status" -ne 0 ] || status=1
                    log "capture_event=required_failed capability_id=$capability_id reason=required_owner_unknown http_status=$http_code curl_exit=$status attempt=$attempt/$max_attempts path=$REQUIRED_CAPTURE_OWNER"
                    return "$status"
                    ;;
            esac
            mv -T -- "$REQUIRED_CAPTURE_OWNER/request" "$attempt_path.request"
            rmdir -- "$REQUIRED_CAPTURE_OWNER"
            if [ "$outcome" = "success" ]; then
                log "capture_event=required_completed capability_id=$capability_id capture_run_id=$capture_run_id"
                log "capture_event=required_completed capability_id=$capability_id attempt=$attempt/$max_attempts"
                break
            fi
            log "capture_event=required_failed capability_id=$capability_id reason=$reason http_status=$http_code attempt=$attempt/$max_attempts"
            if [ "$outcome" = "policy_missing" ] || [ "$attempt" -eq "$max_attempts" ]; then
                MARKETHUB_REQUIRED_CAPTURE_FAILED=1
                break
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
            local capture_url="$MARKETHUB_BASE_URL$MARKETHUB_CAPTURE_ENDPOINT"
            if [ -n "${MARKETHUB_DUE_CAPTURE_PENDING_PATH:-}" ]; then
                local owner_dir
                owner_dir=$(dirname "$MARKETHUB_DUE_CAPTURE_PENDING_PATH")
                mkdir -p "$owner_dir"
                receipt_dir=$(mktemp -d "$owner_dir/due-owner.XXXXXXXXXX")
                printf '%s\n' "${receipt_dir##*/}" > "$receipt_dir/owner"
                ln -T -- "$receipt_dir/owner" "$MARKETHUB_DUE_CAPTURE_PENDING_PATH"
                RESULT_PATH="$receipt_dir/response.tmp"
                capture_url+="?due_owner=${receipt_dir##*/}"
                if [ -n "${MARKETHUB_DUE_CAPTURE_BUDGET_SECONDS:-}" ]; then
                    capture_url+="&max_duration_seconds=${MARKETHUB_DUE_CAPTURE_BUDGET_SECONDS}"
                fi
            elif [ -n "${MARKETHUB_DUE_CAPTURE_BUDGET_SECONDS:-}" ]; then
                capture_url+="?max_duration_seconds=${MARKETHUB_DUE_CAPTURE_BUDGET_SECONDS}"
            fi
            local response_status
            status=0
            response_status=$(curl --disable --globoff --fail-with-body --silent --show-error --connect-timeout 10 \
                --max-time "${MARKETHUB_CAPTURE_TIMEOUT_SECONDS:-60}" -X POST "$capture_url" \
                -o "$RESULT_PATH" --write-out '%{http_code}') || status=$?
            if [ -n "$receipt_dir" ]; then
                printf '%s\n' "$response_status" > "$receipt_dir/http-status"
            fi
            if (( status != 0 )) || [[ ! "$response_status" =~ ^2[0-9]{2}$ ]]; then
                log "capture_event=due_enqueue_failed endpoint=$MARKETHUB_CAPTURE_ENDPOINT curl_exit=$status http_status=$response_status"
                (( status != 0 )) || status=22
                return "$status"
            fi
            if [ -n "$receipt_dir" ]; then
                # Neither a redirect nor a partial transport may leave a completion receipt.
                save_once "$RESULT_PATH" "$receipt_dir/response.json"
                RESULT_PATH="$receipt_dir/response.json"
                # Only publish a recoverable completion proof after checking this
                # response against every required attempt, including failed retries.
                # A complete terminal response is safe to archive even when one
                # capability failed. The caller reports that failure after the
                # owner receipt is cleared, allowing the next timer to retry.
                local validated_digest
                validated_digest=$(validate_capture_response terminal "$RESULT_PATH" "${receipt_dir##*/}" "$MARKETHUB_BASE_URL" "${!seen_runs[@]}") || return 75
                [[ "$validated_digest" =~ ^[0-9a-f]{64}$ ]] || return 75
                printf '%s  -\n' "$validated_digest" > "$receipt_dir/response-complete.tmp"
                save_once "$receipt_dir/response-complete.tmp" "$receipt_dir/response-complete"
            fi
            ;;
        *)
            log "invalid MARKETHUB_ENABLE_ASYNC_DUE_CAPTURE=$MARKETHUB_ENABLE_ASYNC_DUE_CAPTURE"
            return 64
            ;;
    esac
}

# Both files are on the same filesystem. A racing destination must survive.
save_once() {
    ln -T -- "$1" "$2" && rm -- "$1"
}

validate_capture_response() {
    "$MARKETHUB_PYTHON" - "$@" <<'PY'
import json
import re
import subprocess
import sys
from datetime import datetime
from hashlib import sha256
from pathlib import Path


def unique_fields(items):
    result = dict(items)
    if len(result) != len(items):
        raise SystemExit("duplicate capture response field")
    return result


def reject_constant(value):
    raise SystemExit("invalid JSON number: " + value)


def run_identity(row):
    if not isinstance(row, dict) or "code" in row or type(row.get("id")) is not int or not 0 < row["id"] < 2**63:
        raise SystemExit("missing or invalid capture run id")
    return row["id"], capability_name(row)


def capability_name(row):
    capability = row.get("capability_id")
    if not isinstance(capability, str) or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", capability):
        raise SystemExit("invalid capture capability")
    return capability


def budget_deferral(row):
    # QuoteMux stops dispatching at the deadline. These entries have no ledger row.
    if not isinstance(row, dict) or row.get("reason") != "due_pass_budget_exhausted":
        return False
    if set(row) != {"capability_id", "planned_time", "status", "reason"} or row["status"] != "partial":
        raise SystemExit("invalid budget deferral")
    try:
        planned = datetime.fromisoformat(row["planned_time"])
    except (TypeError, ValueError):
        raise SystemExit("invalid deferred capture time")
    if planned.tzinfo is not None or planned.isoformat() != row["planned_time"]:
        raise SystemExit("unexpected deferred capture time")
    return True


def verify_member_resume(row, expected_capability, source_id):
    run_id, capability = run_identity(row)
    if (capability != expected_capability or run_id <= source_id or set(row) != {
            "id", "capability_id", "status", "planned_time", "started_at", "finished_at",
            "row_count", "coverage_count", "error_message", "detail_json"}):
        raise SystemExit("checkpoint resume response identity mismatch")
    for key in ("row_count", "coverage_count"):
        if type(row[key]) is not int or row[key] < 0:
            raise SystemExit("invalid checkpoint row count")
    try:
        planned, started, finished = (datetime.strptime(row[key], "%Y-%m-%d %H:%M:%S")
                                      for key in ("planned_time", "started_at", "finished_at"))
    except (TypeError, ValueError):
        raise SystemExit("invalid checkpoint timestamp")
    if finished < started or any(
            stamp.isoformat(" ") != row[key] for key, stamp in
            (("planned_time", planned), ("started_at", started), ("finished_at", finished))):
        raise SystemExit("inconsistent checkpoint timestamps")

    # Accept only the terminal detail produced by a named window. A scheduled
    # deadline stop or an in-flight progress update cannot confirm this POST.
    detail = row["detail_json"]
    links = ("source_run_id", "resume_source_run_id", "checkpoint_source_run_id")
    counts = ("request_total", "request_start_index", "request_next_index", "request_limit", "completed_request_count")
    if (not isinstance(detail, dict) or set(detail) != {
            *links, *counts, "phase", "mode", "checkpoint_window", "request_manifest_sha256",
            "partial_batches", "failed_batches"}
            or detail["mode"] != "scheduled" or detail["phase"] != "后处理"
            or detail["checkpoint_window"] is not True or detail["failed_batches"] != []
            or any(type(detail[key]) is not int or detail[key] != source_id for key in links)):
        raise SystemExit("invalid named checkpoint receipt")
    # QuoteMux binds the manifest and starting index to the stored source run.
    digest = detail["request_manifest_sha256"]
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise SystemExit("invalid checkpoint manifest digest")
    total, start, end, limit, completed = (detail[key] for key in counts)
    if (any(type(detail[key]) is not int for key in counts)
            or not 0 < start < end <= total or end != min(start + limit, total)
            or completed != end - start):
        raise SystemExit("inconsistent checkpoint progress")
    partial = detail["partial_batches"]
    if end == total:
        if row["status"] != "success" or partial != [] or row["error_message"] != "":
            raise SystemExit("invalid final checkpoint receipt")
    elif (row["status"] != "partial" or row["error_message"] != "存在未解决数据缺口"
          or partial != [{"checkpoint": "pending", "next_request_index": end, "request_total": total}]
          or type(partial[0]["next_request_index"]) is not int or type(partial[0]["request_total"]) is not int):
        raise SystemExit("invalid pending checkpoint receipt")


def verify_concept_quote_terminal(row, owner, base_url):
    detail = row.get("detail_json")
    if not isinstance(detail, dict) or detail.get("due_capture_owner") != owner:
        raise SystemExit("概念日行情回执与当前待办标记不匹配")
    if row.get("status") == "failed":
        planned_time = row.get("planned_time")
        if not isinstance(planned_time, str):
            raise SystemExit("失败终态缺少计划时点")
        endpoint = f"{base_url}/api/admin/capture-runs/{row['id']}/failed-terminal?due_owner={owner}&planned_time={planned_time.replace(' ', '%20')}"
    else:
        endpoint = f"{base_url}/api/admin/capture-runs/{row['id']}/terminal?due_owner={owner}"
    try:
        result = subprocess.run(
            ["curl", "--disable", "--globoff", "--fail", "--silent", "--connect-timeout", "5",
             "--max-time", "10", "--header", "Cache-Control: no-cache",
             "--write-out", "\n%{http_code}", endpoint],
            capture_output=True, timeout=12, check=True,
        )
        content, status = result.stdout.rsplit(b"\n", 1)
        if status != b"200":
            raise ValueError("unexpected HTTP response")
        ledger = json.loads(content.decode("utf-8"), object_pairs_hook=unique_fields, parse_constant=reject_constant)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise SystemExit("无法核对概念日行情账本终态")
    # Python considers True == 1 and False == 0 even inside nested dicts.
    if json.dumps(ledger, sort_keys=True, allow_nan=False) != json.dumps(row, sort_keys=True, allow_nan=False):
        raise SystemExit("概念日行情回执与已提交的终态不一致")


mode = sys.argv[1]
raw = Path(sys.argv[2]).read_bytes()
if mode in ("due", "recover") and Path(sys.argv[3]).read_bytes() != (sha256(raw).hexdigest() + "  -\n").encode():
    raise SystemExit("due response digest mismatch")
payload = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields, parse_constant=reject_constant)
if mode == "resume":
    verify_member_resume(payload, sys.argv[3], int(sys.argv[4]))
elif mode == "failed":
    run_id, capability = run_identity(payload)
    expected_owner = sys.argv[3]
    expected_id = None if sys.argv[4] == "any" else int(sys.argv[4])
    detail = payload.get("detail_json")
    if not isinstance(detail, dict):
        raise SystemExit("invalid failed terminal detail")
    counts = tuple(detail.get(key) for key in (
        "request_total", "request_start_index", "request_next_index", "completed_request_count"
    ))
    if ((expected_id is not None and run_id != expected_id) or capability != "concepts.quotes.daily"
            or payload.get("status") != "failed" or detail.get("mode") != "scheduled"
            or detail.get("due_capture_owner") != expected_owner
            or not all(type(value) is int for value in counts)
            or counts[0] <= 0 or counts[1] != 0 or counts[2] != counts[0] or counts[3] != counts[0]
            or not isinstance(detail.get("failed_batches"), list) or not detail["failed_batches"]
            or not isinstance(payload.get("error_message"), str) or payload["error_message"] == ""):
        raise SystemExit("failed terminal response identity or completeness mismatch")
    planned_time = payload.get("planned_time")
    if (not isinstance(planned_time, str)
            or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}", planned_time)):
        raise SystemExit("failed terminal response has invalid planned time")
    print(f"{run_id}\t{planned_time}")
elif mode == "async" and isinstance(payload, dict):
    if payload.get("accepted") is not True:
        raise SystemExit("到期采集异步请求未被接受")
    print(f"capture_event=due_enqueued accepted=true detail={json.dumps(payload, ensure_ascii=False, sort_keys=True)}")
elif mode in ("sync", "due", "terminal", "recover") and isinstance(payload, list):
    if not payload and mode not in ("terminal", "recover"):
        raise SystemExit("同步到期采集没有运行项")
    dispatched = []
    deferred = set()
    for row in payload:
        if mode in ("terminal", "recover") and budget_deferral(row):
            deferred.add(capability_name(row))
        elif deferred:
            raise SystemExit("capture after due pass deadline")
        else:
            dispatched.append(row)
    identities = [run_identity(row) for row in dispatched]
    if mode in ("sync", "terminal") and set(sys.argv[5:] if mode == "terminal" else sys.argv[3:]).intersection(str(i) for i, _ in identities):
        raise SystemExit("required and due capture reused a run ID")
    if len({i for i, _ in identities}) != len(dispatched) or len(deferred | {c for _, c in identities}) != len(payload):
        raise SystemExit("duplicate due capture identity")
    if mode in ("terminal", "recover"):
        if any(row.get("status") not in ("success", "partial", "failed", "skipped") for row in payload):
            raise SystemExit("到期采集终态无效")
        owner, base_url = sys.argv[4:6] if mode == "recover" else sys.argv[3:5]
        for row in dispatched:
            if row["capability_id"] == "concepts.quotes.daily":
                detail = row.get("detail_json")
                if not isinstance(detail, dict) or detail.get("due_capture_owner") != owner:
                    raise SystemExit("概念日行情终态与当前待办标记不匹配")
                if row.get("status") in ("success", "failed"):
                    verify_concept_quote_terminal(row, owner, base_url)
        if Path(sys.argv[2]).read_bytes() != raw:
            raise SystemExit("due response changed during ledger validation")
        if mode == "terminal":
            print(sha256(raw).hexdigest())
        else:
            print("completed" if payload and not deferred and all(row["status"] == "success" for row in payload) else "terminal")
        raise SystemExit(0)
    elif any(row.get("status") != "success" for row in payload):
        raise SystemExit("到期采集未完全成功")
    if mode == "due":
        for row in payload:
            if row["capability_id"] == "concepts.quotes.daily":
                verify_concept_quote_terminal(row, sys.argv[4], sys.argv[5])
    if deferred or not payload:
        print(f"due_capture_completed=false runs={len(dispatched)} deferred={len(deferred)}")
    else:
        print(f"due_capture_completed=true runs={len(payload)}")
else:
    raise SystemExit("到期采集接口返回值无效")
PY
}

recover_due_owner() (
    local marker="${MARKETHUB_DUE_CAPTURE_PENDING_PATH:-}" archive_lock owner evidence
    [[ -f "$marker" && ! -L "$marker" ]] || return 75
    archive_lock="$marker.archive.lock"
    check_owner_lock "$archive_lock" || return 75
    exec {archive_lock_fd}>>"$archive_lock" || return 75
    flock -n "$archive_lock_fd" || return 75
    check_owner_lock "$archive_lock" && [[ "$archive_lock" -ef "/proc/$BASHPID/fd/$archive_lock_fd" ]] || return 75
    IFS= read -r owner < "$marker" || return 75
    [[ "$owner" =~ ^due-owner\.[A-Za-z0-9]{10}$ ]] || return 75
    local expected_dir
    expected_dir="$(dirname -- "$marker")/$owner"
    [[ -z "$receipt_dir" || "$receipt_dir" == "$expected_dir" ]] || return 75
    receipt_dir="$expected_dir"
    [[ ! -L "$receipt_dir" && ! -L "$receipt_dir/owner" && "$receipt_dir/owner" -ef "$marker" &&
       "$(stat -c %h -- "$marker")" == 2 ]] || return 75
    printf '%s\n' "$owner" | cmp -s - "$marker" || return 75
    for evidence in "$receipt_dir/response.json" "$receipt_dir/response-complete"; do
        [[ -f "$evidence" && ! -L "$evidence" && "$(stat -c %h -- "$evidence")" == 1 ]] || return 75
    done
    local response_digest
    response_digest=$(sha256sum < "$receipt_dir/response.json") || return 75
    response_digest=${response_digest%% *}
    printf '%s  -\n' "$response_digest" | cmp -s - "$receipt_dir/response-complete" || return 75
    # Legacy completed responses predate the status sidecar.
    evidence="$receipt_dir/http-status"
    if [[ -e "$evidence" || -L "$evidence" ]]; then
        [[ -f "$evidence" && ! -L "$evidence" && "$(stat -c %h:%s -- "$evidence")" == 1:4 &&
           "$(cat -- "$evidence")" =~ ^2[0-9]{2}$ ]] || return 75
    fi
    # Classify only the digest-bound response. A failed ledger read is never
    # evidence of a failed capture and must leave the marker for a later retry.
    local outcome
    outcome=$(validate_capture_response recover "$receipt_dir/response.json" "$receipt_dir/response-complete" \
        "$owner" "$MARKETHUB_BASE_URL") || return 75
    [[ "$outcome" == completed || "$outcome" == terminal ]] || return 75
    for evidence in "$receipt_dir/response.json" "$receipt_dir/response-complete"; do
        [[ -f "$evidence" && ! -L "$evidence" && "$(stat -c %h -- "$evidence")" == 1 ]] || return 75
    done
    printf '%s  -\n' "$response_digest" | cmp -s - "$receipt_dir/response-complete" || return 75
    [[ "$(sha256sum < "$receipt_dir/response.json")" == "$response_digest  -" ]] || return 75
    if [[ "$outcome" == terminal ]]; then
        [[ ! -L "$marker" && "$receipt_dir/owner" -ef "$marker" ]] || return 75
        save_once "$marker" "$receipt_dir/terminal-owner" || return 75
        log "capture_event=due_owner_recovered result=terminal_failure response=$receipt_dir/response.json"
        return 0
    fi
    [[ ! -L "$marker" && "$receipt_dir/owner" -ef "$marker" ]] || return 75
    save_once "$marker" "$receipt_dir/completed-owner" || return 75
    log "capture_event=due_owner_recovered result=$receipt_dir/response.json"
)

seal_failed_due_owner() (
    [[ "${MARKETHUB_ENABLE_FAILED_OWNER_SEAL:-0}" == 1 ]] || {
        log "capture_event=failed_due_owner_seal_rejected reason=feature_disabled"
        return 64
    }
    local marker="${MARKETHUB_DUE_CAPTURE_PENDING_PATH:-}" archive_lock owner receipt_dir evidence bundle
    [[ -f "$marker" && ! -L "$marker" ]] || return 75
    archive_lock="$marker.archive.lock"
    check_owner_lock "$archive_lock" || return 75
    exec {archive_lock_fd}>>"$archive_lock" || return 75
    flock -n "$archive_lock_fd" || return 75
    check_owner_lock "$archive_lock" && [[ "$archive_lock" -ef "/proc/$BASHPID/fd/$archive_lock_fd" ]] || return 75
    exec {owner_fd}<"$marker" || return 75
    local marker_digest
    marker_digest=$(sha256sum < "$marker") || return 75
    IFS= read -r owner < "$marker" || return 75
    [[ "$owner" =~ ^due-owner\.[A-Za-z0-9]{10}$ ]] || return 75
    receipt_dir="$(dirname -- "$marker")/$owner"
    bundle="$receipt_dir/failed-terminal-receipt"
    [[ ! -L "$receipt_dir" && ! -L "$receipt_dir/owner" && "$receipt_dir/owner" -ef "$marker" ]] || return 75
    if [[ -e "$receipt_dir/failed-owner" || -L "$receipt_dir/failed-owner" ]]; then
        [[ ! -L "$receipt_dir/failed-owner" && "$receipt_dir/failed-owner" -ef "$marker" &&
           "$(stat -c %h -- "$marker")" == 3 ]] || return 75
    else
        [[ "$(stat -c %h -- "$marker")" == 2 ]] || return 75
    fi
    printf '%s\n' "$owner" | cmp -s - "$marker" || return 75
    for evidence in "$receipt_dir/failed-terminal-runs.json" "$receipt_dir/failed-terminal-runs.sha256" \
        "$receipt_dir/failed-terminal-runs.http-status" "$receipt_dir/failed-terminal.json" \
        "$receipt_dir/failed-terminal.sha256" "$receipt_dir/failed-terminal.http-status"; do
        [[ ! -e "$evidence" && ! -L "$evidence" ]] || return 73
    done

    local attempt terminal_status curl_status=0 run_id planned_time terminal_file digest_file status_file
    if [[ -e "$bundle" || -L "$bundle" ]]; then
        [[ -d "$bundle" && ! -L "$bundle" ]] || return 75
        terminal_file="$bundle/terminal.json"
        digest_file="$bundle/terminal.sha256"
        status_file="$bundle/terminal.http-status"
    else
        attempt=$(mktemp -d -- "$receipt_dir/.failed-owner-attempt.XXXXXXXX") || return 1
        terminal_status=$(curl --disable --globoff --fail --silent --show-error --connect-timeout 5 --max-time 10 \
            "$MARKETHUB_BASE_URL/api/admin/due-capture-owners/$owner/failed-terminal" \
            -o "$attempt/terminal.json" --write-out '%{http_code}') || curl_status=$?
        printf '%s\n' "$terminal_status" > "$attempt/terminal.http-status"
        if (( curl_status != 0 )) || [[ "$terminal_status" != 200 ]]; then
            log "capture_event=failed_due_owner_seal_blocked reason=terminal_unavailable owner=$owner http_status=$terminal_status evidence=$attempt"
            return 75
        fi
        sha256sum < "$attempt/terminal.json" > "$attempt/terminal.sha256"
        bundle="$receipt_dir/failed-terminal-receipt"
        terminal_file="$attempt/terminal.json"
        digest_file="$attempt/terminal.sha256"
        status_file="$attempt/terminal.http-status"
    fi
    [[ -f "$terminal_file" && ! -L "$terminal_file" && -f "$digest_file" && ! -L "$digest_file" &&
       -f "$status_file" && ! -L "$status_file" && "$(cat -- "$status_file")" == 200 ]] || return 75
    local expected_digest actual_digest
    expected_digest=$(awk 'NR == 1 { print $1 }' "$digest_file") || return 75
    actual_digest=$(sha256sum < "$terminal_file") || return 75
    actual_digest=${actual_digest%% *}
    [[ "$expected_digest" =~ ^[0-9a-f]{64}$ && "$expected_digest" == "$actual_digest" ]] || return 75
    run_id=$(validate_capture_response failed "$terminal_file" "$owner" any) || {
        log "capture_event=failed_due_owner_seal_blocked reason=terminal_invalid owner=$owner http_status=200 evidence=$bundle"
        return 75
    }
    [[ "$run_id" == *$'\t'* ]] || return 75
    planned_time=${run_id#*$'\t'}
    run_id=${run_id%%$'\t'*}
    [[ "$run_id" =~ ^[1-9][0-9]{0,18}$ && "$planned_time" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}\ [0-9]{2}:[0-9]{2}:[0-9]{2}$ ]] || return 75
    local verify_attempt verify_status verify_curl_status=0 verify_run_id verify_digest
    verify_attempt=$(mktemp -d -- "$receipt_dir/.failed-owner-verify.XXXXXXXX") || return 1
    verify_status=$(curl --disable --globoff --fail --silent --show-error --connect-timeout 5 --max-time 10 \
        --get "$MARKETHUB_BASE_URL/api/admin/capture-runs/$run_id/failed-terminal" \
        --data-urlencode "due_owner=$owner" --data-urlencode "planned_time=$planned_time" \
        -o "$verify_attempt/terminal.json" --write-out '%{http_code}') || verify_curl_status=$?
    printf '%s\n' "$verify_status" > "$verify_attempt/terminal.http-status"
    if (( verify_curl_status != 0 )) || [[ "$verify_status" != 200 ]]; then
        log "capture_event=failed_due_owner_seal_blocked reason=planned_terminal_unavailable owner=$owner run_id=$run_id http_status=$verify_status evidence=$verify_attempt"
        return 75
    fi
    sha256sum < "$verify_attempt/terminal.json" > "$verify_attempt/terminal.sha256"
    verify_run_id=$(validate_capture_response failed "$verify_attempt/terminal.json" "$owner" "$run_id") || return 75
    [[ "$verify_run_id" == "$run_id"$'\t'"$planned_time" ]] || return 75
    cmp -s -- "$terminal_file" "$verify_attempt/terminal.json" || return 75
    if [[ -e "$bundle" ]]; then
        [[ -f "$bundle/terminal.json" && ! -L "$bundle/terminal.json" &&
           -f "$bundle/terminal.sha256" && ! -L "$bundle/terminal.sha256" &&
           -f "$bundle/terminal.http-status" && ! -L "$bundle/terminal.http-status" &&
           "$(cat -- "$bundle/terminal.http-status")" == 200 ]] || return 75
        verify_digest=$(sha256sum < "$bundle/terminal.json") || return 75
        verify_digest=${verify_digest%% *}
        [[ "$verify_digest" == "$actual_digest" && "$bundle/terminal.json" -ef "$terminal_file" ]] || return 75
    else
        printf '%s\n' "$run_id" > "$attempt/run-id"
        printf '%s\n' "$planned_time" > "$attempt/planned-time"
        mv -T -- "$attempt" "$bundle" || return 73
        terminal_file="$bundle/terminal.json"
    fi
    rm -rf -- "$verify_attempt" || return 75
    local owner_fd_value marker_links
    owner_fd_value=$(cat "/proc/$BASHPID/fd/$owner_fd") || return 75
    marker_links=2
    [[ ! -e "$receipt_dir/failed-owner" ]] || marker_links=3
    [[ ! -L "$marker" && "$receipt_dir/owner" -ef "$marker" &&
       "$receipt_dir/owner" -ef "/proc/$BASHPID/fd/$owner_fd" &&
       "$owner_fd_value" == "$owner" &&
       "$(stat -c %h -- "$marker")" == "$marker_links" &&
       "$(sha256sum < "$marker")" == "$marker_digest" &&
       "$archive_lock" -ef "/proc/$BASHPID/fd/$archive_lock_fd" ]] || return 75
    check_owner_lock "$archive_lock" || return 75
    if [[ ! -e "$receipt_dir/failed-owner" && ! -L "$receipt_dir/failed-owner" ]]; then
        save_once "$marker" "$receipt_dir/failed-owner" || return 73
    else
        [[ ! -L "$marker" && "$receipt_dir/failed-owner" -ef "$marker" &&
           "$(stat -c %h -- "$marker")" == 3 ]] || return 75
        rm -- "$marker" || return 73
    fi
    [[ ! -e "$marker" && ! -L "$marker" && "$receipt_dir/failed-owner" -ef "$receipt_dir/owner" &&
       "$(stat -c %h -- "$receipt_dir/owner")" == 2 &&
       "$archive_lock" -ef "/proc/$BASHPID/fd/$archive_lock_fd" ]] || return 75
    check_owner_lock "$archive_lock" || return 75
    log "capture_event=failed_due_owner_sealed owner=$owner run_id=$run_id result=$bundle/terminal.json success=false"
)

main() {
    log "预处理：检查 API 和运行环境"
    preprocess
    log "核心执行：运行当前发布依赖并入队到期采集"
    core_execute
    log "后处理：校验采集结果"
    if [ -n "${MARKETHUB_DUE_CAPTURE_PENDING_PATH:-}" ]; then
        recover_due_owner
        validate_capture_response sync "$RESULT_PATH"
    elif [[ "${MARKETHUB_REQUIRE_DUE_CAPTURE_SUCCESS:-}" == 1 ]]; then
        validate_capture_response sync "$RESULT_PATH"
    else
        validate_capture_response async "$RESULT_PATH"
    fi
    if [ "$MARKETHUB_REQUIRED_CAPTURE_FAILED" -ne 0 ]; then
        log "capture_event=required_group_failed retry_semantics=next_timer"
        return 1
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
        ! [[ "$source_run_id" =~ ^[1-9][0-9]{0,18}$ ]] ||
        [[ ${#source_run_id} == 19 && "$source_run_id" > 9223372036854775807 ]]; then
        log "capture_event=checkpoint_resume_rejected reason=invalid_arguments"
        return 64
    fi
    if [ "$capability_id" != "concepts.members" ]; then
        log "capture_event=checkpoint_resume_rejected reason=unsupported_capability capability_id=$capability_id"
        return 64
    fi
    if [[ "$MARKETHUB_CHECKPOINT_RESUME_ENDPOINT" != "/api/admin/capture-runs/concepts.members/resume" ]]; then
        log "capture_event=checkpoint_resume_rejected reason=invalid_endpoint"
        return 64
    fi
    local marker="${MARKETHUB_DUE_CAPTURE_PENDING_PATH:-}"
    if [[ -L "$marker" || ! -f "$marker" || ! -s "$marker" ]]; then
        log "capture_event=checkpoint_resume_rejected reason=due_owner_marker_missing_or_invalid"
        return 75
    fi
    local owner_fd
    exec {owner_fd}<"$marker" || return 75
    marker_digest=$(sha256sum < "$marker") || return 75
    local directory temporary_path response_http_status destination
    local digest_path="${response_path}.sha256" http_status_path="${response_path}.http-status"
    local reserved target absolute
    for reserved in "$RUNTIME_ROOT/data-update/pending-required-owner" "$RUN_ROOT/pending-required-owner" \
        "$RUNTIME_ROOT/data-update/pending-due-owner" "$marker.archive.lock"; do
        reserved=$(realpath -m -- "$reserved") || return 73
        for target in "$response_path" "$digest_path" "$http_status_path"; do
            absolute=$(realpath -m -- "$target") || return 73
            [[ "$absolute/" != "$reserved/"* ]] || return 73
        done
    done
    directory=$(dirname -- "$response_path")
    mkdir -p -- "$directory"
    for destination in "$response_path" "$digest_path" "$http_status_path"; do
        if [[ -e "$destination" || -L "$destination" ]]; then
            log "capture_event=checkpoint_resume_rejected reason=response_path_already_exists path=$destination"
            return 73
        fi
    done
    temporary_path=$(mktemp -d -- "$directory/.checkpoint-resume.XXXXXXXX") || return 1
    log "capture_event=checkpoint_resume_started capability_id=$capability_id source_run_id=$source_run_id"
    response_http_status=$(curl --disable --globoff --fail-with-body --silent --show-error --connect-timeout 10 \
        --max-time "${MARKETHUB_CAPTURE_TIMEOUT_SECONDS:-3600}" -X POST \
        "$MARKETHUB_BASE_URL$MARKETHUB_CHECKPOINT_RESUME_ENDPOINT?source_run_id=$source_run_id" \
        -o "$temporary_path/response" --write-out '%{http_code}') || status=$?
    # Publish only complete files. On collision keep the original and any remaining
    # temporary evidence, even for a failed transfer or an HTTP redirect.
    printf '%s\n' "$response_http_status" > "$temporary_path/http-status"
    if [[ -f "$temporary_path/response" ]]; then
        sha256sum < "$temporary_path/response" > "$temporary_path/sha256"
        save_once "$temporary_path/response" "$response_path" || return 73
        save_once "$temporary_path/sha256" "$digest_path" || return 73
    fi
    save_once "$temporary_path/http-status" "$http_status_path" || return 73
    rmdir -- "$temporary_path"
    if (( status != 0 )) || [[ ! "$response_http_status" =~ ^2[0-9]{2}$ ]]; then
        log "capture_event=checkpoint_resume_failed capability_id=$capability_id source_run_id=$source_run_id reason=curl_exit_$status http_status=$response_http_status response=$response_path"
        (( status != 0 )) || status=22
        return "$status"
    fi
    if [[ -L "$marker" || ! "$marker" -ef "/proc/$BASHPID/fd/$owner_fd" ||
          "$(sha256sum < "$marker")" != "$marker_digest" ]]; then
        log "capture_event=checkpoint_resume_failed capability_id=$capability_id source_run_id=$source_run_id reason=due_owner_marker_changed response=$response_path digest=$digest_path"
        return 75
    fi
    if ! validate_capture_response resume "$response_path" "$capability_id" "$source_run_id"; then
        log "capture_event=checkpoint_resume_failed capability_id=$capability_id source_run_id=$source_run_id reason=invalid_response response=$response_path digest=$digest_path"
        return 1
    fi
    log "capture_event=checkpoint_resume_completed capability_id=$capability_id source_run_id=$source_run_id response=$response_path digest=$digest_path marker_unchanged=true"
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    if [[ "$MARKETHUB_BASE_URL" == *[?#{}]* ]]; then
        log "capture_event=invalid_base_url"
        exit 64
    fi
    if [ "${1:-}" = "--resume-capture-checkpoint" ]; then
        if [ "$#" -ne 4 ]; then
            log "capture_event=checkpoint_resume_rejected reason=invalid_arguments"
            exit 64
        fi
        if ! acquire_update_lock recovery; then
            log "capture_event=checkpoint_resume_blocked reason=global_update_lock_busy"
            exit 75
        fi
        resume_capture_checkpoint "$2" "$3" "$4"
        exit $?
    fi
    if [ "${1:-}" = "--seal-failed-due-owner" ]; then
        [[ "$#" == 1 ]] || exit 64
        if [[ "${MARKETHUB_ENABLE_FAILED_OWNER_SEAL:-0}" != 1 ]]; then
            log "capture_event=failed_due_owner_seal_rejected reason=feature_disabled"
            exit 64
        fi
        if ! acquire_update_lock recovery; then
            log "capture_event=failed_due_owner_seal_blocked reason=global_update_lock_busy"
            exit 75
        fi
        seal_failed_due_owner
        exit $?
    fi
    if [ "${1:-}" = "--recover-due-owner" ]; then
        [[ "$#" == 1 ]] || exit 64
        if ! acquire_update_lock recovery; then
            log "capture_event=due_owner_recovery_blocked reason=global_update_lock_busy"
            exit 75
        fi
        recover_due_owner
    else
        [[ "$#" == 0 ]] || exit 64
        acquire_update_lock normal || exit 75
        mkdir -p "$LOG_ROOT"
        main 2>&1 | tee -a "$LOG_PATH"
    fi
fi
