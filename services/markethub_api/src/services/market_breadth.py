from __future__ import annotations

from datetime import date, datetime, time
import os
from typing import Any, Mapping
from zoneinfo import ZoneInfo

import psycopg
from fastapi import HTTPException
from psycopg.rows import dict_row

from services.dated_stock_coverage import COVERAGE_SCHEMA_SQL, dated_stock_coverage_ctes
from services.dataset_versions import current_stock_daily_dataset_version


CHINA_TZ = ZoneInfo("Asia/Shanghai")
MARKET_CLOSE = time(15, 0)
UNIVERSE_CONTRACT = "cn-a-share-shsz-ordinary-listed-v3"


def breadth_sql(*, actions_available: bool, halts_available: bool) -> str:
    return f"""
        with coverage_bounds as (
            select %(trade_date)s::date as first_day,%(trade_date)s::date as last_day,array[]::text[] as codes
        ), {dated_stock_coverage_ctes(actions_available=actions_available, halts_available=halts_available)}
        select count(*)::int as universe_count,
               count(*) filter (where priced)::int as priced_count,
               count(*) filter (where priced and close>pre_close)::int as up_count,
               count(*) filter (where priced and close<pre_close)::int as down_count,
               count(*) filter (where priced and close=pre_close)::int as flat_count,
               count(*) filter (where covered_suspension)::int as suspended_count,
               count(*) filter (where gap_kind is not null)::int as unpriced_count,
               count(*) filter (where gap_kind='invalid_required_field')::int as invalid_price_count,
               count(*) filter (where gap_kind='duplicate_fact')::int as duplicate_fact_count,
               (select count(distinct (trade_date,market,code,kind))::int from coverage_identity_issues) as identity_issue_count,
               (select is_open from coverage_days) as is_open,
               (select calendar_conflict from coverage_days) as calendar_conflict,
               min(loaded_at) filter (where priced) as first_loaded_at,
               max(loaded_at) filter (where priced) as last_loaded_at
        from coverage_rows
    """


def _connect() -> psycopg.Connection[Any]:
    return psycopg.connect(
        host=os.environ["MARKETHUB_DB_HOST"],
        port=int(os.environ["MARKETHUB_DB_PORT"]),
        dbname=os.environ["MARKETHUB_DB_NAME"],
        user=os.environ["MARKETHUB_DB_USER"],
        password=os.environ["MARKETHUB_DB_PASSWORD"],
        connect_timeout=10,
        application_name="markethub-market-breadth-read",
        row_factory=dict_row,
    )


def _as_iso(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def build_market_breadth(
    *,
    trade_date: str,
    now: datetime,
    rows: Mapping[str, object],
    dataset_version: str,
    is_open: bool,
) -> dict[str, object]:
    actual_date = date.fromisoformat(trade_date)
    close_at = datetime.combine(actual_date, MARKET_CLOSE, CHINA_TZ)
    after_close = now.astimezone(CHINA_TZ) >= close_at
    universe_count = int(rows["universe_count"] or 0)
    priced_count = int(rows["priced_count"] or 0)
    suspended_count = int(rows["suspended_count"] or 0)
    unpriced_count = int(rows["unpriced_count"] or 0)
    invalid_price_count = int(rows["invalid_price_count"] or 0)
    duplicate_fact_count = int(rows.get("duplicate_fact_count") or 0)
    identity_issue_count = int(rows.get("identity_issue_count") or 0)
    calendar_conflict = bool(rows.get("calendar_conflict"))
    accounted = priced_count + suspended_count + unpriced_count
    complete = bool(
        is_open
        and after_close
        and universe_count > 0
        and accounted == universe_count
        and unpriced_count == 0
        and invalid_price_count == 0
        and duplicate_fact_count == 0
        and identity_issue_count == 0
        and not calendar_conflict
        and priced_count == int(rows["up_count"] or 0) + int(rows["down_count"] or 0) + int(rows["flat_count"] or 0)
    )
    status = "incomplete"
    if complete:
        status = "complete"
    elif is_open and not after_close:
        status = "not_closed"
    elif not is_open and not calendar_conflict:
        status = "not_trading_day"
    coverage = {
        "eligible_count": universe_count,
        "priced_count": priced_count,
        "suspended_count": suspended_count,
        "missing_count": unpriced_count,
        "invalid_price_count": invalid_price_count,
        "duplicate_fact_count": duplicate_fact_count,
        "identity_issue_count": identity_issue_count,
        "accounted_count": accounted,
        "coverage_ratio": (priced_count + suspended_count) / universe_count if universe_count else 0.0,
        "observed_up": int(rows["up_count"] or 0),
        "observed_down": int(rows["down_count"] or 0),
        "observed_flat": int(rows["flat_count"] or 0),
    }
    return {
        "contract": "markethub-cn-a-share-market-breadth-v1",
        "trade_date": trade_date,
        "fact_as_of": close_at.isoformat() if complete else None,
        "status": status,
        "finality": "final" if complete else "not_final",
        "up": int(rows["up_count"] or 0) if complete else None,
        "down": int(rows["down_count"] or 0) if complete else None,
        "flat": int(rows["flat_count"] or 0) if complete else None,
        "unpriced": unpriced_count,
        "suspended": suspended_count,
        "universe_count": universe_count,
        "source": "markethub_local_canonical_daily_snapshot",
        "lineage": {
            "dataset_id": "stock_daily_1d",
            "dataset_version": dataset_version,
            "price_fact": "fact.stock_daily_1d",
            "suspension_fact": "fact.stock_suspension_history",
            "reference_fact": "ref.stock",
            "loaded_at_min": _as_iso(rows.get("first_loaded_at")),
            "loaded_at_max": _as_iso(rows.get("last_loaded_at")),
            "loaded_at_semantics": "ingestion_time_not_fact_time",
        },
        "universe": {
            "contract": UNIVERSE_CONTRACT,
            "markets": ["SHSE", "SZSE"],
            "security_scope": "ordinary Shanghai and Shenzhen A shares",
            "eligibility": "dated authoritative identity with reviewed listings and delistings",
            "suspension_policy": "eligible suspended securities remain in universe and require dated suspension evidence",
        },
        "coverage": coverage,
    }


def get_market_breadth(trade_date: str) -> dict[str, object]:
    actual_date = date.fromisoformat(trade_date)
    with _connect() as connection:
        connection.execute("set transaction isolation level repeatable read read only")
        schema = connection.execute(COVERAGE_SCHEMA_SQL).fetchone()
        if not schema or not schema["ready"]:
            raise HTTPException(status_code=503, detail={"code": "MARKET_DATA_INTEGRITY_UNAVAILABLE", "message": "无法校验市场广度的交易日证券名册"})
        statement = breadth_sql(
            actions_available=schema["actions_available"],
            halts_available=schema["halts_available"],
        )
        row = connection.execute(statement, {"trade_date": actual_date}, prepare=False).fetchone()
        connection.rollback()
    if row is None:
        raise RuntimeError("market breadth aggregate returned no row")
    return build_market_breadth(
        trade_date=trade_date,
        now=datetime.now(CHINA_TZ),
        rows=row,
        dataset_version=current_stock_daily_dataset_version(),
        is_open=bool(row["is_open"]),
    )
