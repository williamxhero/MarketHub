#!/usr/bin/env bash
set -Eeuo pipefail

# 04:00 全局数据更新入口：数据更新成功结束后，再执行数据健康检查。
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
requested_root="${MARKETHUB_RUNTIME_ROOT:-}"
requested_lock="${MARKETHUB_GLOBAL_UPDATE_LOCK_PATH:-}"
requested_update_root="${MARKETHUB_DATA_UPDATE_ROOT:-}"
requested_task_url="${MARKETHUB_TASK_CENTER_URL:-}"
RUNTIME_ROOT="${requested_root:-$(cd "$SCRIPT_DIR/.." && pwd)}"
ENV_PATH="${MARKETHUB_ENV_PATH:-$RUNTIME_ROOT/env/markethub.env}"
if [ -f "$ENV_PATH" ]; then
    set -a
    . "$ENV_PATH"
    set +a
elif [[ -n "${MARKETHUB_ENV_PATH:-}" ]]; then
    echo "MARKETHUB_ENV_PATH does not name a file: $ENV_PATH" >&2
    exit 64
fi
if [[ -n "$requested_root" && "${MARKETHUB_RUNTIME_ROOT:-}" != "$requested_root" ]]; then
    echo "Conflicting MARKETHUB_RUNTIME_ROOT in $ENV_PATH" >&2
    exit 64
fi
RUNTIME_ROOT="${MARKETHUB_RUNTIME_ROOT:-$RUNTIME_ROOT}"
if [[ "$RUNTIME_ROOT" != /* ]]; then
    echo "MARKETHUB_RUNTIME_ROOT must be absolute" >&2
    exit 64
fi
if [[ -n "$requested_task_url" ]]; then
    export MARKETHUB_TASK_CENTER_URL="$requested_task_url"
fi
# Installed wrappers may be launched from another release. Use one runtime
# for the worker scripts, pending owner, audit trail and global lock.
if [[ "${SCRIPT_DIR##*/}" == scripts ]]; then
    SCRIPT_DIR="$RUNTIME_ROOT/scripts"
fi
GLOBAL_DATA_UPDATE_SCRIPT="${MARKETHUB_GLOBAL_DATA_UPDATE_SCRIPT:-$SCRIPT_DIR/global-data-update.sh}"
DATA_HEALTH_SCRIPT="${MARKETHUB_DATA_HEALTH_SCRIPT:-$SCRIPT_DIR/data-health-check.sh}"
PUBLICATION_HEALTH_GATE_SCRIPT="${MARKETHUB_PUBLICATION_HEALTH_GATE_SCRIPT:-$SCRIPT_DIR/publication_health_gate.py}"
PARQUET_PUBLISHER_SCRIPT="${MARKETHUB_PARQUET_PUBLISHER_SCRIPT:-$SCRIPT_DIR/../publisher/publish_stock_daily_parquet.py}"
MARKETHUB_PYTHON="${MARKETHUB_PYTHON:-$RUNTIME_ROOT/.venv/bin/python}"
MARKETHUB_HOST="${MARKETHUB_HOST:-127.0.0.1}"
MARKETHUB_PORT="${MARKETHUB_PORT:-8803}"
MARKETHUB_BASE_URL="${MARKETHUB_BASE_URL:-http://${MARKETHUB_HOST/0.0.0.0/127.0.0.1}:$MARKETHUB_PORT}"
MARKETHUB_CODE_ROOT="${MARKETHUB_CODE_ROOT:-}"
MARKETHUB_EXPORT_ROOT="${MARKETHUB_EXPORT_ROOT:-/data/MarketHub2/exports}"
MARKETHUB_ENABLE_DAILY_PARQUET_PUBLISH="${MARKETHUB_ENABLE_DAILY_PARQUET_PUBLISH:-0}"
MARKETHUB_DATA_HEALTH_FAILURE_POLICY="${MARKETHUB_DATA_HEALTH_FAILURE_POLICY:-warn}"
MARKETHUB_GLOBAL_UPDATE_LOCK_PATH="${MARKETHUB_GLOBAL_UPDATE_LOCK_PATH:-$RUNTIME_ROOT/locks/global-data-update.lock}"
MARKETHUB_GLOBAL_UPDATE_LOCK_TIMEOUT_SECONDS="${MARKETHUB_GLOBAL_UPDATE_LOCK_TIMEOUT_SECONDS:-60}"
MARKETHUB_SUSPENSION_RECONCILE_SCRIPT="${MARKETHUB_SUSPENSION_RECONCILE_SCRIPT:-$RUNTIME_ROOT/scripts/reconcile-stock-intraday-suspensions.py}"
MARKETHUB_SUSPENSION_RECONCILE_TIMEOUT_SECONDS="${MARKETHUB_SUSPENSION_RECONCILE_TIMEOUT_SECONDS:-900}"
MARKETHUB_SUSPENSION_RECONCILE_EVIDENCE_ROOT="${MARKETHUB_SUSPENSION_RECONCILE_EVIDENCE_ROOT:-$RUNTIME_ROOT/audit/stock-intraday-suspension-reconcile-preflight}"
MARKETHUB_SUSPENSION_RECONCILE_TARGET_DATE="${MARKETHUB_SUSPENSION_RECONCILE_TARGET_DATE:-}"
# A direct historical capture can write the same market-data version while the
# publisher is reading it. The shared lock serializes this wrapper; the due
# chain must finish (within its timeout) before health and publication begin.
MARKETHUB_CAPTURE_RUNS_ENDPOINT="${MARKETHUB_CAPTURE_RUNS_ENDPOINT:-/api/admin/capture-runs}"
# The async endpoint has no owner receipt: individual capture runs briefly reach
# zero between capabilities. A synchronous response covers the entire due chain.
MARKETHUB_HEALTH_CAPTURE_ENDPOINT="${MARKETHUB_HEALTH_CAPTURE_ENDPOINT:-/api/admin/capture/run-due}"
MARKETHUB_HEALTH_CAPTURE_TIMEOUT_SECONDS="${MARKETHUB_HEALTH_CAPTURE_TIMEOUT_SECONDS:-14400}"
MARKETHUB_DUE_CAPTURE_PENDING_PATH="$RUNTIME_ROOT/data-update/pending-due-owner"
if [[ -n "$requested_lock" && "$requested_lock" != "$MARKETHUB_GLOBAL_UPDATE_LOCK_PATH" ]]; then
    echo "Conflicting global update lock in $ENV_PATH" >&2
    exit 64
fi
export MARKETHUB_GLOBAL_UPDATE_LOCK_PATH
if [[ -n "$requested_update_root" && "$requested_update_root" != "${MARKETHUB_DATA_UPDATE_ROOT:-}" ]]; then
    echo "Conflicting data update root in $ENV_PATH" >&2
    exit 64
fi
UPDATE_ROOT="${MARKETHUB_DATA_UPDATE_ROOT:-$RUNTIME_ROOT/data-update}"
MARKETHUB_GLOBAL_UPDATE_REQUIRED_CAPABILITIES="${MARKETHUB_GLOBAL_UPDATE_REQUIRED_CAPABILITIES:-stocks.quotes.daily_snapshot,indexes.quotes.daily}"
# The publication is gated on its own declared health dependencies, not on the
# platform-wide aggregate.  The aggregate covers every registered capability,
# so a durable alert on an unrelated dataset (index/board/concept freshness,
# concept money flow, a catalog label attribute that the published Parquet
# schema does not even carry) would otherwise defer this publication on every
# run, forever, while stock_daily_1d keeps advancing its immutable dataset
# version.  Publishing nothing for the current version is what makes the public
# resolve/manifest routes fail closed.  Every identifier below is a data-health
# capability id, check id or dependency block name; an unresolved or non-healthy
# identifier defers the publication.
MARKETHUB_DATA_HEALTH_ROOT="${MARKETHUB_DATA_HEALTH_ROOT:-$RUNTIME_ROOT/data-health}"
MARKETHUB_DATA_HEALTH_PAYLOAD="${MARKETHUB_DATA_HEALTH_PAYLOAD:-$MARKETHUB_DATA_HEALTH_ROOT/latest.json}"
MARKETHUB_PUBLICATION_HEALTH_DEPENDENCIES="${MARKETHUB_PUBLICATION_HEALTH_DEPENDENCIES:-database,trade_calendar,core_dataset_freshness:fact.stock_daily_1d,table_exists:fact.stock_daily_1d,indexes_complete:fact.stock_daily_1d,table_non_empty:fact.stock_daily_1d,primary_key_duplicate_absent:fact.stock_daily_1d,ohlc_valid:fact.stock_daily_1d,daily_coverage_90d,trade_day_missing_data_unhealthy,stock_reference_valid,stock_lifecycle_valid,market_data_contract:global_duplicate_stock_key_count,market_data_contract:global_stock_daily_core_null_count,market_data_contract:global_stock_daily_invalid_volume_count,market_data_contract:global_stock_daily_without_ref_count,market_data_contract:global_active_stock_without_daily_count}"
export MARKETHUB_RUNTIME_ROOT="$RUNTIME_ROOT"
export MARKETHUB_DATA_HEALTH_ROOT

log() {
    printf '[%s] %s\n' "$(date '+%F %T')" "$1"
}

acquire_global_update_lock() {
    case "$MARKETHUB_GLOBAL_UPDATE_LOCK_TIMEOUT_SECONDS" in
        ''|*[!0-9]*)
            log "无效的 MARKETHUB_GLOBAL_UPDATE_LOCK_TIMEOUT_SECONDS=$MARKETHUB_GLOBAL_UPDATE_LOCK_TIMEOUT_SECONDS"
            return 64
            ;;
    esac
    local path="$MARKETHUB_GLOBAL_UPDATE_LOCK_PATH" resolved_lock reserved
    [[ "$path" == /* && "$UPDATE_ROOT" == /* ]] || return 64
    # Bash -e cannot distinguish an absent owner from an inaccessible directory.
    "$MARKETHUB_PYTHON" -I -S - "$RUNTIME_ROOT/data-update" "$UPDATE_ROOT" <<'PY' || return 64
import os
import sys

for root in set(sys.argv[1:]):
    try:
        os.lstat(os.path.join(root, "pending-required-owner"))
    except FileNotFoundError:
        if os.path.islink(root) and not os.path.isdir(root):
            raise SystemExit("invalid data update directory")
PY
    resolved_lock=$(realpath -m -- "$path") || return 64
    for reserved in "$MARKETHUB_DUE_CAPTURE_PENDING_PATH" "$RUNTIME_ROOT/data-update/pending-required-owner" \
        "$UPDATE_ROOT/pending-required-owner"; do
        reserved=$(realpath -m -- "$reserved") || return 64
        [[ "$resolved_lock/" != "$reserved/"* ]] || return 64
    done
    mkdir -p -- "$(dirname -- "$path")" || return 64
    if [[ -L "$path" || ( -e "$path" && ! -f "$path" ) ||
          "$path" -ef "$MARKETHUB_DUE_CAPTURE_PENDING_PATH" ||
          "$path" -ef "$RUNTIME_ROOT/data-update/pending-required-owner" ]]; then
        log "global_update_outcome=blocked reason=unsafe_lock_path"
        return 64
    fi
    exec {MARKETHUB_GLOBAL_UPDATE_LOCK_FD}>>"$path" || return 64
    [[ "$path" -ef "/proc/$BASHPID/fd/$MARKETHUB_GLOBAL_UPDATE_LOCK_FD" &&
       "$(stat -c %h -- "$path")" == 1 ]] || return 64
    if ! flock -w "$MARKETHUB_GLOBAL_UPDATE_LOCK_TIMEOUT_SECONDS" "$MARKETHUB_GLOBAL_UPDATE_LOCK_FD"; then
        log "全局更新锁超时 path=$MARKETHUB_GLOBAL_UPDATE_LOCK_PATH timeout_seconds=$MARKETHUB_GLOBAL_UPDATE_LOCK_TIMEOUT_SECONDS；未启动重复采集或发布"
        return 75
    fi
    # The name may have been replaced while flock waited on the old inode.
    [[ ! -L "$path" && "$path" -ef "/proc/$BASHPID/fd/$MARKETHUB_GLOBAL_UPDATE_LOCK_FD" &&
       "$(stat -c %h -- "$path")" == 1 ]] || return 64
    log "已获得全局更新锁 path=$MARKETHUB_GLOBAL_UPDATE_LOCK_PATH"
}

release_global_update_lock() {
    status=$?
    flock -u "$MARKETHUB_GLOBAL_UPDATE_LOCK_FD" || true
    log "释放全局更新锁 status=$status"
}

evaluate_publication_health() {
    "$MARKETHUB_PYTHON" "$PUBLICATION_HEALTH_GATE_SCRIPT" \
        --payload "$MARKETHUB_DATA_HEALTH_PAYLOAD" \
        --dependencies "$MARKETHUB_PUBLICATION_HEALTH_DEPENDENCIES" \
        --not-before "$health_started_at"
}

run_suspension_reconcile_preflight() {
    local evidence_dir="$MARKETHUB_SUSPENSION_RECONCILE_EVIDENCE_ROOT/$(date '+%Y%m%d_%H%M%S')"
    local status=0
    mkdir -p "$evidence_dir"
    log "suspension_reconcile_preflight=started target_date=$MARKETHUB_SUSPENSION_RECONCILE_TARGET_DATE timeout_seconds=$MARKETHUB_SUSPENSION_RECONCILE_TIMEOUT_SECONDS evidence=$evidence_dir"
    set +e
    timeout --signal=TERM --kill-after=30s "$MARKETHUB_SUSPENSION_RECONCILE_TIMEOUT_SECONDS" \
        "$MARKETHUB_PYTHON" "$MARKETHUB_SUSPENSION_RECONCILE_SCRIPT" \
        --target-date "$MARKETHUB_SUSPENSION_RECONCILE_TARGET_DATE" \
        --include-snapshot-shortfall \
        >"$evidence_dir/stdout.log" 2>"$evidence_dir/stderr.log"
    status=$?
    set -e
    printf '%s\n' "$status" >"$evidence_dir/exit_status"
    if [ "$status" -eq 124 ] || [ "$status" -eq 137 ]; then
        log "suspension_reconcile_preflight=failed reason=timeout evidence=$evidence_dir"
        return 124
    fi
    if [ "$status" -ne 0 ]; then
        log "suspension_reconcile_preflight=failed reason=exit_$status evidence=$evidence_dir"
        return "$status"
    fi
    log "suspension_reconcile_preflight=completed evidence=$evidence_dir"
}

run_once() {
    local required_owner
    for required_owner in "$RUNTIME_ROOT/data-update/pending-required-owner" "$UPDATE_ROOT/pending-required-owner"; do
        if [[ -e "$required_owner" || -L "$required_owner" ]]; then
            log "global_update_capture_outcome=blocked reason=previous_required_owner_unknown"
            return 75
        fi
    done
    if [ "$MARKETHUB_HEALTH_CAPTURE_ENDPOINT" != "/api/admin/capture/run-due" ] ||
        ! [[ "$MARKETHUB_HEALTH_CAPTURE_TIMEOUT_SECONDS" =~ ^[1-9][0-9]*$ ]]; then
        log "无效的同步采集配置 endpoint=$MARKETHUB_HEALTH_CAPTURE_ENDPOINT timeout_seconds=$MARKETHUB_HEALTH_CAPTURE_TIMEOUT_SECONDS"
        return 64
    fi
    if [ -e "$MARKETHUB_DUE_CAPTURE_PENDING_PATH" ] || [ -L "$MARKETHUB_DUE_CAPTURE_PENDING_PATH" ]; then
        source "$SCRIPT_DIR/global-data-update.sh"
        if recover_due_owner; then
            log "global_update_capture_outcome=recovered retry_semantics=next_timer"
            return 75
        fi
        log "global_update_capture_outcome=blocked reason=previous_due_owner_unknown path=$MARKETHUB_DUE_CAPTURE_PENDING_PATH retry_semantics=operator"
        return 75
    fi
    log "开始 MarketHub 全局数据更新和数据健康检查 capture_endpoint=$MARKETHUB_HEALTH_CAPTURE_ENDPOINT timeout_seconds=$MARKETHUB_HEALTH_CAPTURE_TIMEOUT_SECONDS"
    if [ -z "$MARKETHUB_SUSPENSION_RECONCILE_TARGET_DATE" ]; then
        if ! MARKETHUB_SUSPENSION_RECONCILE_TARGET_DATE=$("$MARKETHUB_PYTHON" "$SCRIPT_DIR/resolve_closed_trading_day.py" --now "$(TZ=Asia/Shanghai date '+%F %T')"); then
            log "suspension_reconcile_preflight=failed reason=target_date_resolution"
            return 1
        fi
    fi
    run_suspension_reconcile_preflight
    MARKETHUB_INHERITED_UPDATE_FD="$MARKETHUB_GLOBAL_UPDATE_LOCK_FD" \
    MARKETHUB_CAPTURE_ENDPOINT="$MARKETHUB_HEALTH_CAPTURE_ENDPOINT" \
        MARKETHUB_CAPTURE_TIMEOUT_SECONDS="$MARKETHUB_HEALTH_CAPTURE_TIMEOUT_SECONDS" \
        MARKETHUB_DUE_CAPTURE_PENDING_PATH="$MARKETHUB_DUE_CAPTURE_PENDING_PATH" \
        MARKETHUB_ENABLE_ASYNC_DUE_CAPTURE=1 \
        MARKETHUB_REQUIRE_DUE_CAPTURE_SUCCESS=1 \
        MARKETHUB_REQUIRED_CAPTURE_CAPABILITIES="$MARKETHUB_GLOBAL_UPDATE_REQUIRED_CAPABILITIES" \
        "$GLOBAL_DATA_UPDATE_SCRIPT"
    log "全局数据更新完成，开始数据健康检查和覆盖构建"
    case "$MARKETHUB_DATA_HEALTH_FAILURE_POLICY" in
        warn|fail)
            ;;
        *)
            log "无效的 MARKETHUB_DATA_HEALTH_FAILURE_POLICY=$MARKETHUB_DATA_HEALTH_FAILURE_POLICY"
            return 64
            ;;
    esac
    health_started_at="$(date '+%F %T')"
    if "$DATA_HEALTH_SCRIPT"; then
        log "global_update_health_outcome=passed policy=$MARKETHUB_DATA_HEALTH_FAILURE_POLICY"
    else
        health_status=$?
        # A platform-wide health report contains durable quality alerts outside
        # this run's declared publication dependencies.  Keep that alert
        # observable, but do not make a successful serialized capture look
        # failed merely because unrelated historical remediation remains.
        log "global_update_health_outcome=alert policy=$MARKETHUB_DATA_HEALTH_FAILURE_POLICY status=$health_status retry_semantics=health_remediation"
        if [ "$MARKETHUB_DATA_HEALTH_FAILURE_POLICY" = "fail" ]; then
            return "$health_status"
        fi
    fi
    if [ "$MARKETHUB_ENABLE_DAILY_PARQUET_PUBLISH" = "1" ]; then
        if evaluate_publication_health; then
            :
        else
            gate_status=$?
            if [ "$gate_status" -eq 64 ]; then
                log "global_update_publication_outcome=deferred reason=publication_health_gate_unusable retry_semantics=operator"
                return 64
            fi
            log "global_update_publication_outcome=deferred reason=declared_dependency_unhealthy retry_semantics=health_remediation"
            log "完成 MarketHub 04:00 全局数据更新；Parquet 发布已因发布依赖健康告警延后"
            return 0
        fi
        log "发布依赖健康检查通过，开始发布版本化 stock_daily_1d Parquet"
        if [ -z "$MARKETHUB_CODE_ROOT" ]; then
            log "缺少 MARKETHUB_CODE_ROOT，无法从当前 release 加载 publisher 依赖"
            return 1
        fi
        PYTHONPATH="$MARKETHUB_CODE_ROOT/QuoteMux/src:$MARKETHUB_CODE_ROOT/MarketHub/services/markethub_api/src${PYTHONPATH:+:$PYTHONPATH}" \
        "$MARKETHUB_PYTHON" "$PARQUET_PUBLISHER_SCRIPT" \
            --export-root "$MARKETHUB_EXPORT_ROOT" \
            --compression "${MARKETHUB_PARQUET_COMPRESSION:-zstd}" \
            --row-group-mib "${MARKETHUB_PARQUET_ROW_GROUP_MIB:-64}"
    else
        log "版本化 Parquet 自动发布尚未启用"
    fi
    log "完成 MarketHub 04:00 全局数据更新和数据健康检查"
}

acquire_global_update_lock || {
    status=$?
    if [ "$status" -eq 75 ]; then
        # A scheduled overlap is a successful no-op: an existing owner will
        # complete the same serialized pipeline.  Returning success prevents
        # Task Center from treating normal coalescing as a production failure.
        log "global_update_outcome=skipped reason=lock_busy retry_semantics=next_timer"
        exit 0
    fi
    exit "$status"
}
trap release_global_update_lock EXIT
run_once
