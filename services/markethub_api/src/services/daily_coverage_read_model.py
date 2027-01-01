from __future__ import annotations

from contextlib import contextmanager
from datetime import date
import hashlib
import json
import logging
import os
import time
from typing import Any

from fastapi import HTTPException
import psycopg
from psycopg.rows import dict_row

from quotemux.infra.db.client import query_dataframe
from services.dataset_versions import STOCK_DAILY_DATASET_ID, dataset_version_from_state
from services.request_timing import record_stage_ms


STOCK_DAILY_COVERAGE_SCOPE = "shsz_ordinary_a_v4"


_BUILD_STATE_SQL = f"""
insert into readmodel.dataset_build_state(
    dataset_id,dataset_version,status,source_generation,coverage_ready,complete,
    row_count,checksum_sha256,built_at_utc,error_message,updated_at_utc,stock_daily_scope
)
values(%s,%s,%s,%s,%s,%s,%s,%s,case when %s then clock_timestamp() else null end,%s,clock_timestamp(),'{STOCK_DAILY_COVERAGE_SCOPE}')
on conflict(dataset_id,dataset_version) do update set
    stock_daily_scope=excluded.stock_daily_scope,
    status=excluded.status,
    source_generation=excluded.source_generation,
    coverage_ready=excluded.coverage_ready,
    complete=excluded.complete,
    row_count=excluded.row_count,
    checksum_sha256=excluded.checksum_sha256,
    built_at_utc=excluded.built_at_utc,
    error_message=excluded.error_message,
    updated_at_utc=clock_timestamp()
"""


LOGGER = logging.getLogger(__name__)


class DatasetVersionChanged(RuntimeError):
    """The capture transaction advanced the source version while coverage was built."""


def _coverage_retry_config() -> tuple[int, float]:
    attempts = int(os.getenv("MARKETHUB_COVERAGE_BUILD_MAX_ATTEMPTS", "3"))
    backoff_seconds = float(os.getenv("MARKETHUB_COVERAGE_BUILD_BACKOFF_SECONDS", "1"))
    if attempts < 1 or attempts > 10:
        raise ValueError("MARKETHUB_COVERAGE_BUILD_MAX_ATTEMPTS must be between 1 and 10")
    if backoff_seconds < 0 or backoff_seconds > 60:
        raise ValueError("MARKETHUB_COVERAGE_BUILD_BACKOFF_SECONDS must be between 0 and 60")
    return attempts, backoff_seconds


_MARKET_ALIASES = {
    "SHSE": ("SHSE", "SH", "SSE", "XSHG"),
    "SZSE": ("SZSE", "SZ", "XSHE"),
    "BJSE": ("BJSE", "BSE", "BJ", "XBEI", "XBSE", "BEIJING", "北交所", "北京证券交易所"),
    "HKEX": ("HKEX", "HK", "HKSE", "SEHK", "XHKG", "香港", "港股", "港交所", "香港交易所"),
}
_ARCHIVED_OUTSIDE = {
    "SHSE": "(689|900)[0-9]{3}",
    "SZSE": "(200|201)[0-9]{3}",
    "BJSE": "((43|83|87|88|92)[0-9]{4}|899[0-9]{3})",
    "HKEX": "[0-9]{4,5}",
}


def _ordinary_a_share_sql(market: str, code: str) -> str:
    return (
        f"({code} <> '000000' and (({market} = 'SHSE' and {code} ~ '^(600|601|603|605|688)[0-9]{{3}}$')"
        f" or ({market} = 'SZSE' and {code} ~ '^(000|001|002|003|300|301|302)[0-9]{{3}}$'))) is true"
    )


def _outside_share_sql(market: str, code: str) -> str:
    matches = [
        f"({market} in ({', '.join(repr(alias) for alias in _MARKET_ALIASES[venue])}) and {code} ~ '^{pattern}$')"
        for venue, pattern in _ARCHIVED_OUTSIDE.items()
    ]
    return "(" + " or ".join(matches) + ") is true"


_REVIEWED_MARKET_ALIASES_SQL = ", ".join(
    f"('{venue_alias}', '{field_alias}')"
    for aliases in _MARKET_ALIASES.values()
    for venue_alias in aliases
    for field_alias in aliases
)


def _daily_decimal_sql(field: str) -> str:
    # Direct float8-to-numeric casts round to 15 digits. Use PostgreSQL's
    # round-trip text even if the caller requested fewer display digits.
    return f"""(case when current_setting('extra_float_digits')::int > 0
                     then daily.{field}::text::numeric
                     else readmodel.daily_float_decimal_v4(daily.{field}) end)"""


_COVERAGE_STATE_SELECT_SQL = f"""
with catalog as materialized (
    select distinct on (code) market,code,listed_date,delisted_date
    from ref.stock
    where identity_status='authoritative' and listed_date is not null
      and {_ordinary_a_share_sql('market', 'code')}
    order by code,(delisted_date is null) desc,listed_date desc,market
), open_dates as materialized (
    select trade_date from ref.trade_calendar
    where exchange='SHSE' and is_open and trade_date between %s::date and %s::date
), reviewed_actions as materialized (
    select scope.trade_date, decision.market, decision.code, decision.action
    from audit.stock_daily_recovery_scope scope join open_dates using (trade_date)
    cross join lateral jsonb_to_recordset(scope.reviewed_changes) as decision(market text, code text, action text)
    where {_ordinary_a_share_sql('decision.market', 'decision.code')}
), dated_catalog as (
    select catalog.market,catalog.code,open_dates.trade_date
    from catalog cross join open_dates
    where (catalog.listed_date is null or catalog.listed_date<=open_dates.trade_date)
      and (catalog.delisted_date is null or open_dates.trade_date<catalog.delisted_date)
      and not exists (
        select 1 from reviewed_actions decision
        where decision.trade_date=open_dates.trade_date and decision.market=catalog.market
          and decision.code=catalog.code and decision.action='delisted'
      )
    union all
    select decision.market,decision.code,decision.trade_date
    from reviewed_actions decision
    where decision.action='listed' and not exists (
        select 1 from catalog
        where catalog.market=decision.market and catalog.code=decision.code
          and (catalog.listed_date is null or catalog.listed_date<=decision.trade_date)
          and (catalog.delisted_date is null or decision.trade_date<catalog.delisted_date)
    )
), expected as materialized (
    select catalog.market,catalog.code,catalog.trade_date
    from dated_catalog catalog
    where not exists (
        select 1 from fact.stock_suspension_history suspension
        where suspension.market=catalog.market and suspension.code=catalog.code
          and suspension.status='suspended'
          and catalog.trade_date between suspension.suspend_start_date and suspension.suspend_end_date
      )
)
select expected.market,expected.code,expected.trade_date,
       count(daily.code)::int as actual_rows,
       count(daily.code) filter(where
           coalesce(daily.is_suspended,false)=false
           and daily.open > 0 and daily.high > 0 and daily.low > 0 and daily.close > 0 and daily.volume > 0
           and greatest(daily.open,daily.high,daily.low,daily.close,daily.volume) < 'Infinity'
           and daily.volume=trunc(daily.volume)
           and case
               when daily.amount is null then true
               when daily.amount > 0 and daily.amount < 'Infinity'::float8
                    and daily.low > 0 and daily.low <= daily.high and daily.high < 'Infinity'::float8
                    -- Bootstrap uses float8 shares, existing stores may use bigint.
                    and daily.volume > 0 and daily.volume < 9223372036854775808
               then {_daily_decimal_sql('amount')} between
                        {_daily_decimal_sql('low')} * daily.volume::bigint::numeric - 0.50
                    and {_daily_decimal_sql('high')} * daily.volume::bigint::numeric + 0.50
               else false
           end
           and daily.low<=least(daily.open,daily.close) and greatest(daily.open,daily.close)<=daily.high
       )::int as valid_rows
from expected
left join fact.stock_daily_1d daily
  on daily.market=expected.market and daily.code=expected.code and daily.trade_date=expected.trade_date
group by expected.market,expected.code,expected.trade_date
"""


_CREATE_STATE_SQL = "create temporary table query_read_daily_state on commit drop as" + _COVERAGE_STATE_SELECT_SQL


_REVIEWED_SCOPE_CTES_SQL = f"""
reviewed_rows as materialized (
    select scope.trade_date, record.kind, stock.identity,
           stock.identity->>'market' as market, stock.identity->>'code' as code
    from candidate_scopes scope
    cross join lateral (values ('active',scope.baseline_active), ('halted',scope.baseline_halted),
                               ('priced',scope.expected_priced), ('action',scope.reviewed_changes),
                               ('provisional',scope.provisional_keys)) as record(kind,entries)
    cross join lateral jsonb_array_elements(record.entries) as stock(identity)
), reviewed_identities as materialized (
    select trade_date,market,code,kind,
           {_ordinary_a_share_sql('market', 'code')} as ordinary,
           {_outside_share_sql('market', 'code')} as outside,
           (jsonb_typeof(identity->'market')='string' and jsonb_typeof(identity->'code')='string'
           and not exists (
               select 1 from (values ('exchange'),('stock_market'),('ts_code')) as fields(field)
               where coalesce(identity->>fields.field,'') <> '' and (
                   jsonb_typeof(identity->fields.field) <> 'string' or not (
                       (fields.field='ts_code' and upper(btrim(identity->>fields.field))=code)
                       or exists (
                           select 1 from (values {_REVIEWED_MARKET_ALIASES_SQL}) as aliases(base, value)
                           where aliases.base=market and (
                               (fields.field<>'ts_code' and upper(btrim(identity->>fields.field))=aliases.value)
                               or (fields.field='ts_code' and upper(btrim(identity->>fields.field)) in
                                   (aliases.value||'.'||code,code||'.'||aliases.value))
                           )
                       )
                   )
               )
           )) is true as valid_identity
    from reviewed_rows
), scopes as materialized (
    select candidate.* from candidate_scopes candidate
    where exists (
        select 1 from reviewed_identities identity
        where identity.trade_date=candidate.trade_date and (not identity.outside or not identity.valid_identity)
    ) or not exists (
        select 1 from reviewed_identities identity where identity.trade_date=candidate.trade_date
    )
)
"""


_REVIEWED_ACTION_MISMATCH_SQL = f"""
    select event.trade_date,event.market,event.code,'reviewed_action_transition' as kind
    from reviewed_rows event
    cross join lateral (
        select bool_or(roster.kind='active') as active,bool_or(roster.kind='halted') as halted
        from reviewed_identities roster
        where (roster.trade_date,roster.market,roster.code)=(event.trade_date,event.market,event.code)
          and roster.ordinary and roster.valid_identity
    ) baseline
    where event.kind='action' and {_ordinary_a_share_sql('event.market', 'event.code')}
      and (
          case when event.identity->>'effective_date' ~ '^[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}$'
                    and pg_input_is_valid(event.identity->>'effective_date','date')
               then (event.identity->>'effective_date')::date <= event.trade_date
               else false end
          and (
              (event.identity->>'action'='listed' and not baseline.active)
              or (event.identity->>'action'='delisted' and baseline.active and not baseline.halted)
          )
      ) is not true
"""

_OUT_OF_HORIZON_SCOPE_SQL = f"""
with candidate_scopes as materialized (
    select * from audit.stock_daily_recovery_scope where trade_date not between %s::date and %s::date
), {_REVIEWED_SCOPE_CTES_SQL}
select trade_date from scopes order by trade_date limit 1
"""


_CHECK_DATED_SCOPE_SQL = f"""
with bounds as (select %s::date as first, %s::date as last), candidate_scopes as materialized (
    select scope.* from audit.stock_daily_recovery_scope scope cross join bounds
    where scope.trade_date between bounds.first and bounds.last
), open_dates as materialized (
    select trade_date from ref.trade_calendar cross join bounds
    where exchange='SHSE' and is_open and trade_date between bounds.first and bounds.last
), {_REVIEWED_SCOPE_CTES_SQL}, invalid_reviewed as (
    select trade_date,market,code,kind from reviewed_identities
    where not valid_identity or (not ordinary and not outside)
    union all
    select trade_date,market,code,kind from reviewed_identities
    where ordinary group by trade_date,market,code,kind having count(*)>1
), invalid_action as (
    {_REVIEWED_ACTION_MISMATCH_SQL}
), invalid_catalog as (
    select day.trade_date,stock.market,stock.code
    from ref.stock stock join open_dates day
      on (stock.listed_date is null or stock.listed_date<=day.trade_date)
     and (stock.delisted_date is null or day.trade_date<stock.delisted_date)
    where stock.code is distinct from '000000'
      and not ({_outside_share_sql('stock.market', 'stock.code')})
      and (
          not ({_ordinary_a_share_sql('stock.market', 'stock.code')})
          -- Ordinary A-share historical recovery may retain a provisional
          -- catalog identity. Availability is checked by daily facts.
          or false
             and not exists (
                 select 1 from reviewed_rows event
                 where (event.trade_date,event.market,event.code)=(day.trade_date,stock.market,stock.code)
                   and event.kind='action' and event.identity->>'action'='listed'
             )
      )
    union all
    select daily.trade_date,daily.market,daily.code
    from fact.stock_daily_1d daily join open_dates using (trade_date)
    where {_ordinary_a_share_sql('daily.market','daily.code')}
      and not exists (
          select 1 from ref.stock known
          where (known.market,known.code)=(daily.market,daily.code)
            and known.identity_status='authoritative' and known.listed_date<=daily.trade_date
            and (known.delisted_date is null or known.delisted_date>daily.trade_date)
      )
      and not exists (
          select 1 from reviewed_rows event
          where (event.trade_date,event.market,event.code)=(daily.trade_date,daily.market,daily.code)
            and event.kind='action' and event.identity->>'action'='listed'
      )
), reviewed_sets as materialized (
    select trade_date,market,code,kind from reviewed_identities
    where ordinary and valid_identity and kind in ('active','halted')
), live_active as materialized (
    select scope.trade_date, stock.market, stock.code
    from scopes scope join ref.stock stock
      on stock.listed_date <= scope.trade_date
     and (stock.delisted_date is null or stock.delisted_date > scope.trade_date)
    where {_ordinary_a_share_sql('stock.market', 'stock.code')}
      and stock.identity_status = 'authoritative'
), live_sets as materialized (
    select trade_date,market,code,'active' as kind from live_active
    union all
    select active.trade_date,active.market,active.code,'halted' as kind from live_active active
    where exists (
        select 1 from fact.stock_suspension_history halt
        where halt.market=active.market and halt.code=active.code and halt.status='suspended'
          and active.trade_date between halt.suspend_start_date and halt.suspend_end_date
    )
), roster_differences as (
    (select * from reviewed_sets except select * from live_sets)
    union all
    (select * from live_sets except select * from reviewed_sets)
), approved_priced as materialized (
    select trade_date,market,code from reviewed_identities
    where ordinary and valid_identity and kind='priced'
), calculated_priced as (
    select state.trade_date,state.market,state.code
    from query_read_daily_state state join scopes using (trade_date)
), priced_differences as (
    (select * from approved_priced except select * from calculated_priced)
    union all
    (select * from calculated_priced except select * from approved_priced)
), permitted_facts as (
    select trade_date,market,code from approved_priced
    union all
    select trade_date,market,code from reviewed_sets where kind='halted'
)
select trade_date,market,code,kind
from (
    select scope.trade_date,null as market,null as code,'calendar' as kind,1 as priority from scopes scope
    where not exists (
        select 1 from ref.trade_calendar cal
        where cal.exchange='SHSE' and cal.trade_date=scope.trade_date and cal.is_open
    )
    union all
    select trade_date,market,code,'reviewed_'||kind||'_identity',1 from invalid_reviewed
    union all
    select trade_date,market,code,kind,1 from invalid_action
    union all
    select trade_date,market,code,'catalog_identity',1 from invalid_catalog
    union all
    select trade_date,market,code,kind,2 from roster_differences
    union all
    select trade_date,market,code,'priced',3 from priced_differences
    union all
    select daily.trade_date,daily.market,daily.code,'unexpected_fact',4
    from scopes scope join fact.stock_daily_1d daily using (trade_date)
    where {_ordinary_a_share_sql('daily.market', 'daily.code')}
      and not exists (
        select 1 from permitted_facts permitted
        where (permitted.trade_date,permitted.market,permitted.code)=(daily.trade_date,daily.market,daily.code)
      )
    union all
    select daily.trade_date,daily.market,daily.code,'fact_identity',1
    from fact.stock_daily_1d daily cross join bounds
    where daily.trade_date between bounds.first and bounds.last
      and not ({_ordinary_a_share_sql('daily.market', 'daily.code')})
      and not ({_outside_share_sql('daily.market', 'daily.code')})
) mismatches
order by trade_date,priority,market,code
limit 1
"""


_INSERT_DAY_SQL = """
insert into readmodel.stock_daily_coverage_day(
    dataset_version,trade_date,market,expected_rows,actual_rows,missing_rows,duplicate_rows,complete
)
select %s,trade_date,market,count(*)::int,
       count(*) filter(where actual_rows=1 and valid_rows=1)::int,
       count(*) filter(where actual_rows<>1 or valid_rows<>1)::int,
       coalesce(sum(greatest(actual_rows-1,0)),0)::int,
       bool_and(actual_rows=1 and valid_rows=1)
from query_read_daily_state
group by trade_date,market
order by trade_date,market
"""


_INSERT_GAP_SQL = """
insert into readmodel.stock_daily_coverage_gap(
    dataset_version,trade_date,market,code,reason,expected_rows,actual_rows
)
select %s,trade_date,market,code,
       case when actual_rows=0 then 'missing'
            when actual_rows>1 then 'duplicate'
            else 'invalid_required_fields' end,
       1,actual_rows
from query_read_daily_state
where actual_rows<>1 or valid_rows<>1
order by trade_date,market,code
"""


def _connect(*, autocommit: bool = False) -> psycopg.Connection[Any]:
    return psycopg.connect(
        host=os.environ["MARKETHUB_DB_HOST"],
        port=int(os.environ["MARKETHUB_DB_PORT"]),
        dbname=os.environ["MARKETHUB_DB_NAME"],
        user=os.environ["MARKETHUB_DB_USER"],
        password=os.environ["MARKETHUB_DB_PASSWORD"],
        connect_timeout=10,
        row_factory=dict_row,
        autocommit=autocommit,
        application_name="markethub-daily-coverage-readmodel",
    )


def _dataset_state(connection: psycopg.Connection[Any]) -> tuple[str, int, str]:
    row = connection.execute(
        "select baseline_id,generation from audit.dataset_version_state where dataset_id=%s",
        (STOCK_DAILY_DATASET_ID,),
    ).fetchone()
    if row is None:
        raise RuntimeError("stock_daily_1d dataset version state unavailable")
    baseline_id = str(row["baseline_id"])
    generation = int(row["generation"])
    return baseline_id, generation, dataset_version_from_state(STOCK_DAILY_DATASET_ID, baseline_id, generation)


def _set_build_state(
    dataset_version: str,
    generation: int,
    status: str,
    *,
    coverage_ready: bool,
    complete: bool,
    row_count: int = 0,
    checksum: str | None = None,
    error: str = "",
) -> None:
    with _connect(autocommit=True) as connection:
        connection.execute(
            _BUILD_STATE_SQL,
            (
                STOCK_DAILY_DATASET_ID,
                dataset_version,
                status,
                generation,
                coverage_ready,
                complete,
                row_count,
                checksum,
                coverage_ready,
                error[:4_000],
            ),
        )


@contextmanager
def _stock_fact_publication_lock():
    with _connect(autocommit=True) as lock_connection:
        lock_connection.execute("select pg_advisory_lock(hashtext('markethub:stock-fact-publication'))")
        try:
            yield
        finally:
            lock_connection.execute("select pg_advisory_unlock(hashtext('markethub:stock-fact-publication'))")


def _build_current_stock_daily_coverage_once(start: date | None = None, end: date | None = None) -> dict[str, object]:
    # Acquire the writer's lock before any source read or RR snapshot is taken.
    with _stock_fact_publication_lock():
        return _build_stock_daily_coverage_locked(start, end)


def _materialize_daily_coverage(connection, first: date, last: date) -> None:
    connection.execute(_CREATE_STATE_SQL, (first, last))
    mismatch = connection.execute(
        f"select * from ({_CHECK_DATED_SCOPE_SQL}) checked where kind <> 'catalog_identity'",
        (first, last),
    ).fetchone()
    if mismatch is not None:
        raise RuntimeError(f"reviewed daily recovery coverage differs from the current roster: {dict(mismatch)}")


def inspect_stock_daily_day(connection, trade_date: date) -> dict[str, dict[str, int]]:
    """Check one day inside the caller's snapshot, including reviewed scope drift."""
    result = connection.execute(f"""
        with query_read_daily_state as materialized ({_COVERAGE_STATE_SELECT_SQL}),
        mismatch as materialized ({_CHECK_DATED_SCOPE_SQL}),
        counts as (
            select market,count(*)::int as expected,
                   count(*) filter(where actual_rows=1 and valid_rows=1)::int as complete
            from query_read_daily_state group by market
        )
        select (select row_to_json(mismatch) from mismatch) as mismatch,
               coalesce((select jsonb_object_agg(market, jsonb_build_object('expected',expected,'complete',complete))
                         from counts),'{{}}'::jsonb) as markets
    """, (trade_date, trade_date, trade_date, trade_date)).fetchone()
    if result["mismatch"] is not None:
        raise RuntimeError(f"reviewed daily recovery coverage differs from the current roster: {result['mismatch']}")
    return result["markets"]


def _check_bounded_stock_daily_coverage(first: date, last: date, dataset_version: str) -> dict[str, object]:
    with _connect() as connection:
        connection.execute("set transaction isolation level repeatable read")
        _, generation, snapshot_version = _dataset_state(connection)
        if snapshot_version != dataset_version:
            raise DatasetVersionChanged(f"dataset changed before bounded coverage check: {snapshot_version}")
        _materialize_daily_coverage(connection, first, last)
        counts = connection.execute("""
            select count(distinct (trade_date, market)) as day_rows,
                   count(*) filter(where actual_rows<>1 or valid_rows<>1) as gap_rows
            from query_read_daily_state
        """).fetchone()
    with _connect() as connection:
        _, _, current_version = _dataset_state(connection)
    if current_version != dataset_version:
        raise DatasetVersionChanged(f"dataset changed during bounded coverage check: {current_version}")
    complete = bool(counts["day_rows"]) and not counts["gap_rows"]
    return {
        "dataset_id": STOCK_DAILY_DATASET_ID, "dataset_version": dataset_version, "generation": generation,
        "start": first.isoformat(), "end": last.isoformat(), "day_rows": counts["day_rows"],
        "gap_rows": counts["gap_rows"], "complete": complete, "scope": "bounded",
        "status": "checked" if complete else "failed",
    }


def _build_stock_daily_coverage_locked(start: date | None, end: date | None) -> dict[str, object]:
    with _connect() as probe:
        _, generation, dataset_version = _dataset_state(probe)
        bounds = probe.execute(
            "select max(first) first,max(last) last from ("
            "select market,min(trade_date) first,max(trade_date) last from fact.stock_daily_1d "
            f"where {_ordinary_a_share_sql('market', 'code')} group by market) market_bounds"
        ).fetchone()
    if bounds is None or bounds["first"] is None or bounds["last"] is None:
        raise RuntimeError("stock_daily_1d is empty")
    first = max(start, bounds["first"]) if start else bounds["first"]
    last = min(end, bounds["last"]) if end else bounds["last"]
    if first > last:
        raise RuntimeError(f"empty coverage range: {first}..{last}")
    if start is not None or end is not None:
        return _check_bounded_stock_daily_coverage(first, last, dataset_version)
    _set_build_state(dataset_version, generation, "building", coverage_ready=False, complete=False)
    try:
        with _connect() as connection:
            connection.execute("set transaction isolation level repeatable read")
            _, snapshot_generation, snapshot_version = _dataset_state(connection)
            if snapshot_version != dataset_version:
                raise DatasetVersionChanged(f"dataset changed before coverage build: {dataset_version} -> {snapshot_version}")
            uncovered = connection.execute(_OUT_OF_HORIZON_SCOPE_SQL, (first, last)).fetchone()
            if uncovered is not None:
                raise RuntimeError(f"reviewed daily recovery is outside the fact horizon: {uncovered['trade_date']}")
            connection.execute("delete from readmodel.stock_daily_coverage_day where dataset_version=%s", (dataset_version,))
            connection.execute("delete from readmodel.stock_daily_coverage_gap where dataset_version=%s", (dataset_version,))
            _materialize_daily_coverage(connection, first, last)
            connection.execute(_INSERT_DAY_SQL, (dataset_version,))
            connection.execute(_INSERT_GAP_SQL, (dataset_version,))
            day_rows = connection.execute(
                "select trade_date,market,expected_rows,actual_rows,missing_rows,duplicate_rows,complete "
                "from readmodel.stock_daily_coverage_day where dataset_version=%s order by trade_date,market",
                (dataset_version,),
            ).fetchall()
            gap_rows = connection.execute(
                "select trade_date,market,code,reason,expected_rows,actual_rows "
                "from readmodel.stock_daily_coverage_gap where dataset_version=%s order by trade_date,market,code,reason",
                (dataset_version,),
            ).fetchall()
            digest = hashlib.sha256()
            for row in (*day_rows, *gap_rows):
                digest.update(json.dumps(dict(row), sort_keys=True, default=str, separators=(",", ":")).encode())
            complete = bool(day_rows) and not gap_rows and all(bool(row["complete"]) for row in day_rows)
            # Keep an incomplete historical coverage build queryable and
            # auditable.  The gap rows remain the source of truth for any
            # endpoint that requires complete coverage.
            status = "parquet_pending" if complete else "coverage_pending"
            error = "" if complete else f"daily coverage gaps={len(gap_rows)}"
            connection.execute(
                _BUILD_STATE_SQL,
                (
                    STOCK_DAILY_DATASET_ID,
                    dataset_version,
                    status,
                    snapshot_generation,
                    True,
                    complete,
                    len(day_rows) + len(gap_rows),
                    digest.hexdigest(),
                    True,
                    error,
                ),
            )
        with _connect() as verify:
            _, current_generation, current_version = _dataset_state(verify)
        if current_version != dataset_version:
            error = f"dataset changed during coverage build: {dataset_version} -> {current_version}"
            _set_build_state(dataset_version, generation, "failed", coverage_ready=False, complete=False, error=error)
            raise DatasetVersionChanged(error)
        return {
            "dataset_id": STOCK_DAILY_DATASET_ID,
            "dataset_version": dataset_version,
            "generation": current_generation,
            "start": first.isoformat(),
            "end": last.isoformat(),
            "day_rows": len(day_rows),
            "gap_rows": len(gap_rows),
            "complete": complete,
            "checksum_sha256": digest.hexdigest(),
            "status": status,
        }
    except BaseException as exc:
        _set_build_state(dataset_version, generation, "failed", coverage_ready=False, complete=False, error=str(exc))
        raise


def build_current_stock_daily_coverage(start: date | None = None, end: date | None = None) -> dict[str, object]:
    attempts, base_backoff_seconds = _coverage_retry_config()
    retryable = (DatasetVersionChanged, psycopg.errors.SerializationFailure)
    for attempt in range(1, attempts + 1):
        try:
            result = _build_current_stock_daily_coverage_once(start, end)
            if attempt > 1:
                LOGGER.info("daily coverage build recovered attempt=%s/%s dataset_version=%s", attempt, attempts, result["dataset_version"])
            return result
        except retryable as exc:
            if attempt == attempts:
                message = f"daily coverage build exhausted retry budget attempts={attempts}: {exc}"
                LOGGER.error(message)
                raise RuntimeError(message) from exc
            delay = base_backoff_seconds * (2 ** (attempt - 1))
            LOGGER.warning(
                "daily coverage build retry attempt=%s/%s delay_seconds=%.3f reason=%s",
                attempt,
                attempts,
                delay,
                exc,
            )
            time.sleep(delay)
    raise AssertionError("coverage retry loop unexpectedly exited")


def ensure_current_stock_daily_coverage() -> dict[str, object]:
    with _connect() as connection:
        _, generation, dataset_version = _dataset_state(connection)
        state = connection.execute(
            "select status,coverage_ready,complete,row_count,checksum_sha256,error_message,built_at_utc "
            f"from readmodel.dataset_build_state where dataset_id=%s and dataset_version=%s and stock_daily_scope='{STOCK_DAILY_COVERAGE_SCOPE}'",
            (STOCK_DAILY_DATASET_ID, dataset_version),
        ).fetchone()
    if state is None or not bool(state["coverage_ready"]):
        return build_current_stock_daily_coverage()
    return {
        "dataset_id": STOCK_DAILY_DATASET_ID,
        "dataset_version": dataset_version,
        "generation": generation,
        "status": str(state["status"]),
        "complete": bool(state["complete"]),
        "row_count": int(state["row_count"]),
        "checksum_sha256": str(state["checksum_sha256"] or ""),
        "error": str(state["error_message"] or ""),
        "built_at_utc": str(state["built_at_utc"] or ""),
        "cached": True,
    }


def mark_stock_daily_publication_online(dataset_version: str) -> None:
    with _connect(autocommit=True) as connection:
        result = connection.execute(
            "update readmodel.dataset_build_state set status='online',updated_at_utc=clock_timestamp() "
            "where dataset_id=%s and dataset_version=%s and coverage_ready and complete "
            f"and stock_daily_scope='{STOCK_DAILY_COVERAGE_SCOPE}'",
            (STOCK_DAILY_DATASET_ID, dataset_version),
        )
        if result.rowcount != 1:
            raise RuntimeError(f"complete coverage state unavailable for publication: {dataset_version}")


# Keep rolling deployments compatible with an already-installed publisher
# process while the runtime script is atomically updated to the new name.
mark_stock_daily_publication_ready = mark_stock_daily_publication_online


def load_stock_daily_coverage_summary(
    dataset_version: str,
    start_date: str,
    end_date: str,
    *,
    codes: list[str] | None = None,
    allow_incomplete: bool = False,
) -> tuple[dict[str, object], list[dict[str, object]]]:
    import time

    started = time.perf_counter()
    state = query_dataframe(
        "select coverage_ready,status,complete,error_message from readmodel.dataset_build_state "
        f"where dataset_id=%s and dataset_version=%s and stock_daily_scope='{STOCK_DAILY_COVERAGE_SCOPE}'",
        (STOCK_DAILY_DATASET_ID, dataset_version),
    )
    if len(state.index) != 1 or not bool(state.iloc[0].get("coverage_ready", False)):
        raise HTTPException(
            status_code=503,
            detail={
                "code": "READ_MODEL_NOT_READY",
                "message": "日线 coverage read model 尚未就绪",
                "details": {"dataset_id": STOCK_DAILY_DATASET_ID, "dataset_version": dataset_version},
            },
        )
    if codes:
        day = None
        row: dict[str, object] = {
            "expected_total": 0,
            "actual_total": 0,
            "missing_total": 0,
            "duplicate_total": 0,
        }
    else:
        day = query_dataframe(
            "select coalesce(sum(expected_rows),0)::bigint expected_total,"
            "coalesce(sum(actual_rows),0)::bigint actual_total,"
            "coalesce(sum(missing_rows),0)::bigint missing_total,"
            "coalesce(sum(duplicate_rows),0)::bigint duplicate_total "
            "from readmodel.stock_daily_coverage_day "
            "where dataset_version=%s and market in ('SHSE','SZSE') and trade_date between %s::date and %s::date",
            (dataset_version, start_date, end_date),
        )
        row = day.iloc[0].to_dict() if len(day.index) == 1 else {}
    gap_params: tuple[object, ...] = (dataset_version, start_date, end_date)
    gap_filter = ""
    if codes:
        gap_filter = " and code=any(%s::text[])"
        gap_params += (codes,)
    gaps = query_dataframe(
        "select market,code,trade_date,reason,expected_rows,actual_rows "
        "from readmodel.stock_daily_coverage_gap "
        "where dataset_version=%s and market in ('SHSE','SZSE') and trade_date between %s::date and %s::date" + gap_filter +
        " order by trade_date,market,code limit 100",
        gap_params,
    )
    record_stage_ms("coverage", (time.perf_counter() - started) * 1_000)
    gap_items = [entry.to_dict() for _, entry in gaps.iterrows()]
    if codes and gap_items:
        row["missing_total"] = sum(1 for item in gap_items if item["reason"] != "duplicate")
        row["duplicate_total"] = sum(max(int(item["actual_rows"]) - 1, 0) for item in gap_items)
    if not allow_incomplete and (gap_items or int(row.get("missing_total", 0) or 0) or int(row.get("duplicate_total", 0) or 0)):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "DATA_INCOMPLETE",
                "message": "日线窗口完整性校验失败，拒绝返回部分数据",
                "details": {
                    "dataset_id": STOCK_DAILY_DATASET_ID,
                    "dataset_version": dataset_version,
                    "expected_rows": int(row.get("expected_total", 0) or 0),
                    "actual_rows": int(row.get("actual_total", 0) or 0),
                    "missing_rows": int(row.get("missing_total", 0) or 0),
                    "duplicate_rows": int(row.get("duplicate_total", 0) or 0),
                    "gap_sample": gap_items[:20],
                    "repair_endpoint": "/api/admin/data-repairs",
                },
            },
        )
    return row, gap_items
