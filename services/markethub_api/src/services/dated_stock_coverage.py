"""Common dated ordinary A-share denominator for daily fact readers."""

from quotemux.dated_stock_scope import dated_stock_day_condition, reviewed_stock_actions_sql
from quotemux.stock_scope import stock_market_condition

from services.daily_coverage_read_model import _outside_share_sql


COVERAGE_SCHEMA_SQL = """
with required(namespace, relation_name, columns) as (values
    ('ref', 'stock', array['market','code','identity_status','listed_date','delisted_date']),
    ('ref', 'trade_calendar', array['exchange','trade_date','is_open']),
    ('fact', 'stock_daily_1d', array[
        'market','code','trade_date','open','high','low','close','pre_close','volume','amount','is_suspended','loaded_at'
    ]),
    ('fact', 'stock_suspension_history', array[
        'market','code','status','suspend_start_date','suspend_end_date'
    ]),
    ('audit', 'stock_daily_recovery_scope', array[
        'trade_date','baseline_active','baseline_halted','expected_priced','reviewed_changes','provisional_keys'
    ])
), inspected as (
    select required.namespace, required.relation_name, relation.oid is not null as present,
           (relation.relkind in ('r','p') and pg_catalog.has_schema_privilege(schema.oid,'USAGE')
            and pg_catalog.has_table_privilege(relation.oid,'SELECT')
            and not pg_catalog.row_security_active(relation.oid)) is true as readable,
           required.columns <@ array(
               select attribute.attname::text
               from pg_catalog.pg_attribute attribute
               where attribute.attrelid=relation.oid and attribute.attnum>0 and not attribute.attisdropped
                 and case
                     when attribute.attname in ('trade_date','listed_date','delisted_date',
                                                'suspend_start_date','suspend_end_date')
                         then attribute.atttypid='date'::pg_catalog.regtype
                     when attribute.attname in ('is_open','is_suspended')
                         then attribute.atttypid='bool'::pg_catalog.regtype
                     when attribute.attname in ('baseline_active','baseline_halted','expected_priced',
                                                'reviewed_changes','provisional_keys')
                         then attribute.atttypid='jsonb'::pg_catalog.regtype
                     else true
                 end
           ) as shaped
    from required
    left join pg_catalog.pg_namespace schema on schema.nspname=required.namespace
    left join pg_catalog.pg_class relation on relation.relnamespace=schema.oid
        and relation.relname=required.relation_name
)
select bool_and(case relation_name
                   when 'stock_daily_recovery_scope' then not present or (readable and shaped)
                   when 'stock_suspension_history' then not present or readable
                   else readable and shaped
               end) as ready,
       bool_or(readable and shaped) filter (where relation_name='stock_daily_recovery_scope') as actions_available,
       bool_or(readable and shaped) filter (where relation_name='stock_suspension_history') as halts_available
from inspected
"""


def _independent_halts_cte(available: bool) -> str:
    if not available:
        return """coverage_halts as (
            select null::text as market,null::text as code,null::date as trade_date where false
        )"""
    # An independent history interval may cover several exchange dates.
    return """
        coverage_halts as materialized (
            select halt.market,halt.code,day.trade_date
            from fact.stock_suspension_history halt
            join candidate_stock_days day
              on (halt.suspend_start_date is null or halt.suspend_start_date<=day.trade_date)
             and (halt.suspend_end_date is null or halt.suspend_end_date>=day.trade_date)
            group by halt.market,halt.code,day.trade_date
            having count(*)=1 and bool_and((
                halt.status='suspended' and isfinite(halt.suspend_start_date) and isfinite(halt.suspend_end_date)
            ) is true)
        )
    """


def dated_stock_coverage_ctes(*, actions_available: bool = True, halts_available: bool = True) -> str:
    """Use one coverage_bounds(first_day, last_day, codes text[]) row."""
    reviewed_issues = """
        union all
        select issue.trade_date, null::text, null::text, 'reviewed_scope_conflict'
        from invalid_stock_review_days issue cross join coverage_bounds bounds
        where cardinality(bounds.codes)=0 or exists (
            select from invalid_stock_review_actions action
            where action.trade_date=issue.trade_date and (action.code is null or action.code=any(bounds.codes))
        )
    """ if actions_available else ""
    reviewed_listed_date = """
        (select approval.effective_date::date from stock_review_keys approval
         where (approval.trade_date,approval.market,approval.code)=(candidate.trade_date,candidate.market,candidate.code)
           and approval.action='listed' and exists (
               select from reviewed_stock_actions reviewed
               where (reviewed.trade_date,reviewed.market,reviewed.code)
                   =(candidate.trade_date,candidate.market,candidate.code)
                 and reviewed.action='listed'
           ))
    """ if actions_available else "null::date"
    return f"""
        coverage_calendar as materialized (
            select calendar.trade_date,
                   count(*)=1 and bool_and(calendar.is_open is true) as is_open,
                   count(*)<>1 or bool_or(calendar.is_open is null) as calendar_conflict
            from ref.trade_calendar calendar cross join coverage_bounds bounds
            where calendar.exchange='SHSE' and calendar.trade_date between bounds.first_day and bounds.last_day
            group by calendar.trade_date
        ), coverage_days as materialized (
            select trade_date,is_open,calendar_conflict from coverage_calendar
            union all
            select day.value::date, false, true
            from coverage_bounds bounds
            cross join lateral generate_series(bounds.first_day::timestamp,bounds.last_day::timestamp,interval '1 day') day(value)
            where not exists (select from coverage_calendar calendar where calendar.trade_date=day.value::date)
        ), candidate_stock_days as materialized (
            select trade_date from coverage_calendar where is_open
        ), {reviewed_stock_actions_sql(actions_available)},
        coverage_reference as materialized (
            select stock.market,stock.code,stock.listed_date,stock.delisted_date,stock.identity_status
            from ref.stock stock cross join coverage_bounds bounds
            where (stock.market='SZSE' and stock.code='000000') is not true
              and not ({_outside_share_sql('stock.market', 'stock.code')})
              and (cardinality(bounds.codes)=0 or stock.code=any(bounds.codes))
        ), coverage_catalog_candidates as materialized (
            select stock.market,stock.code,day.trade_date
            from coverage_reference stock cross join candidate_stock_days day
            where (stock.listed_date is null or not isfinite(stock.listed_date) or stock.listed_date<=day.trade_date)
              and (stock.delisted_date is null or stock.delisted_date>day.trade_date)
        ), coverage_candidates as materialized (
            select candidate.market,candidate.code,candidate.trade_date
            from coverage_catalog_candidates candidate
            where not exists (
                select from reviewed_stock_actions reviewed
                where (reviewed.trade_date,reviewed.market,reviewed.code)
                    =(candidate.trade_date,candidate.market,candidate.code)
                  and reviewed.action='delisted'
            )
            union
            select reviewed.market,reviewed.code,reviewed.trade_date
            from reviewed_stock_actions reviewed cross join coverage_bounds bounds
            where reviewed.action='listed' and (cardinality(bounds.codes)=0 or reviewed.code=any(bounds.codes))
        ), coverage_reference_dates as (
            select stock.market,stock.code,min(stock.listed_date) as listed_date,min(stock.delisted_date) as delisted_date
            from coverage_reference stock group by stock.market,stock.code
        ), coverage_roster as materialized (
            select candidate.market,candidate.code,candidate.trade_date,
                   coalesce({reviewed_listed_date}, reference.listed_date) as listed_date,reference.delisted_date
            from coverage_candidates candidate
            left join coverage_reference_dates reference using (market,code)
            where {stock_market_condition('candidate')} and {dated_stock_day_condition('candidate')}
        ), coverage_bars as materialized (
            select bar.market,bar.code,bar.trade_date,count(*)::int as bar_count,
                   min(bar.open) as open,min(bar.high) as high,min(bar.low) as low,min(bar.close) as close,
                   min(bar.pre_close) as pre_close,min(bar.volume) as volume,min(bar.amount) as amount,
                   bool_or(bar.is_suspended) as is_suspended,min(bar.loaded_at) as loaded_at
            from fact.stock_daily_1d bar
            join candidate_stock_days day using (trade_date)
            cross join coverage_bounds bounds
            where (bar.market='SZSE' and bar.code='000000') is not true
              and not ({_outside_share_sql('bar.market', 'bar.code')})
              and (cardinality(bounds.codes)=0 or bar.code=any(bounds.codes))
            group by bar.trade_date,bar.market,bar.code
        ), {_independent_halts_cte(halts_available)},
        coverage_suspension_and_prices as materialized (
            select roster.*,
                   coalesce(bar.bar_count,0) as bar_count,bar.open,bar.high,bar.low,bar.close,bar.pre_close,
                   bar.volume,bar.amount,bar.is_suspended,bar.loaded_at,
                   halt.code is not null as independently_halted,
                   (bar.bar_count=1 and bar.is_suspended is distinct from true and halt.code is null
                    and 0<bar.open and bar.open<'Infinity'::float8
                    and 0<bar.high and bar.high<'Infinity'::float8
                    and 0<bar.low and bar.low<'Infinity'::float8
                    and 0<bar.close and bar.close<'Infinity'::float8
                    and 0<bar.pre_close and bar.pre_close<'Infinity'::float8
                    and 0<bar.volume and bar.volume<'Infinity'::float8
                    and bar.volume=trunc(bar.volume)
                    and 0<bar.amount and bar.amount<'Infinity'::float8
                    and bar.low<=least(bar.open,bar.close) and greatest(bar.open,bar.close)<=bar.high) is true as priced,
                   (halt.code is not null and coalesce(bar.bar_count,0)<=1
                    and coalesce(bar.volume,0)=0 and coalesce(bar.amount,0)=0) as covered_suspension
            from coverage_roster roster
            left join coverage_bars bar using (market,code,trade_date)
            left join coverage_halts halt using (market,code,trade_date)
        ), coverage_rows as materialized (
            select state.*,
                   case when bar_count>1 then 'duplicate_fact'
                        when priced or covered_suspension then null
                        when independently_halted then 'suspension_conflict'
                        when bar_count=0 then 'absent'
                        when is_suspended is true then 'unresolved_suspension'
                        else 'invalid_required_field'
                   end as gap_kind
            from coverage_suspension_and_prices state
        ), coverage_identity_issues as materialized (
            select day.trade_date, null::text as market, null::text as code, 'calendar_unresolved'::text as kind
            from coverage_days day where day.calendar_conflict
            union all
            select candidate.trade_date,candidate.market,candidate.code,'reference_identity_unresolved'
            from coverage_candidates candidate
            where not exists (
                select from coverage_roster roster
                where (roster.trade_date,roster.market,roster.code)=(candidate.trade_date,candidate.market,candidate.code)
            )
            union all
            select bar.trade_date,bar.market,bar.code,'fact_identity_unresolved'
            from coverage_bars bar
            full join coverage_roster roster
              on (roster.trade_date,roster.market,roster.code)=(bar.trade_date,bar.market,bar.code)
            where roster.code is null and (
                ({stock_market_condition('bar')}) is not true
                or not (
                    exists (
                        select from reviewed_stock_actions reviewed
                        where (reviewed.trade_date,reviewed.market,reviewed.code)=(bar.trade_date,bar.market,bar.code)
                          and reviewed.action='delisted'
                    )
                    or exists (
                        select from coverage_reference known
                        where (known.market,known.code)=(bar.market,bar.code)
                          and known.identity_status='authoritative' and isfinite(known.listed_date)
                          and (known.listed_date>bar.trade_date or known.delisted_date<=bar.trade_date)
                    )
                )
            )
            {reviewed_issues}
        )
    """


def recent_stock_coverage_ctes(*, actions_available: bool = True) -> str:
    """Build the reduced roster and identity CTEs used by recent daily checks.

    Recent coverage only needs the ordinary-A roster, unmatched daily fact
    identities and the calendar. It does not need halt classification or the
    priced/suspension row contract built by ``dated_stock_coverage_ctes``.
    """
    review_sql = reviewed_stock_actions_sql(actions_available)
    reviewed_issues = """
        union all
        select issue.trade_date, null::text, null::text, 'reviewed_scope_conflict'
        from invalid_stock_review_days issue cross join coverage_bounds bounds
        where cardinality(bounds.codes)=0 or exists (
            select from invalid_stock_review_actions action
            where action.trade_date=issue.trade_date and (action.code is null or action.code=any(bounds.codes))
        )
    """ if actions_available else ""
    return f"""
        coverage_calendar as materialized (
            select calendar.trade_date,
                   count(*)=1 and bool_and(calendar.is_open is true) as is_open,
                   count(*)<>1 or bool_or(calendar.is_open is null) as calendar_conflict
            from ref.trade_calendar calendar cross join coverage_bounds bounds
            where calendar.exchange='SHSE' and calendar.trade_date between bounds.first_day and bounds.last_day
            group by calendar.trade_date
        ), coverage_days as materialized (
            select trade_date,is_open,calendar_conflict from coverage_calendar
            union all
            select day.value::date, false, true
            from coverage_bounds bounds
            cross join lateral generate_series(bounds.first_day::timestamp,bounds.last_day::timestamp,interval '1 day') day(value)
            where not exists (select from coverage_calendar calendar where calendar.trade_date=day.value::date)
        ), candidate_stock_days as materialized (
            select trade_date from coverage_calendar where is_open
        ), {review_sql},
        coverage_reference as materialized (
            select stock.market,stock.code,stock.listed_date,stock.delisted_date,stock.identity_status
            from ref.stock stock cross join coverage_bounds bounds
            where (stock.market='SZSE' and stock.code='000000') is not true
              and not ({_outside_share_sql('stock.market', 'stock.code')})
              and (cardinality(bounds.codes)=0 or stock.code=any(bounds.codes))
        ), coverage_catalog_candidates as materialized (
            select stock.market,stock.code,day.trade_date
            from coverage_reference stock cross join candidate_stock_days day
            where (stock.listed_date is null or not isfinite(stock.listed_date) or stock.listed_date<=day.trade_date)
              and (stock.delisted_date is null or stock.delisted_date>day.trade_date)
        ), coverage_candidates as materialized (
            select candidate.market,candidate.code,candidate.trade_date
            from coverage_catalog_candidates candidate
            where not exists (
                select from reviewed_stock_actions reviewed
                where (reviewed.trade_date,reviewed.market,reviewed.code)
                    =(candidate.trade_date,candidate.market,candidate.code)
                  and reviewed.action='delisted'
            )
            union
            select reviewed.market,reviewed.code,reviewed.trade_date
            from reviewed_stock_actions reviewed cross join coverage_bounds bounds
            where reviewed.action='listed' and (cardinality(bounds.codes)=0 or reviewed.code=any(bounds.codes))
        ), coverage_reference_dates as (
            select stock.market,stock.code,min(stock.listed_date) as listed_date,min(stock.delisted_date) as delisted_date
            from coverage_reference stock group by stock.market,stock.code
        ), coverage_roster as materialized (
            select candidate.market,candidate.code,candidate.trade_date,
                   reference.listed_date,reference.delisted_date
            from coverage_candidates candidate
            left join coverage_reference_dates reference using (market,code)
            where {stock_market_condition('candidate')} and {dated_stock_day_condition('candidate')}
        ), coverage_bars as materialized (
            select distinct bar.market,bar.code,bar.trade_date
            from fact.stock_daily_1d bar
            join candidate_stock_days day using (trade_date)
            cross join coverage_bounds bounds
            where (bar.market='SZSE' and bar.code='000000') is not true
              and not ({_outside_share_sql('bar.market', 'bar.code')})
              and (cardinality(bounds.codes)=0 or bar.code=any(bounds.codes))
        ), coverage_identity_issues as materialized (
            select day.trade_date, null::text as market, null::text as code, 'calendar_unresolved'::text as kind
            from coverage_days day where day.calendar_conflict
            union all
            select candidate.trade_date,candidate.market,candidate.code,'reference_identity_unresolved'
            from coverage_candidates candidate
            where not exists (
                select from coverage_roster roster
                where (roster.trade_date,roster.market,roster.code)=(candidate.trade_date,candidate.market,candidate.code)
            )
            union all
            select bar.trade_date,bar.market,bar.code,'fact_identity_unresolved'
            from coverage_bars bar
            full join coverage_roster roster
              on (roster.trade_date,roster.market,roster.code)=(bar.trade_date,bar.market,bar.code)
            where roster.code is null and (
                ({stock_market_condition('bar')}) is not true
                or not (
                    exists (
                        select from reviewed_stock_actions reviewed
                        where (reviewed.trade_date,reviewed.market,reviewed.code)=(bar.trade_date,bar.market,bar.code)
                          and reviewed.action='delisted'
                    )
                    or exists (
                        select from coverage_reference known
                        where (known.market,known.code)=(bar.market,bar.code)
                          and known.identity_status='authoritative' and isfinite(known.listed_date)
                          and (known.listed_date>bar.trade_date or known.delisted_date<=bar.trade_date)
                    )
                )
            )
            {reviewed_issues}
        )
    """
