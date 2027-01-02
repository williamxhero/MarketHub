from __future__ import annotations

import json
import math
import multiprocessing
import os
from queue import Empty
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from core.config import DATA_ROOT
from quotemux.capabilities.inventory import CapabilityDefinition, list_capability_definitions
from quotemux.dated_stock_scope import dated_stock_day_condition, reviewed_stock_actions_sql
from quotemux.infra.db.availability import get_fact_ref_availability
from quotemux.infra.db.client import is_db_available, query_dataframe
from quotemux.scoped_concept_reports import load_scoped_concept_report
from quotemux.stock_scope import stock_market_condition
from services.daily_coverage_read_model import _outside_share_sql
from services.dataset_versions import STOCK_DAILY_SCOPE


KNOWN_OBJECT_NAMES = (
    "fact.stock_daily_1d",
    "fact.stock_money_flow_daily",
    "fact.stock_bar_1m",
    "fact.stock_bar_30m",
    "fact.index_bar_1d",
    "fact.board_daily_1d",
    "fact.concept_daily_1d",
    "ref.trade_calendar",
    "ref.stock",
    "ref.stock_name_history",
    "ref.concept",
    "ref.concept_stock_membership",
    "ref.index",
)

STATUS_ORDER = {"healthy": 0, "not_applicable": 0, "unknown": 1, "warning": 2, "unhealthy": 3}
SUMMARY_STATUSES = ("healthy", "warning", "unhealthy")
DB_UNAVAILABLE_ERROR = "无法连接本地数据库"
_HEALTH_SCOPE_REVISION = 2
_STOCK_IDENTITY_UNAVAILABLE = "定日股票身份不可读取"

OBJECT_PRIMARY_KEYS = {
    "fact.stock_daily_1d": ("market", "code", "trade_date"),
    "fact.stock_money_flow_daily": ("market", "code", "trade_date"),
    "fact.stock_bar_1m": ("market", "code", "bar_time"),
    "fact.stock_bar_30m": ("market", "code", "bar_time"),
    "fact.index_bar_1d": ("index_code", "trade_date"),
    "fact.board_daily_1d": ("board_code", "trade_date"),
    "fact.concept_daily_1d": ("concept_id", "trade_date"),
    "ref.trade_calendar": ("exchange", "trade_date"),
    "ref.stock": ("market", "code"),
    "ref.stock_name_history": ("market", "code", "valid_from"),
    "ref.concept": ("concept_id",),
    "ref.concept_stock_membership": ("concept_id", "stock_market", "stock_code", "valid_from"),
    "ref.index": ("index_code",),
}

OBJECT_PRIMARY_KEY_INDEXES = {
    "fact.stock_daily_1d": "stock_daily_1d_pkey",
    "fact.stock_bar_1m": "stock_bar_1m_pkey",
    "fact.stock_bar_30m": "stock_bar_30m_pkey",
    "fact.index_bar_1d": "index_bar_1d_pkey",
    "fact.board_daily_1d": "board_daily_1d_pkey",
    "fact.concept_daily_1d": "concept_daily_1d_pkey",
    "ref.trade_calendar": "trade_calendar_pkey",
    "ref.stock": "stock_pkey",
    "ref.stock_name_history": "stock_name_history_pkey",
    "ref.concept": "concept_pkey",
    "ref.concept_stock_membership": "concept_stock_membership_pkey",
    "ref.index": "index_pkey",
}

OBJECT_TIME_COLUMNS = {
    "fact.stock_daily_1d": "trade_date",
    "fact.stock_money_flow_daily": "trade_date",
    "fact.stock_bar_1m": "bar_time",
    "fact.stock_bar_30m": "bar_time",
    "fact.index_bar_1d": "trade_date",
    "fact.board_daily_1d": "trade_date",
    "fact.concept_daily_1d": "trade_date",
}

CORE_DATASET_FRESHNESS_OBJECTS = (
    "fact.stock_daily_1d",
    "fact.index_bar_1d",
    "fact.concept_daily_1d",
    "fact.board_daily_1d",
)
_DATED_COVERAGE_OBJECTS = {
    "fact.stock_daily_1d", "fact.stock_bar_1m", "fact.stock_bar_30m", "fact.concept_daily_1d",
}


_COMPLETED_TRADE_DAYS_SQL = """
    completed_trade_days as (
        select calendar.trade_date
        from ref.trade_calendar calendar
        cross join (select now() at time zone 'Asia/Shanghai' as current_time) clock
        where calendar.exchange = 'SHSE'
          and (calendar.trade_date < clock.current_time::date
               or (calendar.trade_date = clock.current_time::date and clock.current_time::time >= time '15:05'))
        group by calendar.trade_date
        having count(*) = 1 and bool_and(calendar.is_open is true)
    )
"""


def _archived_outside_stock(market: str, code: str) -> str:
    """Recognize excluded observations without suppressing conflicting identity evidence."""
    return f"(({_outside_share_sql(market, code)}) or ({market} = 'SZSE' and {code} = '000000')) is true"


def _recovery_scope_availability() -> tuple[bool, bool] | None:
    from services.dated_stock_coverage import COVERAGE_SCHEMA_SQL

    frame = query_dataframe(COVERAGE_SCHEMA_SQL, None)
    if frame.empty or not bool(frame.iloc[0].get("ready")):
        return None
    row = frame.iloc[0]
    return bool(row["actions_available"]), bool(row["halts_available"])


def _health_coverage_ctes(schemas: tuple[bool, bool]) -> str:
    from services.dated_stock_coverage import dated_stock_coverage_ctes

    return dated_stock_coverage_ctes(actions_available=schemas[0], halts_available=schemas[1])


def _recent_health_coverage_ctes(schemas: tuple[bool, bool]) -> str:
    from services.dated_stock_coverage import recent_stock_coverage_ctes

    return recent_stock_coverage_ctes(actions_available=schemas[0])


def _inactive_identity_sql(alias: str) -> str:
    return f"""(
        ({stock_market_condition(alias)}) is true
        and not exists (
            select from coverage_identity_issues issue
            where issue.trade_date = {alias}.trade_date and (issue.code is null or issue.code = {alias}.code)
        )
        and (
            exists (select from reviewed_stock_actions event
                where (event.trade_date,event.market,event.code)=({alias}.trade_date,{alias}.market,{alias}.code)
                  and event.action = 'delisted')
            or exists (select from coverage_reference stock
                where (stock.market,stock.code)=({alias}.market,{alias}.code)
                  and stock.identity_status = 'authoritative' and isfinite(stock.listed_date)
                  and (stock.listed_date > {alias}.trade_date or stock.delisted_date <= {alias}.trade_date)
                  and not exists (select from ref.stock competing
                      where competing.code = stock.code and competing.market is distinct from stock.market
                        and (competing.listed_date is null or competing.listed_date <= {alias}.trade_date)
                        and (competing.delisted_date is null or competing.delisted_date > {alias}.trade_date)))
        )
    )"""


def _effective_membership_sql(alias: str, day: str) -> str:
    return f"{alias}.valid_from <= {day} and ({alias}.valid_to is null or {alias}.valid_to >= {day})"


def _effective_concept_membership_ctes() -> str:
    """Read each effective membership interval before classifying its stock."""
    return f"""
        identity_issue_days as materialized (
            select trade_date from coverage_identity_issues where code is null group by trade_date
        ), identity_issue_codes as materialized (
            select trade_date,code from coverage_identity_issues where code is not null group by trade_date,code
        ), active_members as materialized (
            select distinct day.trade_date,membership.concept_id,membership.stock_market as market,
                            membership.stock_code as code
            from ref.concept_stock_membership membership
            join trade_dates day on {_effective_membership_sql('membership', 'day.trade_date')}
            join derived.concept_alias_groups canonical
              on canonical.concept_id = membership.concept_id
             and to_date(canonical.start_date, 'YYYYMMDD') <= day.trade_date
             and (nullif(canonical.end_date, '') is null
                  or to_date(nullif(canonical.end_date, ''), 'YYYYMMDD') >= day.trade_date)
        ), active_member_keys as materialized (
            select distinct trade_date,market,code from active_members
        ), member_identity_checks as materialized (
            select member.trade_date,member.market,member.code,
                   bool_or(issue_day.trade_date is not null or issue_code.trade_date is not null) as has_issue,
                   bool_or(event.code is not null) as has_delisted_action,
                   bool_or(stock.code is not null and stock.identity_status='authoritative' and isfinite(stock.listed_date)
                       and (stock.listed_date>member.trade_date or stock.delisted_date<=member.trade_date)
                       and not exists (select from ref.stock competing
                           where competing.code=stock.code and competing.market is distinct from stock.market
                             and (competing.listed_date is null or competing.listed_date<=member.trade_date)
                             and (competing.delisted_date is null or competing.delisted_date>member.trade_date))) as outside_lifecycle
            from active_member_keys member
            left join identity_issue_days issue_day using (trade_date)
            left join identity_issue_codes issue_code using (trade_date,code)
            left join reviewed_stock_actions event on (event.trade_date,event.market,event.code)=(member.trade_date,member.market,member.code)
                and event.action='delisted'
            left join coverage_reference stock on (stock.market,stock.code)=(member.market,member.code)
            group by member.trade_date,member.market,member.code
        ), assessed_members as materialized (
            select member.*, roster.code is not null as eligible,
                   {_archived_outside_stock('member.market','member.code')} as outside,
                   (({stock_market_condition('member')}) is true and not checks.has_issue
                    and (checks.has_delisted_action or checks.outside_lifecycle)) is true as inactive
            from active_members member left join coverage_roster roster using (trade_date,market,code)
            left join member_identity_checks checks using (trade_date,market,code)
        ), concept_membership_issues as (
            select trade_date,concept_id from assessed_members
            where not (eligible or outside or inactive)
            union all
            select distinct bar.trade_date,bar.concept_id
            from fact.concept_daily_1d bar join trade_dates using (trade_date)
            where not exists (
                select from active_members member
                where (member.trade_date,member.concept_id)=(bar.trade_date,bar.concept_id)
            )
        )
    """

@dataclass(frozen=True)
class CheckSpec:
    check_id: str
    title: str
    status: str
    result_text: str
    error_text: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "check_id": self.check_id,
            "title": self.title,
            "status": self.status,
            "result_text": self.result_text,
            "error_text": self.error_text,
        }


def get_data_health() -> dict[str, object]:
    return _read_latest_payload()


def run_data_health_check() -> dict[str, object]:
    payload = _compute_data_health()
    _write_latest_payload(payload)
    return payload


_HEALTH_JOB_LOCK = threading.Lock()
_HEALTH_JOBS: dict[str, dict[str, object]] = {}
_HEALTH_ACTIVE_JOB: str | None = None


def start_data_health_check() -> dict[str, object]:
    """Start one health scan without holding an HTTP request open.

    The scan still uses the existing synchronous implementation and writes the
    same atomic ``latest.json`` snapshot when it finishes. A single active job
    prevents concurrent full-database scans from competing for connections.
    """
    global _HEALTH_ACTIVE_JOB
    with _HEALTH_JOB_LOCK:
        if _HEALTH_ACTIVE_JOB is not None:
            active = _HEALTH_JOBS.get(_HEALTH_ACTIVE_JOB)
            if active is not None and active.get("status") in {"queued", "running"}:
                return dict(active) | {"reused": True}
            _HEALTH_ACTIVE_JOB = None
        job_id = str(uuid.uuid4())
        job = {
            "job_id": job_id,
            "status": "queued",
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "finished_at": "",
            "error": "",
        }
        _HEALTH_JOBS[job_id] = job
        _HEALTH_ACTIVE_JOB = job_id
    thread = threading.Thread(target=_run_data_health_job, args=(job_id,), name=f"data-health-{job_id[:8]}", daemon=True)
    thread.start()
    return dict(job)


def get_data_health_job(job_id: str) -> dict[str, object] | None:
    with _HEALTH_JOB_LOCK:
        job = _HEALTH_JOBS.get(job_id)
        return dict(job) if job is not None else None


def _run_data_health_job(job_id: str) -> None:
    global _HEALTH_ACTIVE_JOB
    with _HEALTH_JOB_LOCK:
        job = _HEALTH_JOBS.get(job_id)
        if job is None:
            return
        job["status"] = "running"
    try:
        payload = _run_data_health_check_with_timeout()
    except Exception as exc:  # pragma: no cover - exercised through endpoint failure handling
        with _HEALTH_JOB_LOCK:
            job = _HEALTH_JOBS.get(job_id)
            if job is not None:
                job.update({"status": "failed", "finished_at": datetime.now().isoformat(timespec="seconds"), "error": str(exc)})
    else:
        with _HEALTH_JOB_LOCK:
            job = _HEALTH_JOBS.get(job_id)
            if job is not None:
                job.update({
                    "status": "succeeded",
                    "finished_at": datetime.now().isoformat(timespec="seconds"),
                    "health_status": payload.get("status", "unknown"),
                })
    finally:
        with _HEALTH_JOB_LOCK:
            if _HEALTH_ACTIVE_JOB == job_id:
                _HEALTH_ACTIVE_JOB = None


def _data_health_timeout_seconds() -> int:
    """Return the optional hard timeout for a full health scan.

    The default remains zero so local tests and development retain the direct
    in-process implementation. Production sets this value to bound a scan
    that could otherwise keep a database connection and CPU indefinitely.
    """
    raw = os.getenv("MHK_DATA_HEALTH_TIMEOUT_SECONDS", "0").strip()
    try:
        value = int(raw)
    except ValueError:
        return 0
    return value if value > 0 else 0


def _data_health_child_main(result_queue) -> None:
    try:
        # The parent joins before reading. Send only the job status so the
        # feeder can exit even when the persisted snapshot exceeds pipe capacity.
        payload = run_data_health_check()
        result_queue.put(("ok", {"status": payload.get("status", "unknown")}))
    except BaseException as exc:  # pragma: no cover - exercised in child process
        result_queue.put(("error", f"{type(exc).__name__}: {exc}"[:768]))


def _run_data_health_check_with_timeout() -> dict[str, object]:
    timeout_seconds = _data_health_timeout_seconds()
    if timeout_seconds <= 0:
        return run_data_health_check()

    context = multiprocessing.get_context("spawn")
    result_queue = context.Queue(maxsize=1)
    process = context.Process(target=_data_health_child_main, args=(result_queue,), name="data-health-scan")
    try:
        process.start()
        process.join(timeout_seconds)
        if process.is_alive():
            process.terminate()
            process.join(10)
            if process.is_alive():
                process.kill()
                process.join(5)
            raise TimeoutError(f"data-health scan exceeded {timeout_seconds}s")
        try:
            status, value = result_queue.get(timeout=5)
        except Empty as exc:
            raise RuntimeError(f"data-health scan exited with code {process.exitcode}") from exc
    finally:
        result_queue.close()
        result_queue.join_thread()
    if status == "error":
        raise RuntimeError(str(value))
    if not isinstance(value, dict):
        raise RuntimeError("data-health scan returned an invalid payload")
    return value


def _compute_data_health() -> dict[str, object]:
    profiles = _load_profiles()
    definitions = list_capability_definitions()
    check_cache: dict[str, object] = {}
    db_available = is_db_available()
    fact_ref = get_fact_ref_availability() if db_available else _empty_fact_ref_availability()
    fact_ref["status"] = _normalize_status(str(fact_ref.get("status", "warning")))
    objects = _objects_by_name(fact_ref)
    calendar = _check_trade_calendar(objects, db_available)
    core_dataset_freshness = _core_dataset_freshness_summary(objects, db_available, calendar, check_cache)
    capabilities = [_build_capability_health(definition, profiles, objects, db_available, calendar, check_cache) for definition in definitions]
    groups = _build_group_health(capabilities)
    summary = _build_summary(capabilities)
    status = _worst_status([
        str(summary["status"]),
        str(calendar["status"]),
        str(core_dataset_freshness["status"]),
        str(fact_ref.get("status", "warning")),
    ])
    return {
        "market_scope": STOCK_DAILY_SCOPE,
        "scope_revision": _HEALTH_SCOPE_REVISION,
        "status": status,
        "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "summary": summary,
        "dependencies": {
            "database": {"status": "healthy" if db_available else "unhealthy", "available": db_available},
            "fact_ref": fact_ref,
            "trade_calendar": calendar,
            "core_dataset_freshness": core_dataset_freshness,
        },
        "groups": groups,
        "capabilities": capabilities,
    }


def _read_latest_payload() -> dict[str, object]:
    latest_path = _latest_payload_path()
    if not latest_path.is_file():
        return _empty_latest_payload()
    try:
        with latest_path.open("r", encoding="utf-8") as file:
            payload = json.load(file)
    except (OSError, json.JSONDecodeError):
        return _empty_latest_payload()
    if (
        not isinstance(payload, dict) or payload.get("market_scope") != STOCK_DAILY_SCOPE
        or payload.get("scope_revision") != _HEALTH_SCOPE_REVISION
    ):
        return _empty_latest_payload()
    return payload


def _write_latest_payload(payload: dict[str, object]) -> None:
    latest_path = _latest_payload_path()
    latest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = latest_path.with_suffix(".json.tmp")
    with tmp_path.open("w", encoding="utf-8") as file:
        json.dump(payload, file, ensure_ascii=False, indent=2)
        file.write("\n")
    tmp_path.replace(latest_path)


def _latest_payload_path() -> Path:
    return _data_health_root() / "latest.json"


def _data_health_root() -> Path:
    root_text = os.getenv("MARKETHUB_DATA_HEALTH_ROOT", "")
    if root_text != "":
        return Path(root_text)
    runtime_root_text = os.getenv("MARKETHUB_RUNTIME_ROOT", "")
    if runtime_root_text != "":
        return Path(runtime_root_text) / "data-health"
    return DATA_ROOT / "data-health"


def _empty_latest_payload() -> dict[str, object]:
    return {
        "status": "unknown",
        "checked_at": "",
        "summary": {"status": "unknown", "total": 0, "healthy": 0, "warning": 0, "unhealthy": 0},
        "dependencies": {},
        "groups": [],
        "capabilities": [],
    }


def _load_profiles() -> dict[str, dict[str, object]]:
    profiles_path = _profiles_path()
    if not profiles_path.is_file():
        return {}
    with profiles_path.open("r", encoding="utf-8") as file:
        payload = json.load(file)
    raw_profiles = payload.get("capabilities", {})
    if not isinstance(raw_profiles, dict):
        return {}
    return {str(capability_id): profile for capability_id, profile in raw_profiles.items() if isinstance(profile, dict)}


def _profiles_path() -> Path:
    return Path(__file__).resolve().with_name("data_health_checks.json")


def _empty_fact_ref_availability() -> dict[str, object]:
    return {
        "status": "unhealthy",
        "warnings": ["数据库不可用，无法检查本地 fact/ref 表"],
        "objects": [
            {"name": name, "exists": False, "missing_indexes": [], "row_count": 0, "min_value": "", "max_value": ""}
            for name in KNOWN_OBJECT_NAMES
        ],
    }


def _objects_by_name(fact_ref: dict[str, object]) -> dict[str, dict[str, object]]:
    objects: dict[str, dict[str, object]] = {}
    raw_objects = fact_ref.get("objects", [])
    if not isinstance(raw_objects, list):
        return objects
    for item in raw_objects:
        if isinstance(item, dict):
            name = str(item.get("name", ""))
            if name != "":
                objects[name] = item
    return objects


def _check_trade_calendar(objects: dict[str, dict[str, object]], db_available: bool) -> dict[str, object]:
    if not db_available:
        return {"status": "unhealthy", "recent_days": 0, "recent_open_days": 0, "max_trade_date": "", "issues": [DB_UNAVAILABLE_ERROR]}
    calendar_object = objects.get("ref.trade_calendar", {})
    if not bool(calendar_object.get("exists", False)):
        return {"status": "unhealthy", "recent_days": 0, "recent_open_days": 0, "max_trade_date": "", "issues": ["缺少 ref.trade_calendar，无法判断缺失日期是否为交易日"]}
    frame = query_dataframe(
        """
        with calendar_days as (
            select trade_date,count(*) = 1 and bool_and(is_open is not null) as valid,
                   bool_and(is_open is true) as is_open
            from ref.trade_calendar
            where exchange = 'SHSE' and trade_date >= current_date - interval '90 days'
              and trade_date < current_date
            group by trade_date
        )
        select
            count(*)::int as recent_days,
            count(*) filter (where valid and is_open)::int as recent_open_days,
            count(*) filter (where not valid)::int as invalid_days,
            max(trade_date)::text as max_trade_date
        from calendar_days
        """
    )
    if frame.empty:
        return {"status": "unhealthy", "recent_days": 0, "recent_open_days": 0, "max_trade_date": "", "issues": ["ref.trade_calendar 最近 90 天没有可读记录"]}
    row = frame.iloc[0]
    recent_days = int(row.get("recent_days", 0) or 0)
    recent_open_days = int(row.get("recent_open_days", 0) or 0)
    invalid_days = int(row.get("invalid_days", 0) or 0)
    max_trade_date = "" if row.get("max_trade_date") is None else str(row.get("max_trade_date"))
    issues: list[str] = []
    if recent_days == 0:
        issues.append("ref.trade_calendar 最近 90 天没有日期记录")
    if recent_open_days == 0:
        issues.append("ref.trade_calendar 最近 90 天没有交易日记录")
    if invalid_days:
        issues.append(f"ref.trade_calendar 有 {invalid_days} 天开市证据重复或不完整")
    return {"status": "healthy" if issues == [] else "unhealthy", "recent_days": recent_days, "recent_open_days": recent_open_days, "max_trade_date": max_trade_date, "issues": issues}


def _core_dataset_freshness_summary(
    objects: dict[str, dict[str, object]],
    db_available: bool,
    calendar: dict[str, object],
    check_cache: dict[str, object],
) -> dict[str, object]:
    checks = _core_dataset_freshness_checks(objects, db_available, calendar, check_cache)
    return {
        "status": _status_from_checks([check.as_dict() for check in checks]),
        "checks": [check.as_dict() for check in checks],
    }


def _core_dataset_freshness_checks(
    objects: dict[str, dict[str, object]],
    db_available: bool,
    calendar: dict[str, object],
    check_cache: dict[str, object],
) -> list[CheckSpec]:
    if not db_available:
        return [CheckSpec(f"core_dataset_freshness:{object_name}", f"{object_name} 相对最新已完成交易日的新鲜度", "unknown", "未执行", DB_UNAVAILABLE_ERROR) for object_name in CORE_DATASET_FRESHNESS_OBJECTS]
    if str(calendar.get("status", "unhealthy")) != "healthy":
        return [CheckSpec(f"core_dataset_freshness:{object_name}", f"{object_name} 相对最新已完成交易日的新鲜度", "unknown", "未执行", "交易日历不可用，无法判断数据集新鲜度") for object_name in CORE_DATASET_FRESHNESS_OBJECTS]
    missing = [object_name for object_name in CORE_DATASET_FRESHNESS_OBJECTS if not _object_exists(object_name, objects)]
    if "fact.index_bar_1d" in missing:
        return [CheckSpec(f"core_dataset_freshness:{object_name}", f"{object_name} 相对最新已完成交易日的新鲜度", "unknown", "未执行", f"缺少依赖表：{', '.join(missing)}") for object_name in CORE_DATASET_FRESHNESS_OBJECTS]
    cached_metrics = check_cache.get("core_dataset_freshness")
    if cached_metrics is None:
        metrics = _query_core_dataset_freshness(only_index=True) if missing else _query_core_dataset_freshness()
        check_cache["core_dataset_freshness"] = metrics
    elif isinstance(cached_metrics, dict):
        metrics = cached_metrics
    else:
        metrics = {}
    if not isinstance(metrics, dict):
        return [CheckSpec(f"core_dataset_freshness:{object_name}", f"{object_name} 相对最新已完成交易日的新鲜度", "unknown", "未执行", "新鲜度查询返回无效结果") for object_name in CORE_DATASET_FRESHNESS_OBJECTS]
    target_trade_date = str(metrics.get("target_trade_date", "") or "")
    if target_trade_date == "":
        return [CheckSpec(f"core_dataset_freshness:{object_name}", f"{object_name} 相对最新已完成交易日的新鲜度", "unknown", "未执行", "未找到已完成交易日") for object_name in CORE_DATASET_FRESHNESS_OBJECTS]
    checks: list[CheckSpec] = []
    for object_name in CORE_DATASET_FRESHNESS_OBJECTS:
        latest_trade_date = str(metrics.get(object_name, "") or "")
        title = f"{object_name} 相对最新已完成交易日的新鲜度"
        if missing and object_name != "fact.index_bar_1d":
            checks.append(CheckSpec(f"core_dataset_freshness:{object_name}", title, "unknown", "未执行", f"缺少依赖表：{', '.join(missing)}"))
        elif object_name in {"fact.stock_daily_1d", "fact.concept_daily_1d"} and metrics.get("stock_identity_unavailable"):
            checks.append(CheckSpec(f"core_dataset_freshness:{object_name}", title, "unknown", "未执行", "定日股票身份不可读取"))
        elif object_name == "fact.concept_daily_1d" and metrics.get("concept_not_applicable"):
            checks.append(CheckSpec(f"core_dataset_freshness:{object_name}", title, "not_applicable", "范围内无概念"))
        elif latest_trade_date == target_trade_date:
            checks.append(CheckSpec(f"core_dataset_freshness:{object_name}", title, "healthy", f"最新交易日 {latest_trade_date}"))
        else:
            checks.append(CheckSpec(f"core_dataset_freshness:{object_name}", title, "unhealthy", "滞后", f"目标交易日 {target_trade_date}，最新 {latest_trade_date or '无数据'}"))
    return checks


def _query_core_dataset_freshness(*, only_index: bool = False) -> dict[str, str]:
    schemas = None if only_index else _recovery_scope_availability()
    board_latest = "null" if only_index else (
        "(select max(rows.trade_date)::text from fact.board_daily_1d rows where rows.trade_date <= target.trade_date)"
    )
    if schemas is None:
        scoped = """
            stock_latest as (select null::date as trade_date),
            concept_latest as (select null::date as trade_date),
            concept_target_scope as (select false as all_outside)
        """
    else:
        scoped = f"""
            candidate_stock_days as (select trade_date from completed_trade_days),
            {reviewed_stock_actions_sql(schemas[0])},
            stock_latest as (
                select day.trade_date from completed_trade_days day
                where exists (
                    select from fact.stock_daily_1d daily where daily.trade_date = day.trade_date
                      and {stock_market_condition('daily')} and {dated_stock_day_condition('daily')}
                )
                order by day.trade_date desc limit 1
            ),
            concept_latest as (
                select day.trade_date from completed_trade_days day
                where exists (
                    select from fact.concept_daily_1d daily where daily.trade_date = day.trade_date
                      and exists (
                          select from (
                              select member.stock_market as market, member.stock_code as code, day.trade_date
                              from ref.concept_stock_membership member
                              where member.concept_id = daily.concept_id
                                and {_effective_membership_sql('member', 'day.trade_date')}
                          ) candidate
                          where {stock_market_condition('candidate')} and {dated_stock_day_condition('candidate')}
                      )
                )
                order by day.trade_date desc limit 1
            ),
            concept_target_members as materialized (
                select member.* from target
                join ref.concept_stock_membership member on {_effective_membership_sql('member', 'target.trade_date')}
            ),
            concept_target_scope as (
                select count(*) > 0 and bool_and({_archived_outside_stock('member.stock_market', 'member.stock_code')})
                       and not exists (
                           select from fact.concept_daily_1d bar join target using (trade_date)
                           where not exists (select from concept_target_members known where known.concept_id = bar.concept_id)
                       ) as all_outside
                from concept_target_members member
            )
        """
    frame = query_dataframe(f"""
        with {_COMPLETED_TRADE_DAYS_SQL},
        target as (select max(trade_date) as trade_date from completed_trade_days),
        {scoped}
        select
            target.trade_date::text as target_trade_date,
            (select trade_date::text from stock_latest) as stock_daily_1d,
            (select max(rows.trade_date)::text from fact.index_bar_1d rows where rows.trade_date <= target.trade_date) as index_bar_1d,
            (select trade_date::text from concept_latest) as concept_daily_1d,
            {board_latest} as board_daily_1d,
            (select all_outside from concept_target_scope) as concept_not_applicable
        from target
        """
    )
    if frame.empty:
        return {}
    row = frame.iloc[0]
    return {
        "target_trade_date": str(row.get("target_trade_date", "") or ""),
        "fact.stock_daily_1d": str(row.get("stock_daily_1d", "") or ""),
        "fact.index_bar_1d": str(row.get("index_bar_1d", "") or ""),
        "fact.concept_daily_1d": str(row.get("concept_daily_1d", "") or ""),
        "fact.board_daily_1d": str(row.get("board_daily_1d", "") or ""),
        "stock_identity_unavailable": "true" if schemas is None else "",
        "concept_not_applicable": "true" if row.get("concept_not_applicable") else "",
    }


def _build_capability_health(
    definition: CapabilityDefinition,
    profiles: dict[str, dict[str, object]],
    objects: dict[str, dict[str, object]],
    db_available: bool,
    calendar: dict[str, object],
    check_cache: dict[str, object],
) -> dict[str, object]:
    profile = profiles.get(definition.capability_id, {})
    dependencies = _reference_objects(profile)
    checks = _build_checks(profile, objects, db_available, calendar, check_cache)
    status = _status_from_checks(checks)
    issues = [check["error_text"] for check in checks if check["error_text"] != ""]
    return {
        "capability_id": definition.capability_id,
        "group": str(profile.get("group", "未分组")),
        "status": status,
        "logic_scope": str(profile.get("logic_scope", "")),
        "reference_data": str(profile.get("reference_data", "")),
        "rule_summary": str(profile.get("pass_rule", "")),
        "empty_result_rule": str(profile.get("empty_result_rule", "")),
        "unhealthy_rule": str(profile.get("unhealthy_rule", "")),
        "dependencies": dependencies,
        "checks": checks,
        "issues": issues,
        "api_paths": list(definition.api_paths),
        "result_shape": definition.result_shape,
        "store_enabled": definition.store_enabled,
    }


def _build_checks(
    profile: dict[str, object],
    objects: dict[str, dict[str, object]],
    db_available: bool,
    calendar: dict[str, object],
    check_cache: dict[str, object],
) -> list[dict[str, str]]:
    checks: list[CheckSpec] = []
    raw_checks = profile.get("checks", [])
    if not isinstance(raw_checks, list):
        raw_checks = []
    for raw_check in raw_checks:
        if isinstance(raw_check, dict):
            checks.extend(_run_configured_check(raw_check, profile, objects, db_available, calendar, check_cache))
    return _dedupe_checks(checks)


def _run_configured_check(
    check: dict[str, object],
    profile: dict[str, object],
    objects: dict[str, dict[str, object]],
    db_available: bool,
    calendar: dict[str, object],
    check_cache: dict[str, object],
) -> list[CheckSpec]:
    check_type = str(check.get("type", ""))
    object_name = str(check.get("object", ""))
    if check_type == "logic_rule_registered":
        return [_logic_rule_check(profile)]
    if check_type == "database_available":
        return [_database_check(db_available)]
    if check_type == "table_exists":
        return [_table_exists_check(object_name, objects, db_available)]
    if check_type == "indexes_complete":
        return [_indexes_complete_check(object_name, objects, db_available)]
    if check_type == "table_non_empty":
        return [_cached_check(
            check_cache, f"table_non_empty:{object_name}",
            lambda: _table_non_empty_check(object_name, objects, db_available),
        )]
    if check_type == "trade_calendar_available":
        return [_trade_calendar_available_check(calendar, db_available)]
    if check_type == "non_trading_day_empty_result":
        return [_calendar_rule_check("non_trading_day_empty_result", "非交易日空结果", "健康", calendar, db_available, "交易日历不可用，无法判断非交易日空结果是否健康")]
    if check_type == "trade_day_missing_data_unhealthy":
        return [_calendar_rule_check("trade_day_missing_data_unhealthy", "交易日缺失异常", "正常", calendar, db_available, "交易日历不可用，无法判断交易日缺失")]
    if check_type == "reference_valid":
        check_id = str(check.get("check_id", ""))
        title = _reference_title(check_id, object_name)
        result_text = _reference_result_text(check_id)
        return [_reference_table_check(check_id, title, object_name, result_text, objects, db_available)]
    if check_type == "capability_key_unique_rule":
        return [_capability_key_rule_check(_string_list(check.get("fields", [])))]
    if check_type == "primary_key_duplicate_absent":
        return [_cached_check(check_cache, f"primary_key_duplicate_absent:{object_name}", lambda: _duplicate_check(object_name, objects, db_available))]
    if check_type == "fixed_field":
        check_id = str(check.get("check_id", ""))
        return [_fixed_field_check(check_id, _fixed_field_title(check_id, str(check.get("expected_value", ""))))]
    if check_type == "ohlc_valid":
        return [_cached_check(check_cache, f"ohlc_valid:{object_name}", lambda: _ohlc_check(object_name, objects, db_available))]
    if check_type == "non_negative":
        column = str(check.get("column", ""))
        return [_cached_check(check_cache, f"non_negative:{object_name}:{column}", lambda: _non_negative_number_check(object_name, column, objects, db_available))]
    if check_type == "money_flow_values_valid":
        capability_id = str(check.get("capability_id", ""))
        if capability_id == "concepts.indicators.money_flow.snapshot":
            metrics = check_cache.get("core_dataset_freshness", {})
            target_trade_date = str(metrics.get("target_trade_date", "")) if isinstance(metrics, dict) else ""
            return [_cached_check(check_cache, f"money_flow_values_valid:{capability_id}:{target_trade_date}", lambda: _concept_money_flow_value_check(target_trade_date, db_available))]
        return [_cached_check(check_cache, f"money_flow_values_valid:{object_name}", lambda: _money_flow_value_check(object_name, objects, db_available))]
    if check_type == "recent_coverage_90d":
        check_id = str(check.get("check_id", ""))
        column = str(check.get("column", ""))
        provider_earliest_date = str(check.get("provider_earliest_date", ""))
        return [_cached_check(check_cache, f"recent_coverage_90d:{check_id}:{object_name}:{column}:{provider_earliest_date}", lambda: _recent_coverage_check(check_id, str(check.get("title", "")), object_name, column, provider_earliest_date, objects, db_available, calendar))]
    if check_type == "recent_minute_session_complete":
        check_id = str(check.get("check_id", ""))
        expected_minutes = int(check.get("expected_minutes", 241) or 241)
        lookback_days = int(check.get("lookback_days", 10) or 10)
        min_row_ratio = float(check.get("min_row_ratio", 0.95) or 0.95)
        return [_cached_check(check_cache, f"recent_minute_session_complete:{check_id}:{object_name}:{expected_minutes}:{lookback_days}:{min_row_ratio}", lambda: _recent_minute_session_check(check_id, str(check.get("title", "")), object_name, expected_minutes, lookback_days, min_row_ratio, objects, db_available, calendar))]
    if check_type == "calendar_continuity_90d":
        return [_calendar_continuity_check(calendar, db_available)]
    if check_type == "long_empty":
        check_id = str(check.get("check_id", ""))
        return [_cached_check(check_cache, f"long_empty:{check_id}", lambda: _long_empty_check(check_id, str(check.get("title", "")), _string_list(check.get("required_objects", [])), objects, db_available, calendar))]
    if check_type == "market_data_contract":
        metric_names = _string_list(check.get("metrics", []))
        index_code = str(check.get("index_code", "000001"))
        required_objects = _string_list(check.get("required_objects", []))
        return _market_data_contract_checks(metric_names, index_code, required_objects, objects, db_available, calendar, check_cache)
    return [CheckSpec(f"unknown_check_type:{check_type}", f"未知检查类型 {check_type}", "unknown", "未执行", "检查配置无法识别")]


def _logic_rule_check(profile: dict[str, object]) -> CheckSpec:
    if profile == {}:
        return CheckSpec("logic_rule_registered", "逻辑健康规则已登记", "unhealthy", "异常", "缺少本条 capability 的逻辑健康规则")
    return CheckSpec("logic_rule_registered", "逻辑健康规则已登记", "healthy", "健康")


def _database_check(db_available: bool) -> CheckSpec:
    if not db_available:
        return CheckSpec("database_available", "数据库可用", "unhealthy", "异常", DB_UNAVAILABLE_ERROR)
    return CheckSpec("database_available", "数据库可用", "healthy", "正常")


def _table_exists_check(object_name: str, objects: dict[str, dict[str, object]], db_available: bool) -> CheckSpec:
    if not db_available:
        return CheckSpec(f"table_exists:{object_name}", f"依赖表 {object_name}", "unhealthy", "异常", DB_UNAVAILABLE_ERROR)
    object_status = objects.get(object_name, {})
    if not bool(object_status.get("exists", False)):
        return CheckSpec(f"table_exists:{object_name}", f"依赖表 {object_name}", "unhealthy", "异常", "表不存在")
    return CheckSpec(f"table_exists:{object_name}", f"依赖表 {object_name}", "healthy", "正常")


def _indexes_complete_check(object_name: str, objects: dict[str, dict[str, object]], db_available: bool) -> CheckSpec:
    if not db_available:
        return CheckSpec(f"indexes_complete:{object_name}", f"依赖表 {object_name} 索引完整", "unknown", "未执行", DB_UNAVAILABLE_ERROR)
    object_status = objects.get(object_name, {})
    if not bool(object_status.get("exists", False)):
        return CheckSpec(f"indexes_complete:{object_name}", f"依赖表 {object_name} 索引完整", "unknown", "未执行", f"缺少依赖表 {object_name}")
    missing_indexes = object_status.get("missing_indexes", [])
    if isinstance(missing_indexes, list) and missing_indexes != []:
        return CheckSpec(f"indexes_complete:{object_name}", f"依赖表 {object_name} 索引完整", "warning", "警告", "缺少索引: " + ", ".join(str(item) for item in missing_indexes))
    return CheckSpec(f"indexes_complete:{object_name}", f"依赖表 {object_name} 索引完整", "healthy", "正常")


def _has_scoped_rows(object_name: str, object_status: dict[str, object]) -> bool:
    scope = _stock_scope_clause(object_name)
    if not scope:
        return int(object_status.get("row_count", 0) or 0) > 0
    # Physical table statistics include retained out-of-scope records.
    frame = query_dataframe(f"select exists(select 1 from {object_name} where true {scope}) as has_rows")
    return not frame.empty and bool(frame.iloc[0].get("has_rows", False))


def _table_non_empty_check(object_name: str, objects: dict[str, dict[str, object]], db_available: bool) -> CheckSpec:
    if not db_available:
        return CheckSpec(f"table_non_empty:{object_name}", f"依赖表 {object_name} 非空", "unknown", "未执行", DB_UNAVAILABLE_ERROR)
    object_status = objects.get(object_name, {})
    if not bool(object_status.get("exists", False)):
        return CheckSpec(f"table_non_empty:{object_name}", f"依赖表 {object_name} 非空", "unknown", "未执行", f"缺少依赖表 {object_name}")
    if not _has_scoped_rows(object_name, object_status):
        return CheckSpec(f"table_non_empty:{object_name}", f"依赖表 {object_name} 非空", "warning", "警告", "表为空")
    return CheckSpec(f"table_non_empty:{object_name}", f"依赖表 {object_name} 非空", "healthy", "正常")


def _trade_calendar_available_check(calendar: dict[str, object], db_available: bool) -> CheckSpec:
    if not db_available:
        return CheckSpec("trade_calendar_available", "交易日历可用", "unhealthy", "异常", DB_UNAVAILABLE_ERROR)
    if str(calendar.get("status", "unhealthy")) != "healthy":
        return CheckSpec("trade_calendar_available", "交易日历可用", "unhealthy", "异常", _join_issues(calendar.get("issues", []), "交易日历不可用"))
    return CheckSpec("trade_calendar_available", "交易日历可用", "healthy", "正常")


def _calendar_rule_check(check_id: str, title: str, success_text: str, calendar: dict[str, object], db_available: bool, unavailable_text: str) -> CheckSpec:
    if not db_available or str(calendar.get("status", "unhealthy")) != "healthy":
        return CheckSpec(check_id, title, "unknown", "未执行", unavailable_text)
    return CheckSpec(check_id, title, "healthy", success_text)


def _reference_table_check(check_id: str, title: str, object_name: str, result_text: str, objects: dict[str, dict[str, object]], db_available: bool) -> CheckSpec:
    if not db_available:
        return CheckSpec(check_id, title, "unknown", "未执行", DB_UNAVAILABLE_ERROR)
    object_status = objects.get(object_name, {})
    if not bool(object_status.get("exists", False)):
        return CheckSpec(check_id, title, "unhealthy", "异常", f"缺少依赖表 {object_name}")
    if not _has_scoped_rows(object_name, object_status):
        return CheckSpec(check_id, title, "warning", "警告", f"依赖表 {object_name} 为空")
    return CheckSpec(check_id, title, "healthy", result_text)


def _capability_key_rule_check(key_fields: list[str]) -> CheckSpec:
    if key_fields == []:
        return CheckSpec("capability_key_unique_rule", "capability 主键唯一", "not_applicable", "不适用")
    title = "同一 " + "/".join(key_fields) + " 唯一"
    return CheckSpec("capability_key_unique_rule", title, "healthy", "正常")


def _fixed_field_check(check_id: str, title: str) -> CheckSpec:
    return CheckSpec(check_id, title, "healthy", "正常")


def _duplicate_check(object_name: str, objects: dict[str, dict[str, object]], db_available: bool) -> CheckSpec:
    title = f"{object_name} 主键重复"
    if not db_available:
        return CheckSpec(f"primary_key_duplicate_absent:{object_name}", title, "unknown", "未执行", DB_UNAVAILABLE_ERROR)
    if not _object_exists(object_name, objects):
        return CheckSpec(f"primary_key_duplicate_absent:{object_name}", title, "unknown", "未执行", f"缺少依赖表 {object_name}")
    columns = OBJECT_PRIMARY_KEYS.get(object_name, ())
    if columns == ():
        return CheckSpec(f"primary_key_duplicate_absent:{object_name}", title, "not_applicable", "不适用")
    object_status = objects.get(object_name, {})
    primary_key_index = OBJECT_PRIMARY_KEY_INDEXES.get(object_name, "")
    missing_indexes = object_status.get("missing_indexes", [])
    if primary_key_index != "" and isinstance(missing_indexes, list) and primary_key_index not in missing_indexes:
        return CheckSpec(f"primary_key_duplicate_absent:{object_name}", title, "healthy", "无")
    if primary_key_index != "":
        return CheckSpec(f"primary_key_duplicate_absent:{object_name}", title, "unknown", "未执行", f"缺少主键索引 {primary_key_index}，无法轻量验证主键重复")
    column_sql = ", ".join(columns)
    frame = query_dataframe(f"select count(*)::int as duplicate_group_count from (select {column_sql} from {object_name} where true {_stock_scope_clause(object_name)} group by {column_sql} having count(*) > 1 limit 1) duplicated")
    if frame.empty:
        return CheckSpec(f"primary_key_duplicate_absent:{object_name}", title, "unknown", "未执行", "主键重复检查查询无结果")
    duplicate_group_count = int(frame.iloc[0].get("duplicate_group_count", 0) or 0)
    if duplicate_group_count > 0:
        return CheckSpec(f"primary_key_duplicate_absent:{object_name}", title, "unhealthy", "异常", "存在主键重复记录")
    return CheckSpec(f"primary_key_duplicate_absent:{object_name}", title, "healthy", "无")


def _ohlc_check(object_name: str, objects: dict[str, dict[str, object]], db_available: bool) -> CheckSpec:
    if not db_available:
        return CheckSpec(f"ohlc_valid:{object_name}", f"{object_name} OHLC 合法", "unknown", "未执行", DB_UNAVAILABLE_ERROR)
    if not _object_exists(object_name, objects):
        return CheckSpec(f"ohlc_valid:{object_name}", f"{object_name} OHLC 合法", "unknown", "未执行", f"缺少依赖表 {object_name}")
    window_clause = _recent_window_clause(object_name)
    frame = query_dataframe(
        f"""
        select count(*)::int as invalid_count
        from {object_name}
        where open is not null
          and high is not null
          and low is not null
          and close is not null
          and (low > high or open < low or open > high or close < low or close > high)
          {window_clause}
        """
    )
    return _count_check_result(f"ohlc_valid:{object_name}", f"{object_name} OHLC 合法", frame, "OHLC 关系异常")


def _non_negative_number_check(object_name: str, column: str, objects: dict[str, dict[str, object]], db_available: bool) -> CheckSpec:
    if column == "":
        return CheckSpec(f"non_negative:{object_name}", f"{object_name} 数值合法", "not_applicable", "不适用")
    if not db_available:
        return CheckSpec(f"non_negative:{object_name}:{column}", f"{object_name} {column} 数值合法", "unknown", "未执行", DB_UNAVAILABLE_ERROR)
    if not _object_exists(object_name, objects):
        return CheckSpec(f"non_negative:{object_name}:{column}", f"{object_name} {column} 数值合法", "unknown", "未执行", f"缺少依赖表 {object_name}")
    window_clause = _recent_window_clause(object_name)
    frame = query_dataframe(f"select count(*)::int as invalid_count from {object_name} where {column} is not null and {column} < 0 {window_clause}")
    return _count_check_result(f"non_negative:{object_name}:{column}", f"{object_name} {column} 数值合法", frame, f"{column} 出现负数")


def _money_flow_value_check(object_name: str, objects: dict[str, dict[str, object]], db_available: bool) -> CheckSpec:
    if object_name == "":
        return CheckSpec("money_flow_values_valid", "inflow/outflow/net_inflow 数值合法", "not_applicable", "不适用")
    if not db_available:
        return CheckSpec("money_flow_values_valid", "inflow/outflow/net_inflow 数值合法", "unknown", "未执行", DB_UNAVAILABLE_ERROR)
    if not _object_exists(object_name, objects):
        return CheckSpec("money_flow_values_valid", "inflow/outflow/net_inflow 数值合法", "unknown", "未执行", f"缺少依赖表 {object_name}")
    columns = _table_columns(object_name)
    value_columns = [column for column in ("inflow", "outflow", "net_inflow") if column in columns]
    if value_columns == []:
        return CheckSpec("money_flow_values_valid", "inflow/outflow/net_inflow 数值合法", "unknown", "未执行", "本地依赖表未提供 inflow/outflow/net_inflow 字段，无法执行资金流数值检查")
    clauses = " or ".join(f"{column} is null or {column}::text in ('NaN', 'Infinity', '-Infinity')" for column in value_columns)
    window_clause = _recent_window_clause(object_name)
    frame = query_dataframe(f"select count(*)::int as invalid_count from {object_name} where ({clauses}) {window_clause}")
    return _count_check_result("money_flow_values_valid", "inflow/outflow/net_inflow 数值合法", frame, "资金流字段出现非法数值")


def _concept_money_flow_value_check(target_trade_date: str, db_available: bool = True) -> CheckSpec:
    title = "inflow/outflow/net_inflow 数值合法"
    if not db_available:
        return CheckSpec("money_flow_values_valid", title, "unknown", "未执行", DB_UNAVAILABLE_ERROR)
    if not _is_iso_date(target_trade_date):
        return CheckSpec("money_flow_values_valid", title, "unknown", "未执行", "无法确定最新已完成交易日")
    try:
        report = load_scoped_concept_report("money_flow", [], target_trade_date, target_trade_date)
    except Exception as error:
        return CheckSpec("money_flow_values_valid", title, "unknown", "未执行", f"本地定日概念资金流读取失败: {type(error).__name__}")
    if report.missing_keys:
        return CheckSpec("money_flow_values_valid", title, "unhealthy", "异常", f"{target_trade_date} 概念资金流缺口 {len(report.missing_keys)} 组")
    if not report.expected_keys:
        return CheckSpec("money_flow_values_valid", title, "not_applicable", "范围内无概念")
    invalid_count = sum(
        1
        for item in report.items
        if any(value is None or not math.isfinite(float(value)) for value in (item.inflow, item.outflow, item.net_inflow))
    )
    if invalid_count > 0:
        return CheckSpec("money_flow_values_valid", title, "unhealthy", "异常", f"概念资金流快照出现空值或非法数值: {invalid_count} 条")
    return CheckSpec("money_flow_values_valid", title, "healthy", f"{target_trade_date} 快照 {len(report.items)} 条均为有限数值")


def _recent_dated_coverage(
    object_name: str, column: str, earliest: str, schemas: tuple[bool, bool],
) -> tuple[int, int, int, bool] | None:
    if object_name == "fact.concept_daily_1d":
        observed = f"""
            {_effective_concept_membership_ctes()},
            member_state as (
                select trade_date,bool_and(outside or inactive) as known_exclusion
                from assessed_members group by trade_date
            ), issue_counts as (
                select trade_date,count(*) as issue_count from concept_membership_issues group by trade_date
            ), observed_days as (
                select distinct member.trade_date from assessed_members member
                join fact.concept_daily_1d bar using (trade_date,concept_id)
                where member.eligible
            ), recent_days as (
                select day.trade_date,coalesce(issues.issue_count,0) as identity_issues,
                       observed.trade_date is not null as observed
                from trade_dates day left join member_state state using (trade_date)
                left join issue_counts issues using (trade_date)
                left join observed_days observed using (trade_date)
                where state.known_exclusion is not true or issues.issue_count > 0
            )
        """
    else:
        matching_time = (
            f"bar.{column} = day.trade_date" if column == "trade_date"
            else f"bar.{column} >= day.trade_date and bar.{column} < day.trade_date + 1"
        )
        observed = f"""
            recent_days as (
                select day.trade_date,
                       (select count(*) from coverage_identity_issues where trade_date = day.trade_date) as identity_issues,
                       exists (
                           select from {object_name} bar
                           join coverage_roster roster on (roster.market,roster.code)=(bar.market,bar.code)
                           where roster.trade_date = day.trade_date and {matching_time}
                       ) as observed
                from trade_dates day
            )
        """
    frame = query_dataframe(
        f"""
        with coverage_bounds as (
            select greatest((current_date - interval '90 days')::date, %s::date) as first_day,
                   current_date - 1 as last_day, array[]::text[] as codes
        ), {_recent_health_coverage_ctes(schemas)},
        trade_dates as (select trade_date from coverage_days where is_open),
        {observed}
        select count(*) filter (where observed)::int as actual_days, count(*)::int as expected_days,
               coalesce(sum(identity_issues), 0)::int as identity_issues,
               exists (select from trade_dates) as has_calendar
        from recent_days
        """,
        (earliest,),
    )
    if frame.empty:
        return None
    row = frame.iloc[0]
    return int(row["actual_days"]), int(row["expected_days"]), int(row["identity_issues"]), bool(row["has_calendar"])


def _minute_gap_counts(
    first_day: str, last_day: str, schemas: tuple[bool, bool], *, recent: bool = False,
) -> dict[str, tuple[int, int]] | None:
    lower = "greatest((current_date - interval '90 days')::date, %s::date)" if recent else "%s::date"
    upper = "current_date - 1" if recent else "%s::date"
    frame = query_dataframe(
        f"""
        with coverage_bounds as (
            select {lower} as first_day, {upper} as last_day, array[]::text[] as codes
        ), {_health_coverage_ctes(schemas)},
        scoped_gaps as (
            select gap.trade_date,gap.market,gap.code,
                   state.code is not null and not state.covered_suspension as missing,
                   state.code is null and not {_inactive_identity_sql('gap')} as unresolved_identity
            from market_data_capture_gaps gap join coverage_days day on day.trade_date = gap.trade_date
            left join coverage_rows state on (state.trade_date,state.code)=(gap.trade_date,gap.code)
                and gap.market in ('',state.market)
            where gap.capability_id = 'stocks.quotes.intraday' and day.is_open and gap.status <> 'resolved'
              and not ({_archived_outside_stock('gap.market','gap.code')})
        )
        select trade_date::text as trade_date, count(*) filter (where missing)::int as unresolved_keys,
               count(*) filter (where unresolved_identity)::int as unresolved_identities
        from scoped_gaps group by trade_date
        union all select null,0,0 where not exists (select from scoped_gaps)
        """,
        (first_day,) if recent else (first_day, last_day),
    )
    if not {"trade_date", "unresolved_keys", "unresolved_identities"}.issubset(frame.columns):
        return None
    return {
        str(row.trade_date): (int(row.unresolved_keys), int(row.unresolved_identities))
        for row in frame.itertuples(index=False)
        if row.trade_date is not None
    }


def _recent_coverage_check(check_id: str, title: str, object_name: str, column: str, provider_earliest_date: str, objects: dict[str, dict[str, object]], db_available: bool, calendar: dict[str, object]) -> CheckSpec:
    if title == "":
        title = f"{object_name} 最近 90 天覆盖"
    if not db_available:
        return CheckSpec(check_id, title, "unknown", "未执行", DB_UNAVAILABLE_ERROR)
    if str(calendar.get("status", "unhealthy")) != "healthy":
        return CheckSpec(check_id, title, "unknown", "未执行", "交易日历不可用，无法判断覆盖缺口")
    if not _object_exists(object_name, objects):
        return CheckSpec(check_id, title, "unknown", "未执行", f"缺少依赖表 {object_name}")
    if not _is_iso_date(provider_earliest_date):
        return CheckSpec(check_id, title, "unknown", "未执行", f"provider_earliest_date 配置非法: {provider_earliest_date}")
    if object_name in _DATED_COVERAGE_OBJECTS:
        return _recent_dated_coverage_check(check_id, title, object_name, column, provider_earliest_date)
    frame = query_dataframe(
        f"""
        select count(distinct {column}::date)::int as actual_days
        from {object_name}
        where {column} >= greatest((current_date - interval '90 days')::date, %s::date)
          and {column} < current_date
          {_stock_scope_clause(object_name)}
        """,
        (provider_earliest_date,),
    )
    if frame.empty:
        return CheckSpec(check_id, title, "unknown", "未执行", "覆盖检查查询无结果")
    actual_days = int(frame.iloc[0].get("actual_days", 0) or 0)
    expected_frame = query_dataframe(
        """
        select count(*)::int as expected_days
        from ref.trade_calendar
        where exchange = 'SHSE' and is_open
          and trade_date >= greatest((current_date - interval '90 days')::date, %s::date)
          and trade_date < current_date
        """,
        (provider_earliest_date,),
    )
    if expected_frame.empty:
        return CheckSpec(check_id, title, "unknown", "未执行", "交易日历覆盖分母查询无结果")
    expected_days = int(expected_frame.iloc[0].get("expected_days", 0) or 0)
    if expected_days <= 0:
        return CheckSpec(check_id, title, "unknown", "未执行", "provider 起点后的最近窗口没有交易日记录")
    if actual_days <= 0:
        return CheckSpec(check_id, title, "unhealthy", "异常", f"provider 起点 {provider_earliest_date} 后的最近窗口没有本地覆盖数据")
    if actual_days < expected_days:
        detail = f"provider 起点 {provider_earliest_date} 后的最近窗口覆盖 {actual_days}/{expected_days} 个交易日"
        return CheckSpec(check_id, title, "warning", "警告", detail)
    return CheckSpec(check_id, title, "healthy", "正常")


def _recent_dated_coverage_check(
    check_id: str, title: str, object_name: str, column: str, provider_earliest_date: str,
) -> CheckSpec:
    schemas = _recovery_scope_availability()
    if schemas is None:
        return CheckSpec(check_id, title, "unknown", "未执行", _STOCK_IDENTITY_UNAVAILABLE)
    coverage = _recent_dated_coverage(object_name, column, provider_earliest_date, schemas)
    if coverage is None:
        return CheckSpec(check_id, title, "unknown", "未执行", "覆盖检查查询无结果")
    actual_days, expected_days, identity_issues, has_calendar = coverage
    if expected_days == 0:
        if object_name == "fact.concept_daily_1d" and has_calendar:
            return CheckSpec(check_id, title, "not_applicable", "范围内无概念")
        return CheckSpec(check_id, title, "unknown", "未执行", "provider 起点后的最近窗口没有交易日记录")
    gap_count = 0
    if object_name == "fact.stock_bar_1m":
        gaps = _minute_gap_counts(provider_earliest_date, "", schemas, recent=True)
        if gaps is None:
            return CheckSpec(check_id, title, "warning", "警告", "近 90 天逐股票分钟缺口查询无有效结果")
        gap_count = sum(gap[0] for gap in gaps.values())
        identity_issues += sum(gap[1] for gap in gaps.values())
    if actual_days == expected_days and not (gap_count or identity_issues):
        return CheckSpec(check_id, title, "healthy", "正常")
    detail = f"provider 起点 {provider_earliest_date} 后的最近窗口覆盖 {actual_days}/{expected_days} 个交易日"
    if gap_count:
        detail += f"；尚有 {gap_count} 个逐股票分钟缺口"
    if identity_issues:
        detail += f"；{identity_issues} 项身份未核实"
    status, result = ("unhealthy", "异常") if actual_days == 0 else ("warning", "警告")
    return CheckSpec(check_id, title, status, result, detail)


def _recent_minute_session_check(
    check_id: str,
    title: str,
    object_name: str,
    expected_minutes: int,
    lookback_days: int,
    min_row_ratio: float,
    objects: dict[str, dict[str, object]],
    db_available: bool,
    calendar: dict[str, object],
) -> CheckSpec:
    if check_id == "":
        check_id = f"recent_minute_session_complete:{object_name}"
    if title == "":
        title = f"{object_name} 最近交易日分钟完整性"
    if not db_available:
        return CheckSpec(check_id, title, "unknown", "未执行", DB_UNAVAILABLE_ERROR)
    if str(calendar.get("status", "unhealthy")) != "healthy":
        return CheckSpec(check_id, title, "unknown", "未执行", "交易日历不可用，无法判断分钟完整性")
    if not _object_exists(object_name, objects):
        return CheckSpec(check_id, title, "unknown", "未执行", f"缺少依赖表 {object_name}")
    if expected_minutes <= 0 or lookback_days <= 0:
        return CheckSpec(check_id, title, "unknown", "未执行", "分钟完整性检查配置非法")
    schemas = _recovery_scope_availability()
    if schemas is None:
        return CheckSpec(check_id, title, "unknown", "未执行", _STOCK_IDENTITY_UNAVAILABLE)
    expected_frame = query_dataframe(
        f"""
        with {_COMPLETED_TRADE_DAYS_SQL}
        select trade_date::text as trade_date from completed_trade_days
        where trade_date >= (now() at time zone 'Asia/Shanghai')::date - %s::int
          and (trade_date < (now() at time zone 'Asia/Shanghai')::date
               or (now() at time zone 'Asia/Shanghai')::time >= time '15:10')
        order by trade_date desc
        """,
        (lookback_days,),
    )
    if expected_frame.empty:
        return CheckSpec(check_id, title, "unknown", "未执行", "最近窗口没有已完成交易日")
    expected_days = [str(value) for value in expected_frame["trade_date"].tolist()]
    first_day = min(expected_days)
    last_day = max(expected_days)
    frame = query_dataframe(
        f"""
        with coverage_bounds as (
            select %s::date as first_day, %s::date as last_day, array[]::text[] as codes
        ), {_health_coverage_ctes(schemas)}, expected_by_day as (
            select trade_date,count(*) filter (where not covered_suspension)::int as expected_stocks
            from coverage_rows group by trade_date
        ), minute_counts as (
            select
                bars.{OBJECT_TIME_COLUMNS[object_name]}::date as trade_date,
                bars.{OBJECT_TIME_COLUMNS[object_name]}::time as minute_time,
                count(distinct (bars.market,bars.code))::int as row_count
            from {object_name} bars
            join coverage_rows roster on (roster.market,roster.code,roster.trade_date)
                = (bars.market,bars.code,bars.{OBJECT_TIME_COLUMNS[object_name]}::date)
            where bars.{OBJECT_TIME_COLUMNS[object_name]} >= %s::timestamp
              and bars.{OBJECT_TIME_COLUMNS[object_name]} <= %s::timestamp
              and bars.{OBJECT_TIME_COLUMNS[object_name]}::date = any(%s::date[])
              and not roster.independently_halted
              and (
                  bars.{OBJECT_TIME_COLUMNS[object_name]}::time between time '09:31' and time '11:30'
                  or bars.{OBJECT_TIME_COLUMNS[object_name]}::time between time '13:01' and time '15:00'
              )
            group by 1, 2
        )
        select
            expected.trade_date::text as trade_date,
            expected.expected_stocks,
            count(minutes.minute_time)::int as minute_count,
            sum(row_count)::bigint as total_rows,
            min(minute_time)::text as first_minute,
            max(minute_time)::text as last_minute,
            coalesce(min(row_count), 0)::int as min_rows_per_minute,
            coalesce(max(row_count), 0)::int as max_rows_per_minute
        from expected_by_day expected
        left join minute_counts minutes using (trade_date)
        group by expected.trade_date,expected.expected_stocks
        order by expected.trade_date desc
        """,
        (first_day, last_day, f"{first_day} 09:31:00", f"{last_day} 15:00:00", expected_days),
    )
    rows_by_day = {str(row["trade_date"]): row for row in frame.to_dict("records")}
    issues: list[str] = []
    gap_counts: dict[str, tuple[int, int]] = {}
    if object_name == "fact.stock_bar_1m":
        scoped_gaps = _minute_gap_counts(first_day, last_day, schemas)
        if scoped_gaps is None:
            return CheckSpec(check_id, title, "warning", "警告", "逐股票分钟缺口查询无有效结果")
        gap_counts = scoped_gaps
    for trade_date in expected_days:
        row = rows_by_day.get(trade_date, {})
        unresolved_keys, unresolved_identities = gap_counts.get(trade_date, (0, 0))
        if unresolved_keys:
            issues.append(f"{trade_date} 尚有 {unresolved_keys} 个股票日缺口")
        if unresolved_identities:
            issues.append(f"{trade_date} 尚有 {unresolved_identities} 个股票身份未核实")
        minute_count = int(row.get("minute_count", 0) or 0)
        min_rows = int(row.get("min_rows_per_minute", 0) or 0)
        max_rows = int(row.get("max_rows_per_minute", 0) or 0)
        expected_stocks = int(row.get("expected_stocks", 0) or 0)
        if row and expected_stocks == 0 and not unresolved_identities:
            continue
        if minute_count <= 0:
            issues.append(f"{trade_date} 无 1m 数据")
            continue
        first_minute = _minute_text(str(row.get("first_minute", "")))
        last_minute = _minute_text(str(row.get("last_minute", "")))
        day_issues: list[str] = []
        if minute_count < expected_minutes:
            day_issues.append(f"分钟数 {minute_count}/{expected_minutes}")
        if first_minute != "09:31" or last_minute != "15:00":
            day_issues.append(f"首尾分钟 {first_minute}-{last_minute}")
        if min_rows < expected_stocks * min_row_ratio:
            day_issues.append(f"每分钟股票数 {min_rows}-{max_rows}，预期 {expected_stocks}")
        if day_issues != []:
            issues.append(f"{trade_date} " + "，".join(day_issues))
    if issues != []:
        return CheckSpec(check_id, title, "warning", "警告", "；".join(issues[:8]))
    return CheckSpec(check_id, title, "healthy", f"最近 {len(expected_days)} 个已完成交易日完整")


def _calendar_continuity_check(calendar: dict[str, object], db_available: bool) -> CheckSpec:
    if not db_available:
        return CheckSpec("calendar_continuity_90d", "交易日历最近 90 天连续覆盖", "unknown", "未执行", DB_UNAVAILABLE_ERROR)
    if str(calendar.get("status", "unhealthy")) != "healthy":
        return CheckSpec("calendar_continuity_90d", "交易日历最近 90 天连续覆盖", "unhealthy", "异常", _join_issues(calendar.get("issues", []), "交易日历不可用"))
    return CheckSpec("calendar_continuity_90d", "交易日历最近 90 天连续覆盖", "healthy", "正常")


def _long_empty_check(check_id: str, title: str, required_objects: list[str], objects: dict[str, dict[str, object]], db_available: bool, calendar: dict[str, object]) -> CheckSpec:
    if title == "":
        title = "长期无数据检查"
    if not db_available:
        return CheckSpec(check_id, title, "unknown", "未执行", DB_UNAVAILABLE_ERROR)
    if str(calendar.get("status", "unhealthy")) != "healthy":
        return CheckSpec(check_id, title, "unknown", "未执行", "交易日历不可用，无法判断长期无数据")
    missing = [object_name for object_name in required_objects if not _object_exists(object_name, objects)]
    if missing != []:
        return CheckSpec(check_id, title, "unknown", "未执行", "缺少依赖表 " + ", ".join(missing))
    return CheckSpec(check_id, title, "healthy", "正常")


MARKET_DATA_CONTRACT_REQUIRED_OBJECTS = (
    "fact.index_bar_1d",
    "fact.concept_daily_1d",
    "fact.stock_daily_1d",
    "fact.board_daily_1d",
    "ref.index",
    "ref.stock",
    "ref.concept",
    "ref.concept_stock_membership",
)

MARKET_DATA_CONTRACT_EXPECTATIONS: dict[str, tuple[int, str, str]] = {
    "first_stage_index_trade_date_count": (6, "eq", "第一阶段核心指数最近 6 根日线"),
    "first_stage_index_core_null_count": (0, "eq", "第一阶段核心指数核心字段非空"),
    "first_stage_index_invalid_volume_amount_count": (0, "eq", "第一阶段核心指数成交量和成交额为正"),
    "first_stage_ref_index_missing_count": (0, "eq", "第一阶段核心指数存在目录元数据"),
    "first_stage_ref_index_bad_name_count": (0, "eq", "第一阶段核心指数名称有效"),
    "first_stage_concept_trade_date_count": (3, "eq", "第一阶段概念最近 3 个交易日"),
    "first_stage_incomplete_concept_count": (0, "eq", "第一阶段概念日线覆盖完整"),
    "first_stage_concept_core_invalid_count": (0, "eq", "第一阶段概念涨跌幅和成交额有效"),
    "second_stage_trade_date_count": (8, "eq", "第二阶段概念最近 8 个交易日"),
    "second_stage_incomplete_concept_count": (0, "eq", "第二阶段概念日线覆盖完整"),
    "second_stage_null_pct_chg_count": (0, "eq", "第二阶段概念涨跌幅非空"),
    "second_stage_invalid_amount_count": (0, "eq", "第二阶段概念成交额为正"),
    "second_stage_missing_member_stock_count": (0, "eq", "第二阶段概念成分匹配当日个股日线"),
    "second_stage_missing_member_pre_close_count": (0, "eq", "第二阶段概念成分前收完整"),
    "second_stage_invalid_market_code_count": (0, "eq", "第二阶段概念成分市场和代码前缀一致"),
    "second_stage_amount_mismatch_count": (0, "eq", "第二阶段概念成交额可由成分股重算一致"),
    "second_stage_pct_chg_mismatch_count": (0, "eq", "第二阶段概念涨跌幅可由成分股重算一致"),
    "global_latest_date_mismatch_count": (0, "eq", "核心事实表最新交易日一致"),
    "global_duplicate_concept_key_count": (0, "eq", "概念日线主键不重复"),
    "global_duplicate_stock_key_count": (0, "eq", "个股日线主键不重复"),
    "global_duplicate_board_key_count": (0, "eq", "板块日线主键不重复"),
    "global_duplicate_index_key_count": (0, "eq", "指数日线主键不重复"),
    "global_board_daily_core_null_count": (0, "eq", "板块日线当日核心字段非空"),
    "global_stock_daily_core_null_count": (0, "eq", "个股日线当日核心字段非空"),
    "global_stock_daily_invalid_volume_count": (0, "eq", "当日非停牌个股正成交额对应正整数股数"),
    "global_stock_daily_without_ref_count": (0, "eq", "当日个股日线匹配股票目录"),
    "global_active_stock_without_daily_count": (0, "eq", "有效股票有当日日线"),
    "global_missing_board_type_column_count": (0, "eq", "股票目录提供 board_type 字段"),
    "global_blank_board_type_count": (0, "eq", "股票目录 board_type 非空"),
    "global_board_type_listing_board_mismatch_count": (0, "eq", "股票目录 board_type 与 listing_board 一致"),
    "global_index_daily_without_ref_count": (0, "eq", "当日指数日线匹配指数目录"),
    "global_ref_index_bad_name_count": (0, "eq", "指数目录名称有效"),
}


def _market_data_contract_checks(
    metric_names: list[str],
    index_code: str,
    required_objects: list[str],
    objects: dict[str, dict[str, object]],
    db_available: bool,
    calendar: dict[str, object],
    check_cache: dict[str, object],
) -> list[CheckSpec]:
    if metric_names == []:
        metric_names = list(MARKET_DATA_CONTRACT_EXPECTATIONS.keys())
    required = required_objects or list(MARKET_DATA_CONTRACT_REQUIRED_OBJECTS)
    unavailable_check = _market_data_contract_unavailable(metric_names, required, objects, db_available, calendar)
    if unavailable_check is not None:
        if (
            db_available and calendar.get("status") == "healthy"
            and all(_object_exists(name, objects) for name in ("fact.index_bar_1d", "ref.index"))
            and any(name.startswith(("first_stage_index_", "first_stage_ref_index_")) for name in metric_names)
        ):
            cache_key = f"health_reference_index:{index_code}"
            if cache_key not in check_cache:
                check_cache[cache_key] = _query_reference_index_contract_metrics(index_code)
            index_metrics = check_cache[cache_key]
            if isinstance(index_metrics, dict):
                return [
                    _market_data_contract_check(name, index_metrics) if name in index_metrics else check
                    for name, check in zip(metric_names, unavailable_check, strict=True)
                ]
        return unavailable_check
    metrics = _cached_market_data_contract_metrics(check_cache, index_code)
    if metrics == {}:
        return [_unknown_market_data_contract_check(metric_name, "市场数据契约查询无结果") for metric_name in metric_names]
    return [_market_data_contract_check(metric_name, metrics) for metric_name in metric_names]


def _market_data_contract_unavailable(metric_names: list[str], required_objects: list[str], objects: dict[str, dict[str, object]], db_available: bool, calendar: dict[str, object]) -> list[CheckSpec] | None:
    if not db_available:
        return [_unknown_market_data_contract_check(metric_name, DB_UNAVAILABLE_ERROR) for metric_name in metric_names]
    if str(calendar.get("status", "unhealthy")) != "healthy":
        return [_unknown_market_data_contract_check(metric_name, "交易日历不可用，无法执行市场数据契约检查") for metric_name in metric_names]
    missing = [object_name for object_name in required_objects if not _object_exists(object_name, objects)]
    if missing != []:
        return [_unknown_market_data_contract_check(metric_name, "缺少依赖表 " + ", ".join(missing)) for metric_name in metric_names]
    return None


def _cached_market_data_contract_metrics(check_cache: dict[str, object], index_code: str) -> dict[str, int]:
    key = f"market_data_contract_metrics:{index_code}"
    cached = check_cache.get(key)
    if isinstance(cached, dict):
        return {str(metric_name): int(value or 0) for metric_name, value in cached.items()}
    metrics = _query_market_data_contract_metrics(index_code)
    check_cache[key] = metrics
    return metrics


def _market_data_contract_check(metric_name: str, metrics: dict[str, int]) -> CheckSpec:
    expected, operator, title = MARKET_DATA_CONTRACT_EXPECTATIONS.get(metric_name, (0, "eq", metric_name))
    is_concept_metric = (
        metric_name.startswith("first_stage_concept") or metric_name.startswith("first_stage_incomplete_concept")
        or metric_name.startswith("second_stage_") or metric_name == "global_duplicate_concept_key_count"
    )
    if is_concept_metric and metric_name != "second_stage_invalid_market_code_count":
        if metrics.get("concept_not_applicable"):
            return CheckSpec(f"market_data_contract:{metric_name}", title, "not_applicable", "范围内无概念")
        if metrics.get("concept_unproven"):
            return _unknown_market_data_contract_check(metric_name, "缺少当日有效概念成员证据")
    if metric_name not in metrics:
        return _unknown_market_data_contract_check(metric_name, "定日股票身份不可读取")
    actual = int(metrics.get(metric_name, 0) or 0)
    passed = actual >= expected if operator == "gte" else actual == expected
    check_id = f"market_data_contract:{metric_name}"
    if passed:
        return CheckSpec(check_id, title, "healthy", f"{actual}")
    operator_text = ">=" if operator == "gte" else "="
    return CheckSpec(check_id, title, "unhealthy", "异常", f"实际 {actual}，期望 {operator_text} {expected}")


def _unknown_market_data_contract_check(metric_name: str, error_text: str) -> CheckSpec:
    title = MARKET_DATA_CONTRACT_EXPECTATIONS.get(metric_name, (0, "eq", metric_name))[2]
    return CheckSpec(f"market_data_contract:{metric_name}", title, "unknown", "未执行", error_text)


def _query_reference_index_contract_metrics(index_code: str) -> dict[str, int]:
    """An independent reference index remains verifiable without a stock roster."""
    frame = query_dataframe(
        f"""
        with {_COMPLETED_TRADE_DAYS_SQL},
        target as (select max(trade_date) as trade_date, %s::text as index_code from completed_trade_days),
        recent_bars as (
            select bar.* from fact.index_bar_1d bar join target on bar.index_code = target.index_code
            where bar.trade_date <= target.trade_date order by bar.trade_date desc limit 6
        )
        select
            (select count(*) from recent_bars)::int as first_stage_index_trade_date_count,
            (select count(*) from recent_bars where open is null or high is null or low is null or close is null
                or pre_close is null or volume is null or amount is null or pct_chg is null)::int as first_stage_index_core_null_count,
            (select count(*) from recent_bars where volume <= 0 or amount <= 0)::int as first_stage_index_invalid_volume_amount_count,
            (select count(*) from target where not exists (
                select from ref.index directory where directory.index_code = target.index_code
            ))::int as first_stage_ref_index_missing_count,
            (select count(*) from ref.index directory join target on directory.index_code = target.index_code
                where nullif(directory.index_name, '') is null or directory.index_name like '%%?%%')::int as first_stage_ref_index_bad_name_count
        """,
        (index_code,),
    )
    return {} if frame.empty else {str(key): int(value) for key, value in frame.iloc[0].items()}


def _query_market_data_contract_metrics(index_code: str) -> dict[str, int]:
    schemas = _recovery_scope_availability()
    if schemas is None:
        return _query_reference_index_contract_metrics(index_code)
    coverage = _health_coverage_ctes(schemas)
    frame = query_dataframe(
        f"""
        with {_COMPLETED_TRADE_DAYS_SQL},
        target as (
            select max(trade_date) as trade_date, %s::varchar as index_code from completed_trade_days
        ), coverage_bounds as (
            select target.trade_date - 20 as first_day, target.trade_date as last_day, array[]::text[] as codes
            from target
        ), {coverage},
        daily_stocks as not materialized (
            select bar.* from fact.stock_daily_1d bar cross join target
            where bar.trade_date = target.trade_date and ({stock_market_condition('bar')}) is true
        ), stock_catalog as not materialized (
            select stock.* from ref.stock stock where {stock_market_condition('stock')}
        ), recent_index_bars as (
            select index_rows.*
            from fact.index_bar_1d index_rows
            cross join target
            where index_rows.index_code = target.index_code
              and index_rows.trade_date <= target.trade_date
            order by index_rows.trade_date desc
            limit 6
        ), trade_dates as (
            select trade_date from coverage_days where is_open order by trade_date desc limit 8
        ), first_stage_trade_dates as (
            select trade_date from trade_dates order by trade_date desc limit 3
        ), {_effective_concept_membership_ctes()}, eligible_concepts as (
            select member.trade_date,member.concept_id,count(*) as member_count
            from assessed_members member
            join ref.concept concept_ref on concept_ref.concept_id = member.concept_id
            where member.eligible and nullif(concept_ref.name, '') is not null
            group by member.trade_date,member.concept_id
            having count(*) <= 500
        ), comparable_concepts as (
            select trade_date,concept_id from assessed_members
            group by trade_date,concept_id
            having bool_and(eligible)
        ), concept_coverage as (
            select eligible_concepts.concept_id,
                   bool_and(concept_rows.trade_date is not null) as complete
            from eligible_concepts
            left join fact.concept_daily_1d concept_rows
              on concept_rows.concept_id = eligible_concepts.concept_id
             and concept_rows.trade_date = eligible_concepts.trade_date
            group by eligible_concepts.concept_id
        ), first_stage_concept_coverage as (
            select eligible_concepts.concept_id,
                   bool_and(concept_rows.trade_date is not null) as complete
            from eligible_concepts
            join first_stage_trade_dates using (trade_date)
            left join fact.concept_daily_1d concept_rows
              on concept_rows.concept_id = eligible_concepts.concept_id
             and concept_rows.trade_date = eligible_concepts.trade_date
            group by eligible_concepts.concept_id
        ), current_members as (
            select member.concept_id,member.market as stock_market,member.code as stock_code
            from assessed_members member
            join eligible_concepts using (trade_date,concept_id)
            cross join target
            where member.trade_date = target.trade_date and member.eligible
        ), stock_history as (
            select stock_rows.market,stock_rows.code,stock_rows.trade_date,stock_rows.close,stock_rows.pct_chg,
                   stock_rows.amount,stock_rows.is_st,stock_rows.is_suspended,
                   lag(stock_rows.close) over(partition by stock_rows.market,stock_rows.code order by stock_rows.trade_date) as pre_close
            from coverage_rows state
            join fact.stock_daily_1d stock_rows using (market,code,trade_date)
            where state.bar_count = 1 and not state.independently_halted
              and stock_rows.is_suspended is distinct from true
        ), current_stock as (
            select stock_history.*
            from stock_history
            cross join target
            where stock_history.trade_date = target.trade_date
        ), expected_concept as (
            select current_members.concept_id,
                   sum(current_stock.amount) filter (
                       where coalesce(current_stock.is_suspended, false) = false
                         and coalesce(current_stock.is_st, false) = false
                         and current_stock.close is not null
                         and current_stock.pre_close is not null
                         and current_stock.amount > 0
                   ) as amount,
                   sum(current_stock.pct_chg * current_stock.amount) filter (
                       where coalesce(current_stock.is_suspended, false) = false
                         and coalesce(current_stock.is_st, false) = false
                         and current_stock.pct_chg is not null
                         and current_stock.amount > 0
                   ) / nullif(sum(current_stock.amount) filter (
                       where coalesce(current_stock.is_suspended, false) = false
                         and coalesce(current_stock.is_st, false) = false
                         and current_stock.pct_chg is not null
                         and current_stock.amount > 0
                   ), 0) as pct_chg
            from current_members
            left join current_stock
              on current_stock.market = current_members.stock_market
             and current_stock.code = current_members.stock_code
            group by current_members.concept_id
        ), current_concept as (
            select concept_rows.concept_id, concept_rows.amount, concept_rows.pct_chg
            from fact.concept_daily_1d concept_rows
            cross join target
            join eligible_concepts on (eligible_concepts.concept_id,eligible_concepts.trade_date)
                                     = (concept_rows.concept_id,concept_rows.trade_date)
            join comparable_concepts on (comparable_concepts.concept_id,comparable_concepts.trade_date)
                                       = (concept_rows.concept_id,concept_rows.trade_date)
            where concept_rows.trade_date = target.trade_date
        ), latest_dates as (
            select 'fact.index_bar_1d' as table_name, max(index_rows.trade_date) as trade_date
            from fact.index_bar_1d index_rows
            cross join target
            where index_rows.trade_date <= target.trade_date
            union all
            select 'fact.concept_daily_1d', max(concept_rows.trade_date)
            from fact.concept_daily_1d concept_rows
            join eligible_concepts using (concept_id,trade_date)
            union all
            select 'fact.stock_daily_1d', max(stock_rows.trade_date)
            from fact.stock_daily_1d stock_rows
            cross join target
            where stock_rows.trade_date <= target.trade_date and ({stock_market_condition('stock_rows')}) is true
              and exists (select from coverage_roster roster
                          where (roster.market,roster.code,roster.trade_date)
                              = (stock_rows.market,stock_rows.code,stock_rows.trade_date))
            union all
            select 'fact.board_daily_1d', max(board_rows.trade_date)
            from fact.board_daily_1d board_rows
            cross join target
            where board_rows.trade_date <= target.trade_date
        )
        select
            (select count(*) from recent_index_bars)::int as first_stage_index_trade_date_count,
            (select count(*) from recent_index_bars where open is null or high is null or low is null or close is null or pre_close is null or volume is null or amount is null or pct_chg is null)::int as first_stage_index_core_null_count,
            (select count(*) from recent_index_bars where volume <= 0 or amount <= 0)::int as first_stage_index_invalid_volume_amount_count,
            (select count(*) from target where not exists (select 1 from ref.index index_ref where index_ref.index_code = target.index_code))::int as first_stage_ref_index_missing_count,
            (select count(*) from target join ref.index index_ref on index_ref.index_code = target.index_code where index_ref.index_name is null or index_ref.index_name = '' or index_ref.index_name like '%%?%%')::int as first_stage_ref_index_bad_name_count,
            (select count(*) from first_stage_trade_dates)::int as first_stage_concept_trade_date_count,
            (select count(*) from first_stage_concept_coverage where not complete)::int as first_stage_incomplete_concept_count,
            (select count(*) from fact.concept_daily_1d concept_rows join eligible_concepts using (concept_id,trade_date)
                join comparable_concepts using (concept_id,trade_date)
                join first_stage_trade_dates using (trade_date) where concept_rows.pct_chg is null or concept_rows.amount is null or concept_rows.amount <= 0)::int as first_stage_concept_core_invalid_count,
            (select count(*) from trade_dates)::int as second_stage_trade_date_count,
            (select count(*) from concept_coverage where not complete)::int as second_stage_incomplete_concept_count,
            (select count(*) from fact.concept_daily_1d concept_rows join eligible_concepts using (concept_id,trade_date)
                join comparable_concepts using (concept_id,trade_date)
                where concept_rows.pct_chg is null)::int as second_stage_null_pct_chg_count,
            (select count(*) from fact.concept_daily_1d concept_rows join eligible_concepts using (concept_id,trade_date)
                join comparable_concepts using (concept_id,trade_date)
                where concept_rows.amount is null or concept_rows.amount <= 0)::int as second_stage_invalid_amount_count,
            (select count(*) from current_members cross join target
                join coverage_rows state on (state.market,state.code,state.trade_date)
                    = (current_members.stock_market,current_members.stock_code,target.trade_date)
                where state.gap_kind is not null)::int as second_stage_missing_member_stock_count,
            (select count(*) from current_members join current_stock on current_stock.market = current_members.stock_market and current_stock.code = current_members.stock_code where current_stock.pre_close is null)::int as second_stage_missing_member_pre_close_count,
            (select count(*) from concept_membership_issues issue cross join target
                where issue.trade_date = target.trade_date)::int
                    as second_stage_invalid_market_code_count,
            (select count(*) from current_concept join expected_concept using(concept_id) where expected_concept.amount is null or abs(current_concept.amount - expected_concept.amount) > greatest(1.0, abs(expected_concept.amount) * 0.000001))::int as second_stage_amount_mismatch_count,
            (select count(*) from current_concept join expected_concept using(concept_id) where expected_concept.pct_chg is null or abs(current_concept.pct_chg - expected_concept.pct_chg) > 0.001)::int as second_stage_pct_chg_mismatch_count,
            (select case when count(distinct trade_date) = 1 then 0 else 1 end from latest_dates)::int as global_latest_date_mismatch_count,
            (select count(*) from (select concept_id, trade_date, count(*) from fact.concept_daily_1d
                join eligible_concepts using (concept_id,trade_date) group by concept_id, trade_date having count(*) > 1) duplicated)::int as global_duplicate_concept_key_count,
            (select count(*) from coverage_rows where bar_count > 1)::int as global_duplicate_stock_key_count,
            (select count(*) from (select board_code, trade_date, count(*) from fact.board_daily_1d group by board_code, trade_date having count(*) > 1) duplicated)::int as global_duplicate_board_key_count,
            (select count(*) from (select index_code, trade_date, count(*) from fact.index_bar_1d group by index_code, trade_date having count(*) > 1) duplicated)::int as global_duplicate_index_key_count,
            (select count(*) from fact.board_daily_1d board_rows cross join target where board_rows.trade_date = target.trade_date and (board_rows.open is null or board_rows.high is null or board_rows.low is null or board_rows.close is null or board_rows.pre_close is null or board_rows.change is null or board_rows.pct_chg is null or board_rows.amount is null or board_rows.volume is null))::int as global_board_daily_core_null_count,
            (select count(*) from daily_stocks stock_rows cross join target join coverage_rows state
                on (state.market,state.code,state.trade_date) = (stock_rows.market,stock_rows.code,stock_rows.trade_date)
                where stock_rows.trade_date = target.trade_date and not state.covered_suspension
                  and (stock_rows.close is null or stock_rows.pre_close is null or stock_rows.pct_chg is null or stock_rows.amount is null
                       or state.gap_kind in ('unresolved_suspension','suspension_conflict')))::int as global_stock_daily_core_null_count,
            (select count(*) from daily_stocks stock_rows cross join target
             where stock_rows.trade_date = target.trade_date
               and not coalesce(stock_rows.is_suspended, false) and stock_rows.amount > 0
               and (stock_rows.volume > 0 and stock_rows.volume < 9223372036854775808
                    and stock_rows.volume = trunc(stock_rows.volume)) is not true
               and exists (select from coverage_roster roster
                           where (roster.market,roster.code,roster.trade_date)
                               = (stock_rows.market,stock_rows.code,stock_rows.trade_date))
            )::int as global_stock_daily_invalid_volume_count,
            (select count(distinct (issue.market,issue.code)) from coverage_identity_issues issue cross join target
                where issue.trade_date = target.trade_date)::int as global_stock_daily_without_ref_count,
            (select count(*) from coverage_rows state cross join target
                where state.trade_date = target.trade_date and state.bar_count = 0 and state.gap_kind is not null)::int
                    as global_active_stock_without_daily_count,
            (select case when exists (select 1 from information_schema.columns where table_schema = 'ref' and table_name = 'stock' and column_name = 'board_type') then 0 else 1 end)::int as global_missing_board_type_column_count,
            (select count(*) from stock_catalog stock_ref where coalesce(to_jsonb(stock_ref)->>'board_type', '') = '')::int as global_blank_board_type_count,
            (select count(*) from stock_catalog stock_ref where coalesce(to_jsonb(stock_ref)->>'board_type', '') <> coalesce(stock_ref.listing_board, ''))::int as global_board_type_listing_board_mismatch_count,
            (select count(*) from fact.index_bar_1d index_rows cross join target where index_rows.trade_date = target.trade_date and not exists (select 1 from ref.index index_ref where index_ref.index_code = index_rows.index_code))::int as global_index_daily_without_ref_count,
            (select count(*) from ref.index index_ref where index_ref.index_name is null or index_ref.index_name = '' or index_ref.index_name like '%%?%%')::int as global_ref_index_bad_name_count,
            (select (count(*) > 0 and bool_and(outside or inactive) and not exists (
                select from concept_membership_issues issue join target t using (trade_date)
            ))::int from assessed_members cross join target
                where assessed_members.trade_date = target.trade_date) as concept_not_applicable,
            (select (count(*) = 0)::int from assessed_members cross join target
                where assessed_members.trade_date = target.trade_date) as concept_unproven
        """,
        (index_code,),
    )
    if frame.empty:
        return {}
    row = frame.iloc[0]
    return {
        name: int(row.get(name, 0) or 0)
        for name in (*MARKET_DATA_CONTRACT_EXPECTATIONS, "concept_not_applicable", "concept_unproven")
    }


def _count_check_result(check_id: str, title: str, frame: object, error_text: str) -> CheckSpec:
    if getattr(frame, "empty", True):
        return CheckSpec(check_id, title, "unknown", "未执行", "检查查询无结果")
    invalid_count = int(frame.iloc[0].get("invalid_count", 0) or 0)
    if invalid_count > 0:
        return CheckSpec(check_id, title, "unhealthy", "异常", f"{error_text}: {invalid_count} 条")
    return CheckSpec(check_id, title, "healthy", "正常")


def _table_columns(object_name: str) -> set[str]:
    schema_name, table_name = object_name.split(".", 1)
    frame = query_dataframe(
        """
        select column_name
        from information_schema.columns
        where table_schema = %s and table_name = %s
        """,
        (schema_name, table_name),
    )
    if frame.empty:
        return set()
    return {str(row["column_name"]) for _, row in frame.iterrows()}


def _stock_scope_clause(object_name: str, alias: str = "") -> str:
    # ``object_name`` is usually a schema-qualified relation such as
    # ``ref.stock``.  It cannot be used as a column qualifier because that
    # would produce an invalid three-part name (``ref.stock.market``).
    # Callers that join multiple relations pass an explicit SQL alias.  The
    # single-table checks can safely use unqualified columns.
    # ``stock_market_condition`` expects a qualifier and emits ``alias.col``.
    # Use a temporary qualifier for single-table checks, then remove it so the
    # caller's ``from schema.table`` remains valid without a SQL alias.
    table = alias or "__scope"
    if object_name in {"fact.stock_daily_1d", "fact.stock_bar_1m", "fact.stock_bar_30m", "ref.stock", "ref.stock_name_history"}:
        condition = stock_market_condition(table)
        return f"and {condition if alias else condition.replace(table + '.', '')}"
    if object_name == "ref.concept_stock_membership":
        condition = stock_market_condition(table, market_column="stock_market", code_column="stock_code")
        return f"and {condition if alias else condition.replace(table + '.', '')}"
    return ""


def _recent_window_clause(object_name: str) -> str:
    time_column = OBJECT_TIME_COLUMNS.get(object_name, "")
    scope = _stock_scope_clause(object_name)
    if time_column == "":
        return scope
    return f"{scope} and {time_column} >= current_date - interval '90 days' and {time_column} < current_date"


def _is_iso_date(value: str) -> bool:
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return False
    return True


def _minute_text(value: str) -> str:
    return value[:5] if len(value) >= 5 else value


def _cached_check(cache: dict[str, object], key: str, factory: Callable[[], CheckSpec]) -> CheckSpec:
    cached = cache.get(key)
    if cached is not None:
        if not isinstance(cached, CheckSpec):
            raise TypeError(f"缓存项 {key} 不是 CheckSpec")
        return cached
    check = factory()
    cache[key] = check
    return check


def _reference_objects(profile: dict[str, object]) -> list[str]:
    return _string_list(profile.get("reference_objects", []))


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if str(item) != ""]


def _reference_title(check_id: str, object_name: str) -> str:
    titles = {
        "stock_reference_valid": "stock 引用有效",
        "stock_lifecycle_valid": "stock 生命周期有效",
        "concept_reference_valid": "concept_id 引用有效",
        "concept_membership_valid": "概念成员有效",
        "index_reference_valid": "index 引用有效",
    }
    return titles.get(check_id, f"{object_name} 引用有效")


def _reference_result_text(check_id: str) -> str:
    if check_id in {"stock_reference_valid", "stock_lifecycle_valid", "concept_reference_valid", "concept_membership_valid", "index_reference_valid"}:
        return "有效"
    return "正常"


def _fixed_field_title(check_id: str, expected_value: str) -> str:
    if check_id == "scope_fixed":
        return "scope 固定为 concept"
    if check_id == "freq_valid":
        return "freq 固定值合法"
    if expected_value != "":
        return f"{check_id} 固定为 {expected_value}"
    return check_id


def _object_exists(object_name: str, objects: dict[str, dict[str, object]]) -> bool:
    return bool(objects.get(object_name, {}).get("exists", False))


def _join_issues(raw_issues: object, default: str) -> str:
    if isinstance(raw_issues, list) and raw_issues != []:
        return "；".join(str(issue) for issue in raw_issues)
    return default


def _dedupe_checks(checks: list[CheckSpec]) -> list[dict[str, str]]:
    deduped: dict[str, CheckSpec] = {}
    for check in checks:
        deduped.setdefault(check.check_id, check)
    return [check.as_dict() for check in deduped.values()]


def _build_group_health(capabilities: list[dict[str, object]]) -> list[dict[str, object]]:
    groups: dict[str, list[dict[str, object]]] = {}
    for capability in capabilities:
        group = str(capability.get("group", "未分组"))
        groups.setdefault(group, []).append(capability)
    return [_build_group_item(group, items) for group, items in sorted(groups.items())]


def _build_group_item(group: str, capabilities: list[dict[str, object]]) -> dict[str, object]:
    summary = _build_summary(capabilities)
    return {"group": group, **summary}


def _build_summary(capabilities: list[dict[str, object]]) -> dict[str, object]:
    healthy = _count_status(capabilities, "healthy")
    warning = _count_status(capabilities, "warning")
    unhealthy = _count_status(capabilities, "unhealthy")
    status = "unhealthy" if unhealthy > 0 else "warning" if warning > 0 else "healthy"
    return {"status": status, "total": len(capabilities), "healthy": healthy, "warning": warning, "unhealthy": unhealthy}


def _count_status(capabilities: list[dict[str, object]], status: str) -> int:
    return sum(1 for capability in capabilities if str(capability.get("status", "")) == status)


def _status_from_checks(checks: list[dict[str, str]]) -> str:
    statuses = [str(check.get("status", "unknown")) for check in checks]
    if "unhealthy" in statuses:
        return "unhealthy"
    if "warning" in statuses or "unknown" in statuses:
        return "warning"
    return "healthy"


def _worst_status(statuses: list[str]) -> str:
    return max(statuses, key=lambda status: STATUS_ORDER.get(status, 1))


def _normalize_status(status: str) -> str:
    if status == "ok":
        return "healthy"
    if status in STATUS_ORDER:
        return status
    return "warning"



