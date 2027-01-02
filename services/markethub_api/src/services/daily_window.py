from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import logging
import math
import re
import time
from collections import OrderedDict
from collections.abc import Generator, Iterator
from dataclasses import dataclass
from itertools import chain
from threading import RLock

import pandas as pd
import pyarrow as pa
from fastapi import HTTPException

from quotemux.infra.db.client import query_dataframe, stream_query_batches
from quotemux.stock_scope import stock_market_condition
from routers.stock_quote_models import (
    StockDailyWindowQueryPayload,
    is_daily_window_code,
)
from services.daily_coverage_read_model import (
    _REVIEWED_ACTION_MISMATCH_SQL,
    _REVIEWED_SCOPE_CTES_SQL,
    _outside_share_sql,
    load_stock_daily_coverage_summary,
)
from services.dataset_versions import STOCK_DAILY_DATASET_ID, require_dataset_version
from services.request_timing import record_stage_ms
from services.runtime_memory import process_rss_mb
from services.versioned_response_cache import CacheValue, VersionedResponseCache


_LOGGER = logging.getLogger("uvicorn.error")


def _active_catalog_sql(day: str) -> str:
    return f"""
        catalog.listed_date<={day}
        and (catalog.delisted_date is null or {day}<catalog.delisted_date)
    """


def _eligible_on_day_sql(row: str) -> str:
    return f"""
        not exists (
            select 1 from fact.stock_suspension_history suspensions
            where suspensions.market={row}.market and suspensions.code={row}.code
              and suspensions.status='suspended'
              and {row}.trade_date between suspensions.suspend_start_date and suspensions.suspend_end_date
        )
    """


_BASE_CTE = f"""
with requested_codes as materialized (
    select requested.code from unnest(%s::text[]) as requested(code)
), request_scope as (
    select %s::text as exact_kind,%s::text as all_kind,%s::date as last,%s::date as first
), open_dates as materialized (
    select trade_date
    from ref.trade_calendar
    where exchange = 'SHSE'
      and is_open = true
      and trade_date between %s::date and %s::date
), catalog as materialized (
    select distinct on (code)
        stock.market,stock.code,stock.listed_date,stock.delisted_date,
        stock.identity_status
    from ref.stock stock
    -- A provisional identity with a valid ordinary-A market/code and a
    -- concrete listing date is usable for historical development and
    -- backtests. Keep its status visible in the catalog row so a caller can
    -- distinguish it from an authoritative identity. This avoids turning a
    -- missing authority document into a hard data-window blocker while the
    -- authoritative catalog publication gate remains fail-closed elsewhere.
    where stock.identity_status in ('authoritative','provisional')
      and stock.code<>'000000' and stock.listed_date is not null
      and {stock_market_condition('stock')}
    order by code,(stock.identity_status='authoritative') desc,(delisted_date is null) desc,listed_date desc nulls last,market
), candidate_scopes as materialized (
    select scope.* from audit.stock_daily_recovery_scope scope cross join request_scope
    where scope.trade_date between request_scope.first and request_scope.last
), {_REVIEWED_SCOPE_CTES_SQL}, action_mismatch as materialized (
    {_REVIEWED_ACTION_MISMATCH_SQL}
), valid_action_keys as (
    select trade_date,market,code from reviewed_identities
    where kind='action' and ordinary
    group by trade_date,market,code
    having count(*)=1 and bool_and(valid_identity)
), reviewed_actions as materialized (
    select trade_date,market,code,decision.identity->>'action' as action
    from reviewed_rows decision join valid_action_keys using (trade_date,market,code)
    join open_dates using (trade_date)
    where decision.kind='action' and not exists (
        select 1 from action_mismatch invalid
        where (invalid.trade_date,invalid.market,invalid.code)=(decision.trade_date,decision.market,decision.code)
    )
), candidate_universe as materialized (
    select catalog.market,catalog.code from catalog cross join request_scope
    where (request_scope.exact_kind='codes' and exists (select 1 from requested_codes where code=catalog.code))
       or (request_scope.all_kind='all_a'
           and catalog.listed_date<=request_scope.last
           and (catalog.delisted_date is null or catalog.delisted_date>request_scope.first)
           and catalog.listed_date<coalesce(catalog.delisted_date,date 'infinity'))
    union
    select decision.market,decision.code from reviewed_actions decision cross join request_scope
    where decision.action='listed' and (request_scope.all_kind='all_a' or exists (
        select 1 from requested_codes where code=decision.code
    ))
)
"""


_DATED_UNIVERSE_CTE = (
    _BASE_CTE
    + f"""
, dated_universe as materialized (
    select candidate.market,candidate.code,open_dates.trade_date
    from candidate_universe candidate
    join catalog on catalog.market=candidate.market and catalog.code=candidate.code
    cross join open_dates
    where {_active_catalog_sql("open_dates.trade_date")}
      and not exists (
          select 1 from reviewed_actions decision
          where decision.market=candidate.market and decision.code=candidate.code
            and decision.trade_date=open_dates.trade_date and decision.action='delisted'
      )
    union
    select decision.market,decision.code,decision.trade_date
    from reviewed_actions decision join candidate_universe using (market,code)
    where decision.action='listed'
), universe as materialized (
    select market,code from dated_universe
    union
    select market,code from candidate_universe cross join request_scope
    where request_scope.exact_kind='codes'
)
"""
)


_UNIVERSE_CTE = (
    _DATED_UNIVERSE_CTE
    + f"""
, expected as materialized (
    select universe.market,universe.code,universe.trade_date
    from dated_universe universe
    where {_eligible_on_day_sql("universe")}
)
"""
)


_VALID_DAILY_QUOTE_SQL = """
    coalesce(daily_rows.is_suspended,false)=false
    and daily_rows.open>0 and daily_rows.high>0 and daily_rows.low>0 and daily_rows.close>0 and daily_rows.volume>0
    and greatest(daily_rows.open,daily_rows.high,daily_rows.low,daily_rows.close,daily_rows.volume)<'Infinity'
    and daily_rows.volume=trunc(daily_rows.volume)
    and daily_rows.low<=least(daily_rows.open,daily_rows.close)
    and greatest(daily_rows.open,daily_rows.close)<=daily_rows.high
"""


_PAGE_ELIGIBILITY_SQL_TEMPLATE = f"""
    from fact.stock_daily_1d daily_rows
    join candidate_universe using (market,code)
    join open_dates using (trade_date)
    left join catalog on catalog.market=daily_rows.market and catalog.code=daily_rows.code
    left join reviewed_actions decision
        on decision.market=daily_rows.market and decision.code=daily_rows.code
       and decision.trade_date=daily_rows.trade_date
    /* optional same-day price-band join */
    where (decision.action='listed' or (decision.action is distinct from 'delisted'
        and catalog.code is not null and {_active_catalog_sql("daily_rows.trade_date")}))
      and daily_rows.trade_date between (select first from request_scope) and (select last from request_scope)
      and {_eligible_on_day_sql("daily_rows")} and {_VALID_DAILY_QUOTE_SQL}
"""


def _page_eligibility_sql(include_price_band: bool = False) -> str:
    if not include_price_band:
        return _PAGE_ELIGIBILITY_SQL_TEMPLATE.replace(
            "    /* optional same-day price-band join */\n", ""
        )
    return _PAGE_ELIGIBILITY_SQL_TEMPLATE.replace(
        "    /* optional same-day price-band join */\n",
        """    left join fact.stock_price_band_daily price_band
        on price_band.market=daily_rows.market
       and price_band.code=daily_rows.code
       and price_band.trade_date=daily_rows.trade_date
""",
    )


_PAGE_ELIGIBILITY_SQL = _page_eligibility_sql()


_EXPECTED_STATE_CTE = (
    _UNIVERSE_CTE
    + f"""
, expected_state as materialized (
    select
        expected.code,
        expected.trade_date,
        count(daily_rows.code)::int as row_count,
        count(daily_rows.code) filter(where {_VALID_DAILY_QUOTE_SQL})::int as valid_rows
    from expected
    left join fact.stock_daily_1d daily_rows
      on daily_rows.market = expected.market
     and daily_rows.code = expected.code
     and daily_rows.trade_date = expected.trade_date
    group by expected.code, expected.trade_date
)
"""
)


_UNKNOWN_CODES_CTE = f"""
, unknown_codes as materialized (
    select requested_codes.code
    from requested_codes left join candidate_universe catalog on catalog.code=requested_codes.code
    where catalog.code is null
    union
    select stock.code from ref.stock stock cross join request_scope
    where stock.code is distinct from '000000'
      and not ({_outside_share_sql("stock.market", "stock.code")})
      and (request_scope.all_kind='all_a' or exists (select 1 from requested_codes where code=stock.code))
      and exists (
          select 1 from open_dates
          where (stock.listed_date is null or stock.listed_date<=open_dates.trade_date)
            and (stock.delisted_date is null or open_dates.trade_date<stock.delisted_date)
            and (({stock_market_condition('stock')}) is not true or (
                (stock.identity_status is null or stock.identity_status not in ('authoritative','provisional') or stock.listed_date is null)
                and not exists (
                    select 1 from reviewed_actions decision
                    where (decision.trade_date,decision.market,decision.code)=(open_dates.trade_date,stock.market,stock.code)
                      and decision.action='listed'
                )
            ))
      )
    union
    select daily.code from fact.stock_daily_1d daily join open_dates using (trade_date) cross join request_scope
    where (daily.code='000000' or ({stock_market_condition("daily")}) is not true or (
        not exists (
            select 1 from catalog
            where catalog.market=daily.market and catalog.code=daily.code
              and {_active_catalog_sql("daily.trade_date")}
        ) and not exists (
            select 1 from reviewed_actions decision
            where (decision.trade_date,decision.market,decision.code)=(daily.trade_date,daily.market,daily.code)
              and decision.action='listed'
        )
      ))
      and not ({_outside_share_sql("daily.market", "daily.code")})
      and (request_scope.all_kind='all_a' or exists (select 1 from requested_codes where code=daily.code))
    union
    select coalesce(code,'(missing)') from reviewed_identities
    where not valid_identity or (not ordinary and not outside)
    union
    select code from reviewed_identities
    where ordinary group by trade_date,market,code,kind having count(*)>1
    union
    select code from action_mismatch
)
"""


_COVERAGE_QUERY = (
    _EXPECTED_STATE_CTE
    + _UNKNOWN_CODES_CTE
    + """
, coverage as materialized (
    select
        universe.code,
        count(expected_state.trade_date)::int as expected_rows,
        count(expected_state.trade_date) filter (where expected_state.row_count=1 and expected_state.valid_rows=1)::int as actual_rows,
        count(expected_state.trade_date) filter (where expected_state.row_count<=1 and expected_state.valid_rows<>1)::int as missing_rows,
        coalesce(
            json_agg(expected_state.trade_date::text order by expected_state.trade_date)
                filter (where expected_state.row_count<=1 and expected_state.valid_rows<>1),
            '[]'::json
        ) as missing_trade_dates,
        bool_and(coalesce(expected_state.row_count,1)=1 and coalesce(expected_state.valid_rows,1)=1) as complete
    from universe
    left join expected_state on expected_state.code = universe.code
    group by universe.code
)
select
    (select count(*)::int from universe) as universe_size,
    (select coalesce(sum(expected_rows), 0)::int from coverage) as expected_total,
    (select coalesce(sum(actual_rows), 0)::int from coverage) as actual_total,
    (select coalesce(sum(missing_rows), 0)::int from coverage) as missing_total,
    (select coalesce(sum(greatest(row_count - 1, 0)), 0)::int from expected_state) as duplicate_total,
    coalesce(
        (
            select json_agg(
                json_build_object(
                    'code', coverage.code,
                    'expected_rows', coverage.expected_rows,
                    'actual_rows', coverage.actual_rows,
                    'missing_rows', coverage.missing_rows,
                    'missing_trade_dates', coverage.missing_trade_dates,
                    'complete', coverage.complete
                ) order by coverage.code
            )
            from coverage
        ),
        '[]'::json
    )::text as coverage_json,
    coalesce((select json_agg(code order by code) from unknown_codes), '[]'::json)::text as unknown_codes_json
"""
)


def _missing_adj_factor_codes(payload: StockDailyWindowQueryPayload) -> list[str]:
    """Eligible codes in the request window that have no stored factor at all."""
    frame = query_dataframe(_ADJ_FACTOR_COVERAGE_SQL, _universe_params(payload))
    if len(frame.index) != 1:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "DAILY_WINDOW_INTEGRITY_UNAVAILABLE",
                "message": "复权因子覆盖校验不可用",
            },
        )
    raw = frame.iloc[0].get("missing_adj_factor_codes_json", "[]")
    try:
        return [str(value) for value in json.loads(str(raw))]
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "DAILY_WINDOW_INTEGRITY_UNAVAILABLE",
                "message": "复权因子覆盖校验结果无效",
            },
        ) from exc


def _raise_adj_factor_incomplete(
    payload: StockDailyWindowQueryPayload,
    missing_codes: list[str],
    coverage_row: dict[str, object],
) -> None:
    raise HTTPException(
        status_code=409,
        detail={
            "code": "MARKET_DATA_INCOMPLETE",
            "message": "复权因子覆盖不完整，拒绝返回部分数据",
            "details": {
                "universe_size": int(coverage_row.get("universe_size", 0) or 0),
                "expected_rows": int(coverage_row.get("expected_total", 0) or 0),
                "actual_rows": int(coverage_row.get("actual_total", 0) or 0),
                "missing_rows": int(coverage_row.get("missing_total", 0) or 0),
                "duplicate_rows": int(coverage_row.get("duplicate_total", 0) or 0),
                "unknown_codes": [],
                "incomplete_codes": missing_codes[:20],
                "missing_adj_factor_codes": missing_codes[:20],
                "dataset_id": STOCK_DAILY_DATASET_ID,
                "dataset_version": payload.dataset_version,
                "repair_endpoint": "/api/admin/data-repairs",
            },
        },
    )


def _page_query(include_adj_factor: bool, include_price_band: bool = False) -> str:
    """Page query with the per-row adjustment factor opted in or left out.

    Without the opt-in the emitted JSON object is unchanged, so the response
    stays byte-for-byte what it was before the factor contract existed.
    """
    adj_factor_json = (
        ", 'adj_factor', delivered.adj_factor" if include_adj_factor else ""
    )
    if include_price_band:
        price_band_select = """
        , price_band.upper_limit as price_band_upper_limit
        , price_band.lower_limit as price_band_lower_limit
        , price_band.price_band_status
        , price_band.source as price_band_source
        , price_band.source_evidence_sha256 as price_band_source_evidence_sha256
        """
        price_band_json = """
                , 'upper_limit', delivered.price_band_upper_limit
                , 'lower_limit', delivered.price_band_lower_limit
                , 'price_band_status', delivered.price_band_status
                , 'source', delivered.price_band_source
                , 'source_evidence_sha256', delivered.price_band_source_evidence_sha256
                , 'price_band_dataset_version', %s::text
                , 'daily_is_st', delivered.is_st
        """
    else:
        price_band_select = ""
        price_band_json = ""

    return (
        _BASE_CTE
        + f"""
, page_candidates as materialized (
    select
        daily_rows.market,
        daily_rows.code,
        daily_rows.trade_date,
        daily_rows.open,
        daily_rows.high,
        daily_rows.low,
        daily_rows.close,
        daily_rows.pre_close,
        daily_rows.change,
        daily_rows.pct_chg,
        daily_rows.volume,
        daily_rows.amount,
        coalesce(daily_rows.is_st, false) as is_st,
        daily_rows.adj_factor{price_band_select}
    {_page_eligibility_sql(include_price_band)}
      and (
          %s::date is null
          or (daily_rows.trade_date, daily_rows.code) > (%s::date, %s::text)
      )
    order by daily_rows.trade_date, daily_rows.code
    limit %s
), delivered as materialized (
    select *
    from page_candidates
    order by page_candidates.trade_date, page_candidates.code
    limit %s
)
select
    coalesce(
        json_agg(
            json_build_object(
                'code', delivered.code,
                'trade_time', delivered.trade_date::text,
                'freq', '1d',
                'open', delivered.open,
                'high', delivered.high,
                'low', delivered.low,
                'close', delivered.close,
                'pre_close', delivered.pre_close,
                'change', delivered.change,
                'pct_chg', delivered.pct_chg,
                'volume', delivered.volume,
                'amount', delivered.amount,
                'adjust', 'none',
                'is_suspended', false,
                'is_st', delivered.is_st{adj_factor_json}{price_band_json}
            ) order by delivered.trade_date, delivered.code
        ),
        '[]'::json
    )::text as items_json,
    count(delivered.code)::int as returned_rows,
    (select count(*) > %s from page_candidates) as has_more,
    (
        select trade_date::text
        from delivered
        order by trade_date desc, code desc
        limit 1
    ) as last_trade_time,
    (
        select code
        from delivered
        order by trade_date desc, code desc
        limit 1
    ) as last_code
from delivered
"""
    )


_PAGE_QUERY = _page_query(False)


_COVERAGE_ROWS_QUERY = (
    _EXPECTED_STATE_CTE
    + """
select universe.code,
       count(expected_state.trade_date)::int as expected_rows,
       count(expected_state.trade_date) filter(where expected_state.row_count=1 and expected_state.valid_rows=1)::int as actual_rows,
       count(expected_state.trade_date) filter(where expected_state.row_count<=1 and expected_state.valid_rows<>1)::int as missing_rows,
       coalesce(array_agg(expected_state.trade_date order by expected_state.trade_date)
         filter(where expected_state.row_count<=1 and expected_state.valid_rows<>1),'{}'::date[]) as missing_trade_dates,
       bool_and(coalesce(expected_state.row_count,1)=1 and coalesce(expected_state.valid_rows,1)=1) as complete,
       coalesce(sum(greatest(expected_state.row_count-1,0)),0)::int as duplicate_rows
from universe left join expected_state on expected_state.code=universe.code
group by universe.code order by universe.code
"""
)


_UNKNOWN_CODES_QUERY = (
    _BASE_CTE
    + _UNKNOWN_CODES_CTE
    + """
select code from unknown_codes order by code
"""
)


# The publication read model intentionally remains authoritative-only. When a
# window contains a dated provisional identity, use the same query-read model
# as the detailed path to keep summary totals aligned with the rows that the
# page query will actually return.
_PROVISIONAL_CODES_QUERY = _BASE_CTE + """
select distinct catalog.code
from candidate_universe candidate
join catalog on catalog.market=candidate.market and catalog.code=candidate.code
where catalog.identity_status='provisional'
order by catalog.code
"""


# Opt-in factor requests fail closed when any eligible row in the window still
# has no factor, so a factor request never mixes raw-only rows into an adjusted
# series. The scope is the whole request rather than one page because
# pagination commits pages -- a shortfall found only on page 7 would surface
# after six pages had already been delivered.
_ADJ_FACTOR_COVERAGE_SQL = (
    _UNIVERSE_CTE
    + f"""
, eligible as materialized (
    select daily_rows.market, daily_rows.code, daily_rows.trade_date, daily_rows.adj_factor
    from fact.stock_daily_1d daily_rows
    join expected using (market,code,trade_date)
    where {_VALID_DAILY_QUOTE_SQL}
), missing_codes as materialized (
    select distinct eligible.code
    from eligible
    where eligible.adj_factor is null
)
select coalesce(
    (select json_agg(missing_codes.code order by missing_codes.code) from missing_codes),
    '[]'::json
)::text as missing_adj_factor_codes_json
"""
)


_REFERENCE_COVERAGE_ROWS_QUERY = (
    _UNIVERSE_CTE
    + """
select universe.code,count(expected.trade_date)::int as expected_rows
from universe left join expected on expected.code=universe.code and expected.market=universe.market
group by universe.code order by universe.code
"""
)


_UNIVERSE_SIZE_QUERY = (
    _DATED_UNIVERSE_CTE
    + """
select count(*)::int as universe_size from universe
"""
)


def _page_rows_cte(include_price_band: bool = False) -> str:
    price_band_select = (
        """
           , price_band.upper_limit as price_band_upper_limit
           , price_band.lower_limit as price_band_lower_limit
           , price_band.price_band_status
           , price_band.source as price_band_source
           , price_band.source_evidence_sha256 as price_band_source_evidence_sha256
"""
        if include_price_band
        else ""
    )
    return (
        _BASE_CTE
        + f"""
, page_candidates as materialized (
    select daily_rows.code,daily_rows.trade_date,daily_rows.open,daily_rows.high,daily_rows.low,
           daily_rows.close,daily_rows.pre_close,daily_rows.change,daily_rows.pct_chg,
           daily_rows.volume,daily_rows.amount,coalesce(daily_rows.is_st,false) as is_st,
           daily_rows.adj_factor{price_band_select}
    {_page_eligibility_sql(include_price_band)}
      and (%s::date is null or (daily_rows.trade_date,daily_rows.code)>(%s::date,%s::text))
    order by daily_rows.trade_date,daily_rows.code
    limit %s
), delivered as materialized (
    select * from page_candidates order by trade_date,code limit %s
)
"""
    )


_PAGE_ROWS_CTE = _page_rows_cte()


_PAGE_META_QUERY = (
    _PAGE_ROWS_CTE
    + """
select count(delivered.code)::int as returned_rows,
       (select count(*)>%s from page_candidates) as has_more,
       (select trade_date from delivered order by trade_date desc,code desc limit 1) as last_trade_time,
       (select code from delivered order by trade_date desc,code desc limit 1) as last_code
from delivered
"""
)


def _page_rows_query(include_price_band: bool = False) -> str:
    price_band_select = (
        ",price_band_upper_limit,price_band_lower_limit,price_band_status,"
        "price_band_source,price_band_source_evidence_sha256"
        if include_price_band
        else ""
    )
    return (
        _page_rows_cte(include_price_band)
        + "select code,trade_date,open,high,low,close,pre_close,change,pct_chg,"
        + "volume,amount,is_st,adj_factor"
        + price_band_select
        + " from delivered order by trade_date,code"
    )


_PAGE_ROWS_QUERY = _page_rows_query()


ARROW_MEDIA_TYPE = "application/vnd.apache.arrow.stream"
ARROW_SCHEMA_VERSION = "markethub-daily-window-arrow-v1"
# The opt-in factor column changes the Arrow schema, so the version it
# advertises has to change with it rather than silently widening v1.
ARROW_ADJ_FACTOR_SCHEMA_VERSION = "markethub-daily-window-arrow-v2-adj-factor"
ARROW_PRICE_BAND_SCHEMA_VERSION = "markethub-daily-window-arrow-v3-price-band"
ARROW_ADJ_FACTOR_PRICE_BAND_SCHEMA_VERSION = (
    "markethub-daily-window-arrow-v4-adj-factor-price-band"
)
ARROW_RECORD_BATCH_ROWS = 8_192
COVERAGE_CACHE_MAX_ENTRIES = 32
_COVERAGE_CACHE: OrderedDict[str, tuple[dict[str, object], list[dict[str, object]]]] = (
    OrderedDict()
)
_COVERAGE_CACHE_LOCK = RLock()
_RESPONSE_CACHE: VersionedResponseCache[EncodedDailyWindowResponse] | None = None
ARROW_SCHEMA = pa.schema(
    [
        ("code", pa.string()),
        ("trade_time", pa.string()),
        ("freq", pa.string()),
        ("open", pa.float64()),
        ("high", pa.float64()),
        ("low", pa.float64()),
        ("close", pa.float64()),
        ("pre_close", pa.float64()),
        ("change", pa.float64()),
        ("pct_chg", pa.float64()),
        ("volume", pa.float64()),
        ("amount", pa.float64()),
        ("adjust", pa.string()),
        ("is_suspended", pa.bool_()),
        ("is_st", pa.bool_()),
    ]
)
ARROW_ADJ_FACTOR_SCHEMA = ARROW_SCHEMA.append(pa.field("adj_factor", pa.float64()))
ARROW_PRICE_BAND_FIELDS = [
    pa.field("price_band_status", pa.string()),
    pa.field("upper_limit", pa.float64()),
    pa.field("lower_limit", pa.float64()),
    pa.field("source", pa.string()),
    pa.field("source_evidence_sha256", pa.string()),
    pa.field("price_band_dataset_version", pa.string()),
    pa.field("daily_is_st", pa.bool_()),
]
ARROW_PRICE_BAND_SCHEMA = pa.schema(list(ARROW_SCHEMA) + ARROW_PRICE_BAND_FIELDS)
ARROW_ADJ_FACTOR_PRICE_BAND_SCHEMA = pa.schema(
    list(ARROW_ADJ_FACTOR_SCHEMA) + ARROW_PRICE_BAND_FIELDS
)


@dataclass(frozen=True)
class EncodedDailyWindowResponse:
    content: bytes
    headers: dict[str, str]


@dataclass(frozen=True)
class PreparedDailyWindowArrowResponse:
    body: Iterator[bytes]
    headers: dict[str, str]


def _response_cache() -> VersionedResponseCache[EncodedDailyWindowResponse]:
    global _RESPONSE_CACHE
    if _RESPONSE_CACHE is None:
        _RESPONSE_CACHE = VersionedResponseCache()
    return _RESPONSE_CACHE


def _elapsed_ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 3)


def _request_fingerprint(payload: StockDailyWindowQueryPayload) -> str:
    value = {
        "freq": payload.freq,
        "universe": payload.universe,
        "codes": sorted(payload.codes),
        "start_date": payload.start_date,
        "end_date": payload.end_date,
    }
    # Opt-in only: a cursor minted by a factor request must not be replayed
    # against a plain request (the item shape differs), while a plain request
    # keeps minting exactly the cursors it did before this contract existed.
    if payload.include_adj_factor:
        value["include_adj_factor"] = True
    if payload.include_price_band:
        value["include_price_band"] = True
    if payload.allow_incomplete:
        value["allow_incomplete"] = True
    encoded = json.dumps(
        value, ensure_ascii=True, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def clear_coverage_cache() -> None:
    with _COVERAGE_CACHE_LOCK:
        _COVERAGE_CACHE.clear()


def clear_response_cache() -> None:
    _response_cache().clear()


def response_cache_metrics() -> dict[str, int]:
    return _response_cache().snapshot()


def _coverage_cache_key(payload: StockDailyWindowQueryPayload) -> str:
    return f"{payload.dataset_version}:{payload.meta_detail}:{_request_fingerprint(payload)}"


def _encode_cursor(
    payload: StockDailyWindowQueryPayload, trade_time: str, code: str
) -> str:
    value = {
        "v": 1,
        "dataset_version": payload.dataset_version,
        "fingerprint": _request_fingerprint(payload),
        "trade_time": trade_time,
        "code": code,
    }
    raw = json.dumps(
        value, ensure_ascii=True, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _decode_cursor(payload: StockDailyWindowQueryPayload) -> tuple[str | None, str]:
    if payload.cursor is None:
        return None, ""
    try:
        padding = "=" * (-len(payload.cursor) % 4)
        raw = base64.urlsafe_b64decode((payload.cursor + padding).encode("ascii"))
        value = json.loads(raw)
    except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "DAILY_WINDOW_CURSOR_INVALID",
                "message": "cursor 无法解析",
            },
        ) from exc
    if (
        value.get("v") != 1
        or value.get("dataset_version") != payload.dataset_version
        or value.get("fingerprint") != _request_fingerprint(payload)
    ):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "DAILY_WINDOW_CURSOR_MISMATCH",
                "message": "cursor 不属于当前版本或查询窗口",
            },
        )
    trade_time = str(value.get("trade_time", ""))
    code = str(value.get("code", ""))
    if len(trade_time) != 10 or not is_daily_window_code(code):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "DAILY_WINDOW_CURSOR_INVALID",
                "message": "cursor 页边界无效",
            },
        )
    return trade_time, code


def _universe_params(payload: StockDailyWindowQueryPayload) -> tuple[object, ...]:
    return (
        payload.codes,
        payload.universe,
        payload.universe,
        payload.end_date,
        payload.start_date,
        payload.start_date,
        payload.end_date,
    )


def _single_row(frame: pd.DataFrame, stage: str) -> dict[str, object]:
    if len(frame.index) != 1:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "DAILY_WINDOW_INTEGRITY_UNAVAILABLE",
                "message": f"{stage} 查询不可用",
            },
        )
    return frame.iloc[0].to_dict()


def _parse_json_text(value: object, stage: str) -> list[dict[str, object]] | list[str]:
    try:
        parsed = json.loads(str(value))
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "DAILY_WINDOW_INTEGRITY_UNAVAILABLE",
                "message": f"{stage} JSON 无法解析",
            },
        ) from exc
    if not isinstance(parsed, list):
        raise HTTPException(
            status_code=503,
            detail={
                "code": "DAILY_WINDOW_INTEGRITY_UNAVAILABLE",
                "message": f"{stage} 结构无效",
            },
        )
    return parsed


def _raise_incomplete(
    coverage_row: dict[str, object],
    coverage: list[dict[str, object]],
    unknown_codes: list[str],
) -> None:
    universe_size = int(coverage_row.get("universe_size", 0) or 0)
    missing_total = int(coverage_row.get("missing_total", 0) or 0)
    duplicate_total = int(coverage_row.get("duplicate_total", 0) or 0)
    expected_total = int(coverage_row.get("expected_total", 0) or 0)
    actual_total = int(coverage_row.get("actual_total", 0) or 0)
    incomplete_codes = [
        str(item.get("code", ""))
        for item in coverage
        if not bool(item.get("complete", False))
    ]
    if (
        universe_size == 0
        or unknown_codes
        or missing_total
        or duplicate_total
        or expected_total != actual_total
        or incomplete_codes
    ):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "MARKET_DATA_INCOMPLETE",
                "message": "日线窗口完整性校验失败，拒绝返回部分数据",
                "details": {
                    "universe_size": universe_size,
                    "expected_rows": expected_total,
                    "actual_rows": actual_total,
                    "missing_rows": missing_total,
                    "duplicate_rows": duplicate_total,
                    "unknown_codes": unknown_codes[:20],
                    "incomplete_codes": incomplete_codes[:20],
                },
            },
        )


def _coverage_complete(
    coverage_row: dict[str, object], coverage: list[dict[str, object]]
) -> bool:
    expected_total = int(coverage_row.get("expected_total", 0) or 0)
    actual_total = int(coverage_row.get("actual_total", 0) or 0)
    return (
        bool(coverage_row.get("universe_size", 0))
        and not int(coverage_row.get("missing_total", 0) or 0)
        and not int(coverage_row.get("duplicate_total", 0) or 0)
        and expected_total == actual_total
        and all(bool(item.get("complete", False)) for item in coverage)
    )


def _load_coverage_uncached(
    payload: StockDailyWindowQueryPayload,
) -> tuple[dict[str, object], list[dict[str, object]]]:
    params = _universe_params(payload)
    unknown_frame = query_dataframe(_UNKNOWN_CODES_QUERY, params)
    unknown_codes = [
        str(value) for value in unknown_frame.get("code", pd.Series(dtype=str)).tolist()
    ]
    if unknown_codes:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "DATA_INCOMPLETE",
                "message": "日线窗口存在未知或交易所冲突的股票身份",
                "details": {
                    "dataset_id": STOCK_DAILY_DATASET_ID,
                    "dataset_version": payload.dataset_version,
                    "unknown_codes": unknown_codes[:20],
                    "repair_endpoint": "/api/admin/data-repairs",
                },
            },
        )
    summary, _ = load_stock_daily_coverage_summary(
        payload.dataset_version,
        payload.start_date,
        payload.end_date,
        codes=payload.codes if payload.universe == "codes" else None,
        allow_incomplete=payload.allow_incomplete,
    )
    provisional_frame = query_dataframe(_PROVISIONAL_CODES_QUERY, params)
    if not provisional_frame.empty:
        provisional_summary_frame = query_dataframe(_COVERAGE_QUERY, params)
        provisional_summary = _single_row(provisional_summary_frame, "provisional coverage")
        for key in ("expected_total", "actual_total", "missing_total", "duplicate_total"):
            summary[key] = int(provisional_summary.get(key, 0) or 0)
    coverage: list[dict[str, object]] = []
    if payload.meta_detail == "full" or payload.universe == "codes":
        # _COVERAGE_ROWS_QUERY (not the cheaper _REFERENCE_COVERAGE_ROWS_QUERY,
        # which only counts calendar-expected days and says nothing about
        # whether a real, non-suspended, non-null row exists) is the source of
        # truth here. Using the reference query previously made every
        # per-code entry claim actual_rows == expected_rows and complete=True
        # unconditionally, so a genuinely suspended or otherwise excluded row
        # was silently reported as present -- see #435 / #460.
        reference_frame = query_dataframe(_COVERAGE_ROWS_QUERY, params)
        reference_rows = reference_frame.to_dict(orient="records")
        coverage = [
            {
                "code": str(row["code"]),
                "expected_rows": int(row["expected_rows"]),
                "actual_rows": int(row["actual_rows"]),
                "missing_rows": int(row["missing_rows"]),
                "missing_trade_dates": [
                    str(value) for value in (row["missing_trade_dates"] or [])
                ],
                "complete": bool(row["complete"]),
            }
            for row in reference_rows
        ]
        reference_total = sum(int(row["expected_rows"]) for row in reference_rows)
        actual_total = sum(int(row["actual_rows"]) for row in reference_rows)
        missing_total = sum(int(row["missing_rows"]) for row in reference_rows)
        duplicate_total = sum(int(row["duplicate_rows"]) for row in reference_rows)
        if payload.universe == "codes":
            summary.update(
                {
                    "expected_total": reference_total,
                    "actual_total": actual_total,
                    "missing_total": missing_total,
                    "duplicate_total": duplicate_total,
                    "universe_size": len(reference_rows),
                }
            )
        elif reference_total != int(summary.get("expected_total", 0) or 0):
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "READ_MODEL_MISMATCH",
                    "message": "日线 coverage read model 与当前 universe 不一致",
                    "details": {
                        "readmodel": int(summary.get("expected_total", 0) or 0),
                        "reference": reference_total,
                    },
                },
            )
        else:
            summary["universe_size"] = len(reference_rows)
    else:
        universe_row = _single_row(
            query_dataframe(_UNIVERSE_SIZE_QUERY, params), "universe"
        )
        summary["universe_size"] = int(universe_row.get("universe_size", 0) or 0)
    return summary, coverage


def _cached_coverage(
    payload: StockDailyWindowQueryPayload,
) -> tuple[dict[str, object], list[dict[str, object]]]:
    key = _coverage_cache_key(payload)
    with _COVERAGE_CACHE_LOCK:
        cached = _COVERAGE_CACHE.get(key)
        if cached is not None:
            _COVERAGE_CACHE.move_to_end(key)
            return cached
    loaded = _load_coverage_uncached(payload)
    with _COVERAGE_CACHE_LOCK:
        cached = _COVERAGE_CACHE.get(key)
        if cached is not None:
            _COVERAGE_CACHE.move_to_end(key)
            return cached
        _COVERAGE_CACHE[key] = loaded
        _COVERAGE_CACHE.move_to_end(key)
        while len(_COVERAGE_CACHE) > COVERAGE_CACHE_MAX_ENTRIES:
            _COVERAGE_CACHE.popitem(last=False)
        return loaded


def _pin_dataset_version(
    payload: StockDailyWindowQueryPayload,
) -> StockDailyWindowQueryPayload:
    if (payload.universe == "codes") != bool(payload.codes) or any(
        not is_daily_window_code(code) for code in payload.codes
    ):
        raise HTTPException(status_code=400, detail="日线窗口仅接受沪深普通 A 股代码")
    actual = require_dataset_version(
        STOCK_DAILY_DATASET_ID,
        requested_dataset_version=payload.dataset_version,
        requested_market_version=payload.data_version,
    )
    if payload.dataset_version == actual:
        return payload
    return payload.model_copy(update={"dataset_version": actual})


def build_response(
    payload: StockDailyWindowQueryPayload, accept_gzip: bool
) -> EncodedDailyWindowResponse:
    payload = _pin_dataset_version(payload)
    key_payload = {
        "data_version": payload.data_version,
        "dataset_version": payload.dataset_version,
        "fingerprint": _request_fingerprint(payload),
        "page_size": payload.page_size,
        "cursor": payload.cursor or "",
        "meta_detail": payload.meta_detail,
        "encoding": "gzip" if accept_gzip else "identity",
        "include_adj_factor": payload.include_adj_factor,
        "include_price_band": payload.include_price_band,
    }
    key = hashlib.sha256(
        json.dumps(key_payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()

    def build() -> CacheValue[EncodedDailyWindowResponse]:
        response = _build_response_uncached(payload, accept_gzip)
        return CacheValue(response, len(response.content))

    response, hit = _response_cache().get_or_build(key, build)
    headers = dict(response.headers)
    headers["X-MarketHub-Cache"] = "hit" if hit else "miss"
    return EncodedDailyWindowResponse(response.content, headers)


def _build_response_uncached(
    payload: StockDailyWindowQueryPayload, accept_gzip: bool
) -> EncodedDailyWindowResponse:
    request_started = time.perf_counter()
    start_rss_mb = process_rss_mb()
    cursor_trade_time, cursor_code = _decode_cursor(payload)

    coverage_started = time.perf_counter()
    coverage_row, coverage = _cached_coverage(payload)
    coverage_db_ms = _elapsed_ms(coverage_started)
    # _load_coverage_uncached already raises DATA_INCOMPLETE for genuinely
    # unknown codes, so unknown_codes is implicitly empty here; this call is
    # what actually enforces "reject incomplete windows" -- _raise_incomplete
    # was previously defined but never invoked anywhere, so a real coverage
    # shortfall (a suspended row, a duplicate, a universe/read-model mismatch)
    # never stopped a response from being built. See #435/#460.
    if not payload.allow_incomplete:
        _raise_incomplete(coverage_row, coverage, [])
    if payload.include_adj_factor:
        missing_factor_codes = _missing_adj_factor_codes(payload)
        if missing_factor_codes:
            _raise_adj_factor_incomplete(payload, missing_factor_codes, coverage_row)

    page_started = time.perf_counter()
    page_params = _universe_params(payload) + (
        cursor_trade_time,
        cursor_trade_time,
        cursor_code,
        payload.page_size + 1,
        payload.page_size,
        payload.page_size,
    )
    if payload.include_price_band:
        # The version projection follows the page boundaries and precedes
        # the final has-more threshold in the positional parameter list.
        page_params = page_params[:-1] + (payload.dataset_version, page_params[-1])
    page_query = _page_query(payload.include_adj_factor, payload.include_price_band)
    page_row = _single_row(query_dataframe(page_query, page_params), "page")
    page_db_ms = _elapsed_ms(page_started)
    record_stage_ms("sql", page_db_ms)

    require_dataset_version(STOCK_DAILY_DATASET_ID, payload.dataset_version)

    returned_rows = int(page_row.get("returned_rows", 0) or 0)
    has_more = bool(page_row.get("has_more", False))
    last_trade_time = str(page_row.get("last_trade_time", "") or "")
    last_code = str(page_row.get("last_code", "") or "")
    if (
        returned_rows < 0
        or returned_rows > payload.page_size
        or (has_more and returned_rows != payload.page_size)
    ):
        raise HTTPException(
            status_code=503,
            detail={"code": "DAILY_WINDOW_PAGE_INVALID", "message": "页边界或行数无效"},
        )
    if returned_rows > 0 and (len(last_trade_time) != 10 or len(last_code) != 6):
        raise HTTPException(
            status_code=503,
            detail={
                "code": "DAILY_WINDOW_PAGE_INVALID",
                "message": "末行 continuation key 无效",
            },
        )
    if has_more and returned_rows == 0:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "DAILY_WINDOW_PAGE_INVALID",
                "message": "空页不能携带 continuation",
            },
        )

    next_cursor = (
        _encode_cursor(payload, last_trade_time, last_code) if has_more else None
    )
    total_rows = int(coverage_row.get("actual_total", 0) or 0)
    complete = _coverage_complete(coverage_row, coverage)
    meta = {
        "data_version": payload.data_version,
        "dataset_version": payload.dataset_version,
        "total_rows": total_rows,
        "returned_rows": returned_rows,
        # Guaranteed true here: _raise_incomplete above already rejects any
        # request where coverage_row/coverage report a real shortfall, so
        # this is not a standing claim independent of that check.
        "complete": complete,
        "truncated": False,
        "page_complete": True,
        "request_complete": complete,
        "delivery_complete": not has_more,
        "next_cursor": next_cursor,
        "universe_kind": payload.universe,
        "universe_size": int(coverage_row.get("universe_size", 0) or 0),
        "page_size": payload.page_size,
        "expected_rows": int(coverage_row.get("expected_total", 0) or 0),
        "missing_rows": int(coverage_row.get("missing_total", 0) or 0),
        "duplicate_rows": int(coverage_row.get("duplicate_total", 0) or 0),
        "coverage": coverage,
    }

    serialization_started = time.perf_counter()
    items_json = str(page_row.get("items_json", "[]"))
    if not items_json.startswith("[") or not items_json.endswith("]"):
        raise HTTPException(
            status_code=503,
            detail={"code": "DAILY_WINDOW_PAGE_INVALID", "message": "items JSON 无效"},
        )
    if payload.include_price_band:
        try:
            items = json.loads(items_json)
            _validate_price_band_items(items, payload.dataset_version)
            items_json = json.dumps(
                items, ensure_ascii=False, separators=(",", ":"), allow_nan=False
            )
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise HTTPException(
                status_code=503,
                detail={"code": "DAILY_WINDOW_PRICE_BAND_INVALID", "message": str(exc)},
            ) from exc
    meta_json = json.dumps(
        meta, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    raw_content = (
        b'{"items":' + items_json.encode("utf-8") + b',"meta":' + meta_json + b"}"
    )
    serialization_ms = _elapsed_ms(serialization_started)
    record_stage_ms("serialize", serialization_ms)

    compression_started = time.perf_counter()
    if accept_gzip:
        content = gzip.compress(raw_content, compresslevel=1, mtime=0)
        content_encoding = "gzip"
    else:
        content = raw_content
        content_encoding = "identity"
    compression_ms = _elapsed_ms(compression_started)
    record_stage_ms("compress", compression_ms)

    server_timing = (
        f"coverage_db;dur={coverage_db_ms:.3f}, "
        f"page_db;dur={page_db_ms:.3f}, "
        f"serialize;dur={serialization_ms:.3f}, "
        f"compress;dur={compression_ms:.3f}"
    )
    finish_rss_mb = process_rss_mb()
    elapsed_ms = _elapsed_ms(request_started)
    _LOGGER.info(
        "daily_window_v2 complete universe=%s universe_size=%s returned_rows=%s total_rows=%s "
        "wire_bytes=%s decoded_bytes=%s rss_mb=%.1f rss_delta_mb=%.1f elapsed_ms=%.3f server_timing=%s",
        payload.universe,
        meta["universe_size"],
        returned_rows,
        total_rows,
        len(content),
        len(raw_content),
        finish_rss_mb,
        finish_rss_mb - start_rss_mb,
        elapsed_ms,
        server_timing,
    )
    headers = {
        "Content-Encoding": content_encoding,
        "Content-Length": str(len(content)),
        "Vary": "Accept, Accept-Encoding",
        "Server-Timing": server_timing,
        "X-MarketHub-Decoded-Bytes": str(len(raw_content)),
        "X-MarketHub-Data-Version": payload.data_version,
        "X-MarketHub-Dataset-Version": payload.dataset_version,
        "ETag": f'"{hashlib.sha256(content).hexdigest()}"',
        "Cache-Control": "private,max-age=0,must-revalidate",
    }
    return EncodedDailyWindowResponse(content=content, headers=headers)


def _stream_rows(
    query: str, params: tuple[object, ...], *, batch_size: int = 1_000
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    stream = stream_query_batches(query, params, batch_size=batch_size)
    try:
        for batch in stream:
            rows.extend(dict(row) for row in batch)
    finally:
        stream.close()
    return rows


def _stream_single_row(
    query: str, params: tuple[object, ...], stage: str
) -> dict[str, object]:
    rows = _stream_rows(query, params, batch_size=2)
    if len(rows) != 1:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "DAILY_WINDOW_INTEGRITY_UNAVAILABLE",
                "message": f"{stage} 查询不可用",
            },
        )
    return rows[0]


def _page_params(
    payload: StockDailyWindowQueryPayload,
    cursor_trade_time: str | None,
    cursor_code: str,
) -> tuple[object, ...]:
    return _universe_params(payload) + (
        cursor_trade_time,
        cursor_trade_time,
        cursor_code,
        payload.page_size + 1,
        payload.page_size,
        payload.page_size,
    )


def _validate_price_band_items(items: object, dataset_version: str) -> None:
    if not isinstance(items, list):
        raise TypeError("price-band page must be a JSON array")
    for item in items:
        if not isinstance(item, dict):
            raise TypeError("price-band item must be a JSON object")
        if item.get("price_band_dataset_version") != dataset_version:
            raise ValueError(
                "price-band dataset version does not match the pinned daily dataset"
            )
        if not isinstance(item.get("daily_is_st"), bool):
            raise TypeError("daily ST state must be a boolean")
        status = item.get("price_band_status")
        upper, lower = item.get("upper_limit"), item.get("lower_limit")
        source, evidence = item.get("source"), item.get("source_evidence_sha256")
        if status is None:
            if any(value is not None for value in (upper, lower, source, evidence)):
                raise ValueError("missing price-band row contains partial evidence")
            continue
        if source != "a_stock_data.tdx_md1":
            raise ValueError("price-band source is unsupported")
        if (
            not isinstance(evidence, str)
            or re.fullmatch(r"[0-9a-f]{64}", evidence) is None
        ):
            raise ValueError("price-band source evidence digest is invalid")
        if status == "no_price_limit":
            if upper is not None or lower is not None:
                raise ValueError("no-price-limit row must not contain limit prices")
        elif status == "price_limits":
            if (
                not isinstance(upper, (int, float))
                or not isinstance(lower, (int, float))
                or not math.isfinite(float(upper))
                or not math.isfinite(float(lower))
                or float(upper) <= float(lower)
                or float(lower) <= 0
                or not math.isclose(
                    float(upper) * 100,
                    round(float(upper) * 100),
                    rel_tol=0.0,
                    abs_tol=1e-8,
                )
                or not math.isclose(
                    float(lower) * 100,
                    round(float(lower) * 100),
                    rel_tol=0.0,
                    abs_tol=1e-8,
                )
            ):
                raise ValueError("price limits are missing or invalid")
        else:
            raise ValueError("price-band status is unsupported")


def _arrow_item(
    row: dict[str, object],
    include_adj_factor: bool,
    include_price_band: bool = False,
    dataset_version: str | None = None,
) -> dict[str, object]:
    trade_date = row.get("trade_date")
    item = {
        "code": str(row["code"]),
        "trade_time": trade_date.isoformat()
        if hasattr(trade_date, "isoformat")
        else str(trade_date),
        "freq": "1d",
        "open": row.get("open"),
        "high": row.get("high"),
        "low": row.get("low"),
        "close": row.get("close"),
        "pre_close": row.get("pre_close"),
        "change": row.get("change"),
        "pct_chg": row.get("pct_chg"),
        "volume": row.get("volume"),
        "amount": row.get("amount"),
        "adjust": "none",
        "is_suspended": False,
        "is_st": bool(row.get("is_st", False)),
    }
    if include_adj_factor:
        factor = row.get("adj_factor")
        item["adj_factor"] = None if factor is None else float(factor)
    if include_price_band:
        item.update(
            {
                "upper_limit": row.get("price_band_upper_limit"),
                "lower_limit": row.get("price_band_lower_limit"),
                "price_band_status": row.get("price_band_status"),
                "source": row.get("price_band_source"),
                "source_evidence_sha256": row.get("price_band_source_evidence_sha256"),
                "price_band_dataset_version": dataset_version,
                "daily_is_st": bool(row.get("is_st", False)),
            }
        )
    return item


class _ArrowChunkSink(io.RawIOBase):
    def __init__(self) -> None:
        super().__init__()
        self._chunks: list[bytes] = []

    def writable(self) -> bool:
        return True

    def write(self, value: bytes | bytearray | memoryview) -> int:
        data = bytes(value)
        self._chunks.append(data)
        return len(data)

    def drain(self) -> list[bytes]:
        chunks, self._chunks = self._chunks, []
        return chunks


def _arrow_body(
    schema: pa.Schema,
    first_batch: list[dict[str, object]],
    database_batches: Generator[list[dict[str, object]], None, None],
    expected_rows: int,
    request_started: float,
    start_rss_mb: float,
    include_adj_factor: bool = False,
    include_price_band: bool = False,
    dataset_version: str | None = None,
) -> Iterator[bytes]:
    sink = _ArrowChunkSink()
    output = pa.PythonFile(sink, mode="w")
    writer = pa.ipc.new_stream(output, schema)
    emitted_rows = 0
    first_wire_at: float | None = None
    try:
        for chunk in sink.drain():
            first_wire_at = first_wire_at or time.perf_counter()
            yield chunk
        for rows in chain((first_batch,), database_batches):
            if not rows:
                continue
            items = [
                _arrow_item(
                    dict(row), include_adj_factor, include_price_band, dataset_version
                )
                for row in rows
            ]
            if include_price_band:
                _validate_price_band_items(items, str(dataset_version))
            table = pa.Table.from_pylist(items, schema=schema)
            for batch in table.to_batches(max_chunksize=ARROW_RECORD_BATCH_ROWS):
                writer.write_batch(batch)
                emitted_rows += batch.num_rows
                for chunk in sink.drain():
                    first_wire_at = first_wire_at or time.perf_counter()
                    yield chunk
        if emitted_rows != expected_rows:
            raise RuntimeError(
                f"Arrow row count changed during streaming: expected={expected_rows} actual={emitted_rows}"
            )
        writer.close()
        for chunk in sink.drain():
            first_wire_at = first_wire_at or time.perf_counter()
            yield chunk
    finally:
        database_batches.close()
        if not output.closed:
            try:
                writer.close()
            except Exception:
                pass
        elapsed_ms = _elapsed_ms(request_started)
        first_batch_ms = round(
            ((first_wire_at or time.perf_counter()) - request_started) * 1000, 3
        )
        finish_rss_mb = process_rss_mb()
        _LOGGER.info(
            "daily_window_arrow complete=%s returned_rows=%s first_batch_ms=%.3f elapsed_ms=%.3f rss_mb=%.1f rss_delta_mb=%.1f",
            emitted_rows == expected_rows,
            emitted_rows,
            first_batch_ms,
            elapsed_ms,
            finish_rss_mb,
            finish_rss_mb - start_rss_mb,
        )


def prepare_arrow_response(
    payload: StockDailyWindowQueryPayload,
) -> PreparedDailyWindowArrowResponse:
    request_started = time.perf_counter()
    start_rss_mb = process_rss_mb()
    payload = _pin_dataset_version(payload)
    cursor_trade_time, cursor_code = _decode_cursor(payload)

    coverage_started = time.perf_counter()
    coverage_row, coverage = _cached_coverage(payload)
    coverage_db_ms = _elapsed_ms(coverage_started)
    if not payload.allow_incomplete:
        _raise_incomplete(coverage_row, coverage, [])
    if payload.include_adj_factor:
        missing_factor_codes = _missing_adj_factor_codes(payload)
        if missing_factor_codes:
            _raise_adj_factor_incomplete(payload, missing_factor_codes, coverage_row)
    require_dataset_version(STOCK_DAILY_DATASET_ID, payload.dataset_version)

    page_params = _page_params(payload, cursor_trade_time, cursor_code)
    page_meta_started = time.perf_counter()
    page_row = _stream_single_row(_PAGE_META_QUERY, page_params, "page_meta")
    page_meta_db_ms = _elapsed_ms(page_meta_started)
    returned_rows = int(page_row.get("returned_rows", 0) or 0)
    has_more = bool(page_row.get("has_more", False))
    last_value = page_row.get("last_trade_time")
    last_trade_time = (
        last_value.isoformat()
        if hasattr(last_value, "isoformat")
        else str(last_value or "")
    )
    last_code = str(page_row.get("last_code", "") or "")
    if (
        returned_rows < 0
        or returned_rows > payload.page_size
        or (has_more and returned_rows != payload.page_size)
    ):
        raise HTTPException(
            status_code=503,
            detail={"code": "DAILY_WINDOW_PAGE_INVALID", "message": "页边界或行数无效"},
        )
    if returned_rows > 0 and (len(last_trade_time) != 10 or len(last_code) != 6):
        raise HTTPException(
            status_code=503,
            detail={
                "code": "DAILY_WINDOW_PAGE_INVALID",
                "message": "末行 continuation key 无效",
            },
        )
    next_cursor = (
        _encode_cursor(payload, last_trade_time, last_code) if has_more else None
    )
    meta = {
        "data_version": payload.data_version,
        "dataset_version": payload.dataset_version,
        "total_rows": int(coverage_row["actual_total"]),
        "returned_rows": returned_rows,
        "complete": _coverage_complete(coverage_row, coverage),
        "truncated": False,
        "page_complete": True,
        "request_complete": _coverage_complete(coverage_row, coverage),
        "delivery_complete": not has_more,
        "next_cursor": next_cursor,
        "universe_kind": payload.universe,
        "universe_size": int(coverage_row["universe_size"]),
        "page_size": payload.page_size,
        "expected_rows": int(coverage_row.get("expected_total", 0) or 0),
        "missing_rows": int(coverage_row.get("missing_total", 0) or 0),
        "duplicate_rows": int(coverage_row.get("duplicate_total", 0) or 0),
        "coverage": coverage,
    }
    if payload.include_price_band:
        schema = (
            ARROW_ADJ_FACTOR_PRICE_BAND_SCHEMA
            if payload.include_adj_factor
            else ARROW_PRICE_BAND_SCHEMA
        )
        schema_version = (
            ARROW_ADJ_FACTOR_PRICE_BAND_SCHEMA_VERSION
            if payload.include_adj_factor
            else ARROW_PRICE_BAND_SCHEMA_VERSION
        )
    else:
        schema = ARROW_ADJ_FACTOR_SCHEMA if payload.include_adj_factor else ARROW_SCHEMA
        schema_version = (
            ARROW_ADJ_FACTOR_SCHEMA_VERSION
            if payload.include_adj_factor
            else ARROW_SCHEMA_VERSION
        )
    metadata = {
        b"markethub.meta": json.dumps(
            meta, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode(),
        b"markethub.schema_version": schema_version.encode(),
        b"markethub.data_version": payload.data_version.encode(),
        b"markethub.dataset_version": payload.dataset_version.encode(),
    }
    schema = schema.with_metadata(metadata)
    database_batches = stream_query_batches(
        _page_rows_query(payload.include_price_band),
        page_params[:-1],
        batch_size=ARROW_RECORD_BATCH_ROWS,
    )
    try:
        first_batch = next(database_batches, [])
        require_dataset_version(STOCK_DAILY_DATASET_ID, payload.dataset_version)
    except BaseException:
        database_batches.close()
        raise
    if returned_rows > 0 and not first_batch:
        database_batches.close()
        raise HTTPException(
            status_code=503,
            detail={
                "code": "DAILY_WINDOW_PAGE_INVALID",
                "message": "Arrow 页在流式读取前发生变化",
            },
        )
    headers = {
        "Vary": "Accept, Accept-Encoding",
        "Server-Timing": f"coverage_db;dur={coverage_db_ms:.3f}, page_meta_db;dur={page_meta_db_ms:.3f}",
        "X-MarketHub-Data-Version": payload.data_version,
        "X-MarketHub-Dataset-Version": payload.dataset_version,
        "X-MarketHub-Returned-Rows": str(returned_rows),
        "X-MarketHub-Delivery-Complete": str(not has_more).lower(),
        "X-MarketHub-Next-Cursor": next_cursor or "",
        "X-MarketHub-Arrow-Schema-Version": schema_version,
    }
    body = _arrow_body(
        schema,
        first_batch,
        database_batches,
        returned_rows,
        request_started,
        start_rss_mb,
        payload.include_adj_factor,
        payload.include_price_band,
        payload.dataset_version,
    )
    return PreparedDailyWindowArrowResponse(body=body, headers=headers)
