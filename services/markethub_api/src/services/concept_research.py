from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import math
from datetime import date
from typing import Any, Literal

import pandas as pd
from fastapi import HTTPException
from quotemux.dated_stock_scope import dated_stock_day_condition, reviewed_stock_actions_sql
from quotemux.infra.db.client import query_dataframe
from quotemux.local_stock_finance import (
    FORMAL_FINANCE_DAY,
    _AVAILABILITY_SQL,
    _FORMAL_FINANCE_READABLE_SQL,
    _PROOF_COLUMNS,
    _available_columns,
    _reviewed_actions_available,
)
from quotemux.stock_scope import concept_membership_market_condition

from routers.concept_research_models import (
    ConceptCatalogEnvelope,
    ConceptCatalogResearchItem,
    ConceptDailyBarsEnvelope,
    ConceptDailyBarResearchItem,
    ConceptDailyStatsEnvelope,
    ConceptDailyStatsResearchItem,
    ConceptLineageItem,
    ConceptMemberHistoryEnvelope,
    ConceptMemberHistoryResearchItem,
    ConceptMembershipEnvelope,
    ConceptMembershipResearchItem,
    ConceptMoneyFlowEnvelope,
    ConceptMoneyFlowResearchItem,
    ConceptResearchMeta,
)
from services.daily_coverage_read_model import _outside_share_sql
from services.dated_stock_coverage import _independent_halts_cte
from services.market_data_version import current_market_data_lineage, require_market_data_version


_MEMBERSHIP_PIT_COLUMNS_QUERY = """
select column_name
from information_schema.columns
where table_schema = 'ref'
  and table_name = 'concept_stock_membership'
  and column_name in ('knowledge_time', 'knowledge_time_status')
order by column_name
"""

PITMode = Literal["effective-date", "approx-historical", "strict"]
EFFECTIVE_DATE_ISSUE = "CONCEPT_MEMBERSHIP_EFFECTIVE_DATE"
APPROX_HISTORICAL_ISSUE = "CONCEPT_MEMBERSHIP_APPROX_HISTORICAL_EFFECTIVE_DATE"
EFFECTIVE_DATE_SEMANTICS = (
    "membership eligibility uses the stored valid_from/valid_to interval on the trade date; "
    "knowledge_time is neither read nor inferred"
)
OUTSIDE_SCOPE_BARS = "CONCEPT_DAILY_BAR_MARKET_SCOPE_UNAVAILABLE"
FORMAL_FINANCE_REVIEW_UNAVAILABLE = f"CONCEPT_DATED_FINANCE_REVIEW_UNAVAILABLE:{FORMAL_FINANCE_DAY}"
FINANCE_MEMBER_IDENTITY_UNRESOLVED = "CONCEPT_FINANCE_MEMBER_IDENTITY_UNRESOLVED"
FINANCE_SUSPENSION_UNRESOLVED = "CONCEPT_FINANCE_SUSPENSION_UNRESOLVED"
DATED_MEMBERSHIP_REVIEW_CONFLICT = "CONCEPT_DATED_MEMBERSHIP_REVIEW_CONFLICT"


def _stock_membership_scope(alias: str) -> str:
    return f"""coalesce((
        ({alias}.stock_market = 'SHSE' and {alias}.stock_code ~ '^(6[0-9]{{5}}|900[0-9]{{3}}|5[0-9]{{5}})$')
        or ({alias}.stock_market = 'SZSE' and {alias}.stock_code ~ '^[01237][0-9]{{5}}$')
    ), false)"""


def _ordinary_membership_sql(alias: str) -> str:
    return f"({concept_membership_market_condition(alias)} and {alias}.stock_code <> '000000') is true"


def _candidate_membership_sql(alias: str) -> str:
    # Keep unresolved historical identities visible as coverage issues.
    return f"not ({_outside_share_sql(f'{alias}.stock_market', f'{alias}.stock_code')})"


_CONCEPT_EVIDENCE_SQL = f"""
    with core as ({_AVAILABILITY_SQL}),
    typed_columns(table_name, column_name, column_type) as (
        values ('stock', 'listed_date', 'date'), ('stock', 'delisted_date', 'date'),
               ('trade_calendar', 'trade_date', 'date'), ('trade_calendar', 'is_open', 'boolean'),
               ('stock_suspension_history', 'suspend_start_date', 'date'),
               ('stock_suspension_history', 'suspend_end_date', 'date'),
               ('stock_daily_recovery_scope', 'trade_date', 'date'),
               ('stock_daily_recovery_scope', 'baseline_active', 'jsonb'),
               ('stock_daily_recovery_scope', 'baseline_halted', 'jsonb'),
               ('stock_daily_recovery_scope', 'expected_priced', 'jsonb'),
               ('stock_daily_recovery_scope', 'reviewed_changes', 'jsonb'),
               ('stock_daily_recovery_scope', 'provisional_keys', 'jsonb'),
               ('stock_daily_financial_review', 'trade_date', 'date'),
               ('stock_daily_financial_review', 'market_scope', 'text'),
               ('stock_daily_financial_read_identity', 'trade_date', 'date'),
               ('stock_daily_financial_read_identity', 'read_identity_sha256', 'text')
    )
    select core.table_name, core.columns, core.proof_functions_available, exists (
        select from pg_catalog.pg_class relation
        join pg_catalog.pg_namespace schema on schema.oid=relation.relnamespace
        where schema.nspname='audit' and relation.relname='stock_daily_recovery_scope'
    ) as actions_present, core.readable and not exists (
        select from typed_columns required
        join pg_catalog.pg_class relation on relation.relname=required.table_name
        join pg_catalog.pg_namespace schema on schema.oid=relation.relnamespace
        join pg_catalog.pg_attribute attribute
          on attribute.attrelid=relation.oid and attribute.attname=required.column_name and not attribute.attisdropped
        where required.table_name=core.table_name
          and schema.nspname=case
              when required.table_name in ('stock','trade_calendar') then 'ref'
              when required.table_name='stock_suspension_history' then 'fact' else 'audit' end
          and attribute.atttypid<>required.column_type::regtype
    ) as readable
    from core
"""
_HALT_COLUMNS = {"market", "code", "status", "suspend_start_date", "suspend_end_date"}


@dataclass(frozen=True)
class _ConceptDatedEvidence:
    stock_readable: bool
    actions_readable: bool
    finance_readable: bool


def _concept_dated_evidence(trade_date: str, start_date: str, end_date: str, *, finance: bool) -> _ConceptDatedEvidence:
    may_read_finance = finance and (
        (not trade_date or date.fromisoformat(trade_date) == FORMAL_FINANCE_DAY)
        and (not start_date or date.fromisoformat(start_date) <= FORMAL_FINANCE_DAY)
        and (not end_date or date.fromisoformat(end_date) >= FORMAL_FINANCE_DAY)
    )
    availability = query_dataframe(
        _CONCEPT_EVIDENCE_SQL, (may_read_finance, "stock_suspension_history", may_read_finance, list(_PROOF_COLUMNS)),
    )
    columns = _available_columns(availability)
    actions = _reviewed_actions_available(columns)
    stock_readable = (
        not availability.empty and actions is not None
        and (actions or not bool(availability.iloc[0]["actions_present"]))
        and _HALT_COLUMNS <= columns.get("stock_suspension_history", frozenset())
    )
    finance_readable = (
        stock_readable and may_read_finance and bool(availability.iloc[0]["proof_functions_available"])
        and all(required <= columns.get(name, frozenset()) for name, required in _PROOF_COLUMNS.items())
    )
    return _ConceptDatedEvidence(stock_readable, bool(actions) and stock_readable, finance_readable)


def _reviewed_stock_actions_ctes(evidence: _ConceptDatedEvidence) -> str:
    conflicts = "select trade_date from invalid_stock_review_days" if evidence.actions_readable else (
        "select null::date as trade_date where false"
    )
    return f"""
        candidate_stock_days as materialized (select distinct trade_date from scoped),
        {reviewed_stock_actions_sql(evidence.actions_readable)},
        reviewed_receipt_conflicts as ({conflicts})
    """


def _market_open_sql(day: str) -> str:
    return f"""(
        select count(*)=1 and bool_and(cal.is_open is true)
        from ref.trade_calendar cal where cal.exchange='SHSE' and cal.trade_date={day}
    )"""


def _unrestricted_relations_sql(relations: tuple[tuple[str, str], ...]) -> str:
    required = ", ".join(f"('{schema}','{relation}')" for schema, relation in relations)
    return f"""
        not exists (
            select from (values {required}) required(schema_name, relation_name)
            where not exists (
                select from pg_catalog.pg_class relation
                join pg_catalog.pg_namespace schema on schema.oid=relation.relnamespace
                where (schema.nspname,relation.relname)=(required.schema_name,required.relation_name)
                  and relation.relkind in ('r','p')
                  and pg_catalog.has_schema_privilege(schema.oid,'USAGE')
                  and pg_catalog.has_table_privilege(relation.oid,'SELECT')
                  and not pg_catalog.row_security_active(relation.oid)
            )
        )
    """


def _live_stock_evidence_sql(evidence: _ConceptDatedEvidence) -> str:
    required = (("ref", "stock"), ("ref", "trade_calendar"), ("fact", "stock_suspension_history"))
    if evidence.actions_readable:
        return _unrestricted_relations_sql((*required, ("audit", "stock_daily_recovery_scope")))
    return f"""{_unrestricted_relations_sql(required)} and not exists (
        select from pg_catalog.pg_class relation
        join pg_catalog.pg_namespace schema on schema.oid=relation.relnamespace
        where schema.nspname='audit' and relation.relname='stock_daily_recovery_scope'
    )"""


def _dated_identity_join(evidence: _ConceptDatedEvidence, market: str, code: str, day: str) -> str:
    if not evidence.stock_readable:
        return "cross join lateral (select 'unknown'::text as state) dated_identity"
    return f"""
        cross join lateral (
            select case
                when not (
                    {_live_stock_evidence_sql(evidence)}
                    and {_market_open_sql("candidate.trade_date")}
                ) or exists (
                    select from invalid_stock_review_actions conflict
                    where conflict.trade_date=candidate.trade_date and (conflict.code=candidate.code or conflict.code is null)
                ) then 'unknown'
                when {dated_stock_day_condition("candidate")} then 'active'
                when exists (
                    select from reviewed_stock_actions review
                    where (review.trade_date,review.market,review.code)=(candidate.trade_date,candidate.market,candidate.code)
                      and review.action='delisted'
                ) or (
                    select count(*)=1 and bool_and(
                        stock.market=candidate.market and stock.identity_status='authoritative'
                        and pg_catalog.isfinite(stock.listed_date)
                        and (stock.listed_date>candidate.trade_date or stock.delisted_date<=candidate.trade_date)
                    )
                    from ref.stock stock
                    where stock.code=candidate.code and (
                        stock.market=candidate.market or (
                            (stock.listed_date is null or stock.listed_date<=candidate.trade_date)
                            and (stock.delisted_date is null or stock.delisted_date>candidate.trade_date)
                        )
                    )
                ) then 'inactive'
                else 'unknown' end as state
            from (select {market} as market,{code} as code,{day} as trade_date) candidate
        ) dated_identity
    """


def _native_bar_scope_unavailable_sql(alias: str, evidence: _ConceptDatedEvidence) -> str:
    trade_day = f"{alias}.trade_date"
    return f"""
        exists (
            select from ref.concept_stock_membership member
            {_dated_identity_join(evidence, "member.stock_market", "member.stock_code", trade_day)}
            where member.concept_id = {alias}.concept_id
              and member.valid_from <= {trade_day}
              and (member.valid_to is null or member.valid_to >= {trade_day})
              and (not ({_ordinary_membership_sql('member')}) or dated_identity.state<>'active')
        )
    """


def _catalog_market_scope(alias: str) -> str:
    return (
        f"upper(btrim(coalesce({alias}.market, ''))) "
        "not in ('BJ', 'BSE', 'BJSE', 'XBEI', 'BEIJING', '北交所', '北京证券交易所')"
    )


def _concept_market_scope(concept_id: str) -> str:
    return (
        "not exists (select 1 from ref.concept market_catalog "
        f"where market_catalog.concept_id = {concept_id} and not ({_catalog_market_scope('market_catalog')}))"
    )


def _membership_exists(
    concept_id: str, trade_day: str = "", *, outside: bool = False,
    scope: Callable[[str], str] = _stock_membership_scope,
) -> str:
    date_scope = (
        f"and effective_membership.valid_from <= {trade_day} "
        f"and (effective_membership.valid_to is null or effective_membership.valid_to >= {trade_day})"
        if trade_day else ""
    )
    condition = scope("effective_membership")
    return (
        "exists (select 1 from ref.concept_stock_membership effective_membership "
        f"where effective_membership.concept_id = {concept_id} "
        f"and {'not ' if outside else ''}{condition} {date_scope})"
    )


def _observed_concept_scope(
    concept_id: str, trade_day: str = "", *, require_in_scope: bool = False,
    scope: Callable[[str], str] = _stock_membership_scope,
) -> str:
    inside = _membership_exists(concept_id, trade_day, scope=scope)
    if require_in_scope:
        return inside
    outside = _membership_exists(concept_id, trade_day, outside=True, scope=scope)
    return f"({inside} or not {outside})"


def _daily_concept_scope(
    alias: str, pit_mode: PITMode, *, scope: Callable[[str], str] = _stock_membership_scope,
) -> str:
    concept_id = f"{alias}.concept_id"
    effective_date = _uses_effective_date(pit_mode)
    conditions = [
        _concept_market_scope(concept_id),
        _observed_concept_scope(concept_id, f"{alias}.trade_date", require_in_scope=effective_date, scope=scope),
    ]
    if not effective_date:
        conditions.append(_observed_concept_scope(concept_id, scope=scope))
    return " and ".join(conditions)


def _uses_effective_date(pit_mode: PITMode) -> bool:
    """Keep the former spelling readable while publishing one canonical contract."""
    return pit_mode in {"effective-date", "approx-historical"}


def _effective_date_issue(pit_mode: PITMode) -> str:
    return EFFECTIVE_DATE_ISSUE if pit_mode == "effective-date" else APPROX_HISTORICAL_ISSUE


def _plain(value: Any) -> Any:
    if value is None or value is pd.NA:
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _records(frame: pd.DataFrame) -> list[dict[str, Any]]:
    return [{str(key): _plain(value) for key, value in row.items()} for row in frame.to_dict("records")]


def _validate_date_range(trade_date: str = "", start_date: str = "", end_date: str = "") -> None:
    try:
        for value in (trade_date, start_date, end_date):
            if value:
                date.fromisoformat(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "CONCEPT_RESEARCH_DATE_INVALID", "message": "dates must use YYYY-MM-DD"},
        ) from exc
    if start_date and end_date and start_date > end_date:
        raise HTTPException(
            status_code=400,
            detail={"code": "CONCEPT_RESEARCH_DATE_RANGE_INVALID", "message": "start_date must not be after end_date"},
        )


def _lineage(source_names: set[str], effective_date: bool = True) -> list[ConceptLineageItem]:
    return [
        ConceptLineageItem(
            **item,
            approximate=effective_date,
            membership_basis="effective-date" if effective_date else "knowledge-time",
            pit_quality="effective_date_approximation" if effective_date else "strict_knowledge_time",
        )
        for item in current_market_data_lineage()
        if str(item["source"]) in source_names
    ]


def _meta(
    *,
    version: str,
    rows: int,
    total_rows: int | None = None,
    issues: list[str] | None = None,
    unavailable: bool = False,
    sources: set[str],
    source_semantics: dict[str, str] | None = None,
    pit_mode: PITMode = "strict",
) -> ConceptResearchMeta:
    actual_issues = issues or []
    effective_date = _uses_effective_date(pit_mode)
    non_blocking_issue = _effective_date_issue(pit_mode) if effective_date else ""
    blocking_issues = [issue for issue in actual_issues if issue != non_blocking_issue]
    complete = not blocking_issues and not unavailable
    capability = "available" if complete else ("unavailable" if unavailable else "incomplete")
    lineage = _lineage(sources, effective_date)
    require_market_data_version(version)
    semantics = dict(source_semantics or {})
    if effective_date:
        semantics["membership_basis"] = EFFECTIVE_DATE_SEMANTICS
        if pit_mode == "approx-historical":
            semantics["membership_pit"] = "APPROXIMATE: " + EFFECTIVE_DATE_SEMANTICS
    return ConceptResearchMeta(
        data_version=version,
        pit_mode=pit_mode,
        approximate=pit_mode == "approx-historical",
        research_profile=(
            "damxj-effective-date-v1" if pit_mode == "effective-date"
            else "damxj-approx-historical-v1" if pit_mode == "approx-historical"
            else "research-v1"
        ),
        complete=complete,
        capability=capability,
        total_rows=rows if total_rows is None else total_rows,
        returned_rows=rows,
        issues=actual_issues,
        lineage=lineage,
        source_semantics=semantics,
    )


def _validate_after_read(data_version: str) -> None:
    require_market_data_version(data_version)


def _snapshot_catalog_rows(concept_ids: list[str], trade_date: str) -> int | None:
    """Return the required research catalog size for an unfiltered daily snapshot.

    A snapshot endpoint has no concept selector.  Returning only the fact rows
    that happen to exist would otherwise make missing concepts invisible to a
    consumer which first read the same catalog.  Keep filtered queries and
    range queries on their existing, explicit-key semantics.
    """
    if concept_ids or not trade_date:
        return None
    frame = query_dataframe(
        f"""
        with target as (select %s::date as trade_date)
        select count(*) as catalog_rows
        from ref.concept catalog cross join target
        where catalog.concept_id <> '000000'
          and {_catalog_market_scope('catalog')}
          and {_observed_concept_scope('catalog.concept_id', scope=_candidate_membership_sql)}
          and {_observed_concept_scope('catalog.concept_id', 'target.trade_date', scope=_candidate_membership_sql)}
        """,
        (trade_date,),
    )
    return int(frame.iloc[0]["catalog_rows"]) if not frame.empty else 0


def _snapshot_effective_membership_rows(concept_ids: list[str], trade_date: str) -> int | None:
    if concept_ids or not trade_date:
        return None
    frame = query_dataframe(
        f"""
        select count(distinct membership.concept_id) as expected_rows
        from ref.concept_stock_membership membership
        where membership.valid_from <= %s::date
          and (membership.valid_to is null or membership.valid_to >= %s::date)
          and {_candidate_membership_sql('membership')}
          and {_concept_market_scope('membership.concept_id')}
        """,
        (trade_date, trade_date),
    )
    return int(frame.iloc[0]["expected_rows"]) if not frame.empty else 0


def _pit_columns_available() -> bool:
    frame = query_dataframe(_MEMBERSHIP_PIT_COLUMNS_QUERY)
    return set(frame.get("column_name", pd.Series(dtype=str)).astype(str)) == {"knowledge_time", "knowledge_time_status"}


def _pit_quality_issues(columns_available: bool, unknown_count: int, not_visible_count: int, pit_mode: PITMode) -> list[str]:
    if _uses_effective_date(pit_mode):
        return [_effective_date_issue(pit_mode)]
    if not columns_available:
        return ["CONCEPT_MEMBERSHIP_KNOWLEDGE_TIME_SCHEMA_UNAVAILABLE"]
    issues = []
    if unknown_count:
        issues.append(f"CONCEPT_MEMBERSHIP_KNOWLEDGE_TIME_UNKNOWN:{unknown_count}")
    if not_visible_count:
        issues.append(f"CONCEPT_MEMBERSHIP_NOT_YET_VISIBLE:{not_visible_count}")
    return issues


def get_catalog_research(category: str, market: str, status: str, limit: int, offset: int, data_version: str) -> ConceptCatalogEnvelope:
    version = require_market_data_version(data_version)
    clauses = ["concept_id <> '000000'", _catalog_market_scope("concept"), _observed_concept_scope("concept.concept_id")]
    params: list[object] = []
    for column, value in (("concept_type", category), ("market", market), ("status", status)):
        if value:
            clauses.append(f"{column} = %s")
            params.append(value)
    count_frame = query_dataframe(f"select count(*) as total_rows from ref.concept concept where {' and '.join(clauses)}", tuple(params))
    frame = query_dataframe(
        f"""
        select concept_id, coalesce(concept_type, '') as concept_type, coalesce(name, '') as name,
               coalesce(market, '') as market, coalesce(status, '') as status
        from ref.concept concept
        where {' and '.join(clauses)}
        order by concept_id
        limit %s offset %s
        """,
        tuple(params + [limit, offset]),
    )
    rows = _records(frame)
    _validate_after_read(version)
    total = int(count_frame.iloc[0]["total_rows"]) if not count_frame.empty else 0
    issues = [] if total > 0 else ["CONCEPT_CATALOG_EMPTY"]
    return ConceptCatalogEnvelope(
        items=[ConceptCatalogResearchItem(**row) for row in rows],
        meta=_meta(version=version, rows=len(rows), total_rows=total, issues=issues, sources={"ref.concept", "ref.concept_stock_membership"}),
    )


def get_daily_bars_research(
    concept_ids: list[str],
    trade_date: str,
    start_date: str,
    end_date: str,
    limit: int,
    offset: int,
    include_stats: bool,
    data_version: str,
    pit_mode: PITMode = "strict",
) -> ConceptDailyBarsEnvelope:
    _validate_date_range(trade_date, start_date, end_date)
    version = require_market_data_version(data_version)
    clauses = [_daily_concept_scope("daily", pit_mode, scope=_candidate_membership_sql)]
    params: list[object] = []
    if concept_ids:
        clauses.append("daily.concept_id = any(%s)")
        params.append(concept_ids)
    if trade_date:
        clauses.append("daily.trade_date = %s::date")
        params.append(trade_date)
    if start_date:
        clauses.append("daily.trade_date >= %s::date")
        params.append(start_date)
    if end_date:
        clauses.append("daily.trade_date <= %s::date")
        params.append(end_date)
    where_sql = f"where {' and '.join(clauses)}"
    evidence = _concept_dated_evidence(trade_date, start_date, end_date, finance=False)
    scope_sql = f"""
        with scoped as (
            select daily.* from fact.concept_daily_1d daily {where_sql}
        ), {_reviewed_stock_actions_ctes(evidence)}
    """
    outside_scope = _native_bar_scope_unavailable_sql("daily", evidence)
    count_frame = query_dataframe(
        f"""
        {scope_sql}
        select count(*) as total_rows,
               count(*) filter (where open is null or high is null or low is null or close is null) as missing_ohlc,
               count(*) filter (where {outside_scope}) as outside_scope_bars
        from scoped daily
        """,
        tuple(params),
    )
    quote_fields = ", ".join(
        f"case when not scoped.outside_scope then scoped.{field} end as {field}"
        for field in ("open", "high", "low", "close", "volume", "amount")
    )
    frame = query_dataframe(
        f"""
        {scope_sql}, page as materialized (
            select daily.*, {outside_scope} as outside_scope
            from scoped daily
            order by daily.concept_id, daily.trade_date
            limit %s offset %s
        )
        select scoped.concept_id, coalesce(concept.name, '') as concept_name,
               scoped.trade_date::text as trade_date, {quote_fields}
        from page scoped
        left join ref.concept concept on concept.concept_id = scoped.concept_id
        order by scoped.concept_id, scoped.trade_date
        """,
        tuple(params + [limit, offset]),
    )
    rows = _records(frame)
    _validate_after_read(version)
    total = int(count_frame.iloc[0]["total_rows"]) if not count_frame.empty else 0
    missing_ohlc = int(count_frame.iloc[0]["missing_ohlc"]) if not count_frame.empty else 0
    outside_scope_bars = int(count_frame.iloc[0].get("outside_scope_bars", 0)) if not count_frame.empty else 0
    catalog_rows = _snapshot_catalog_rows(concept_ids, trade_date) if pit_mode == "strict" else None
    effective_rows = _snapshot_effective_membership_rows(concept_ids, trade_date) if _uses_effective_date(pit_mode) else None
    issues: list[str] = []
    if total == 0:
        issues.append("CONCEPT_DAILY_BARS_EMPTY")
    if missing_ohlc:
        issues.append(f"CONCEPT_DAILY_OHLC_UNAVAILABLE:{missing_ohlc}")
    if outside_scope_bars:
        issues.append(f"{OUTSIDE_SCOPE_BARS}:{outside_scope_bars}")
    if catalog_rows is not None and total != catalog_rows:
        issues.append(f"CONCEPT_DAILY_CATALOG_COVERAGE_INCOMPLETE:{total}/{catalog_rows}")
    if effective_rows is not None and total != effective_rows:
        issues.append(f"CONCEPT_DAILY_EFFECTIVE_MEMBERSHIP_COVERAGE_INCOMPLETE:{total}/{effective_rows}")
    if len(rows) != total:
        issues.append(f"CONCEPT_DAILY_BARS_TRUNCATED:{len(rows)}/{total}")
    if _uses_effective_date(pit_mode):
        issues.append(_effective_date_issue(pit_mode))
    result = ConceptDailyBarsEnvelope(
        items=[ConceptDailyBarResearchItem(**row) for row in rows],
        meta=_meta(
            version=version,
            rows=len(rows),
            total_rows=total,
            issues=issues,
            unavailable=bool(missing_ohlc or outside_scope_bars)
            or (catalog_rows is not None and total != catalog_rows)
            or (effective_rows is not None and total != effective_rows),
            sources={"fact.concept_daily_1d", "ref.concept", "ref.concept_stock_membership"},
            source_semantics={
                "ohlc": "stored fact values only; pct_chg is never used to synthesize OHLC",
                "market_scope": "native concept bars are withheld for non-ordinary or unresolved members",
                **({"concept_universe": "valid_from <= trade_date and (valid_to is null or trade_date <= valid_to)"} if _uses_effective_date(pit_mode) else {}),
            },
            pit_mode=pit_mode,
        ),
    )
    if include_stats:
        stats = get_daily_stats_research(concept_ids, trade_date, start_date, end_date, limit, offset, data_version, pit_mode)
        result.daily_stats = stats.items
        result.daily_stats_meta = stats.meta
    return result


def _membership_rows(
    *, concept_id: str, trade_date: str, start_date: str, end_date: str, limit: int, offset: int, pit_mode: PITMode
) -> tuple[list[dict[str, Any]], int, bool, dict[str, int]]:
    pit_columns = _pit_columns_available()
    knowledge_time = "membership.knowledge_time::text" if pit_columns else "null::text"
    knowledge_status = "coalesce(membership.knowledge_time_status, 'unknown')" if pit_columns else "'unavailable'"
    clauses = [
        "membership.concept_id = %s",
        _stock_membership_scope("membership"),
        _concept_market_scope("membership.concept_id"),
    ]
    params: list[object] = [concept_id]
    if trade_date:
        clauses.extend(["membership.valid_from <= %s::date", "(membership.valid_to is null or membership.valid_to >= %s::date)"])
        params.extend([trade_date, trade_date])
    if start_date:
        clauses.append("(membership.valid_to is null or membership.valid_to >= %s::date)")
        params.append(start_date)
    if end_date:
        clauses.append("membership.valid_from <= %s::date")
        params.append(end_date)
    where_sql = " and ".join(clauses)
    if _uses_effective_date(pit_mode):
        unknown_expression = "false"
        not_visible_expression = "false"
    elif pit_columns:
        unknown_expression = "knowledge_time is null or knowledge_time_status <> 'known'"
        not_visible_expression = (
            "knowledge_time_status = 'known' and knowledge_time is not null "
            "and knowledge_time >= ((%s::date + interval '1 day') at time zone 'Asia/Shanghai')"
            if trade_date
            else "false"
        )
    else:
        unknown_expression = "true"
        not_visible_expression = "false"
    count_params = ([trade_date] if pit_columns and trade_date and pit_mode == "strict" else []) + list(params)
    count_frame = query_dataframe(
        f"""
        select count(*) as total_rows,
               count(*) filter (where {unknown_expression}) as unknown_count,
               count(*) filter (where {not_visible_expression}) as not_visible_count
        from ref.concept_stock_membership membership
        where {where_sql}
        """,
        tuple(count_params),
    )
    frame = query_dataframe(
        f"""
        select membership.concept_id, membership.stock_code as code, coalesce(stock.name, '') as name,
               membership.valid_from::text as valid_from, membership.valid_to::text as valid_to,
               {knowledge_time} as knowledge_time, {knowledge_status} as knowledge_time_status
        from ref.concept_stock_membership membership
        left join ref.stock stock on stock.market = membership.stock_market and stock.code = membership.stock_code
        where {where_sql}
        order by membership.concept_id, membership.stock_code, membership.valid_from
        limit %s offset %s
        """,
        tuple(params + [limit, offset]),
    )
    total = int(count_frame.iloc[0]["total_rows"]) if not count_frame.empty else 0
    quality = {
        "unknown_count": int(count_frame.iloc[0]["unknown_count"]) if not count_frame.empty else 0,
        "not_visible_count": int(count_frame.iloc[0]["not_visible_count"]) if not count_frame.empty else 0,
    }
    return _records(frame), total, pit_columns, quality


def get_members_research(
    concept_id: str, trade_date: str, limit: int, offset: int, data_version: str, pit_mode: PITMode = "strict"
) -> ConceptMembershipEnvelope:
    _validate_date_range(trade_date)
    version = require_market_data_version(data_version)
    rows, total, pit_columns, quality = _membership_rows(
        concept_id=concept_id, trade_date=trade_date, start_date="", end_date="", limit=limit, offset=offset, pit_mode=pit_mode
    )
    _validate_after_read(version)
    issues = _pit_quality_issues(pit_columns, quality["unknown_count"], quality["not_visible_count"], pit_mode)
    if total == 0:
        issues.append("CONCEPT_MEMBERSHIP_EMPTY")
    if len(rows) != total:
        issues.append(f"CONCEPT_MEMBERSHIP_TRUNCATED:{len(rows)}/{total}")
    return ConceptMembershipEnvelope(
        items=[ConceptMembershipResearchItem(**row) for row in rows],
        meta=_meta(
            version=version,
            rows=len(rows),
            total_rows=total,
            issues=issues,
            unavailable=bool(_pit_quality_issues(pit_columns, quality["unknown_count"], quality["not_visible_count"], "strict")) and pit_mode == "strict",
            sources={"ref.concept_stock_membership", "ref.stock", "schema.ref.concept_stock_membership.pit"},
            source_semantics={"knowledge_time": "never inferred from effective_date or updated_at"},
            pit_mode=pit_mode,
        ),
    )


def get_member_history_research(
    concept_id: str, start_date: str, end_date: str, limit: int, offset: int, data_version: str, pit_mode: PITMode = "strict"
) -> ConceptMemberHistoryEnvelope:
    _validate_date_range("", start_date, end_date)
    version = require_market_data_version(data_version)
    rows, total_intervals, pit_columns, quality = _membership_rows(
        concept_id=concept_id, trade_date="", start_date=start_date, end_date=end_date, limit=limit, offset=offset, pit_mode=pit_mode
    )
    events: list[ConceptMemberHistoryResearchItem] = []
    for row in rows:
        events.append(
            ConceptMemberHistoryResearchItem(
                **row, effective_date=row["valid_from"], action="in", action_timing="start_of_day"
            )
        )
        if row.get("valid_to"):
            events.append(
                ConceptMemberHistoryResearchItem(
                    **row, effective_date=row["valid_to"], action="out", action_timing="end_of_day"
                )
            )
    events.sort(key=lambda item: (item.effective_date, item.code, item.action))
    _validate_after_read(version)
    issues = _pit_quality_issues(pit_columns, quality["unknown_count"], quality["not_visible_count"], pit_mode)
    if total_intervals == 0:
        issues.append("CONCEPT_MEMBERSHIP_HISTORY_EMPTY")
    if len(rows) != total_intervals:
        issues.append(f"CONCEPT_MEMBERSHIP_HISTORY_TRUNCATED:{len(rows)}/{total_intervals}")
    return ConceptMemberHistoryEnvelope(
        items=events,
        meta=_meta(
            version=version,
            rows=len(events),
            total_rows=total_intervals,
            issues=issues,
            unavailable=bool(_pit_quality_issues(pit_columns, quality["unknown_count"], quality["not_visible_count"], "strict")) and pit_mode == "strict",
            sources={"ref.concept_stock_membership", "ref.stock", "schema.ref.concept_stock_membership.pit"},
            source_semantics={
                "effective_date": "valid_from emits start_of_day in; stored inclusive valid_to emits end_of_day out",
                "knowledge_time": "never inferred from effective_date or updated_at",
            },
            pit_mode=pit_mode,
        ),
    )


def _research_range_clauses(concept_id: str | list[str], trade_date: str, start_date: str, end_date: str) -> tuple[list[str], list[object]]:
    clauses: list[str] = []
    params: list[object] = []
    if isinstance(concept_id, list) and concept_id:
        clauses.append("spine.concept_id = any(%s)")
        params.append(concept_id)
    elif concept_id:
        clauses.append("spine.concept_id = %s")
        params.append(concept_id)
    if trade_date:
        clauses.append("spine.trade_date = %s::date")
        params.append(trade_date)
    if start_date:
        clauses.append("spine.trade_date >= %s::date")
        params.append(start_date)
    if end_date:
        clauses.append("spine.trade_date <= %s::date")
        params.append(end_date)
    return clauses, params


def _finance_membership_join(pit_mode: PITMode, pit_columns: bool) -> str:
    pit_visible = "true" if _uses_effective_date(pit_mode) else """
        member.knowledge_time_status = 'known'
        and member.knowledge_time < ((scoped.trade_date + interval '1 day') at time zone 'Asia/Shanghai')
    """ if pit_columns else "false"
    return f"""
        left join lateral (
            select member.stock_market, member.stock_code,
                   {_ordinary_membership_sql('member')} as ordinary,
                   coalesce(bool_or({pit_visible}), false) as pit_visible
            from ref.concept_stock_membership member
            where member.concept_id = scoped.concept_id
              and member.valid_from <= scoped.trade_date
              and (member.valid_to is null or member.valid_to >= scoped.trade_date)
              and {_candidate_membership_sql('member')}
            group by member.stock_market, member.stock_code
        ) membership on true
    """


_FINANCE_MEMBERSHIP_FIELDS = """
    membership.pit_visible,
    membership.ordinary and dated_identity.state='active' as stock_eligible,
    membership.ordinary is false or (membership.ordinary is true and dated_identity.state='unknown') as identity_unresolved,
    suspension.confirmed as is_suspended,
    (halt.code is not null or stock_daily.is_suspended is true) and not suspension.confirmed as suspension_unresolved
"""


def _finance_dated_joins(evidence: _ConceptDatedEvidence) -> str:
    identity = _dated_identity_join(evidence, "membership.stock_market", "membership.stock_code", "scoped.trade_date")
    return f"""
        {identity}
        left join coverage_halts halt
          on (halt.market,halt.code,halt.trade_date)=(membership.stock_market,membership.stock_code,scoped.trade_date)
        cross join lateral (
            select halt.code is not null
              and coalesce(stock_daily.volume,0)=0 and coalesce(stock_daily.amount,0)=0 as confirmed
        ) suspension
    """


def _finance_review_sql(evidence: _ConceptDatedEvidence) -> str:
    # Check both the installed constraint expression and live receipt in the fact statement.
    readable = "false"
    if evidence.finance_readable:
        relations = tuple(
            ("audit" if table.startswith("stock_daily_financial_") or table == "stock_daily_recovery_scope" else "fact", table)
            for table in _PROOF_COLUMNS
        )
        readable = f"case when {_unrestricted_relations_sql(relations)} then {_FORMAL_FINANCE_READABLE_SQL} else false end"
    return f"""finance_review as materialized (
        select coalesce({readable}, false) as readable
        where exists (select from scoped where trade_date = date '{FORMAL_FINANCE_DAY}')
    )"""


def _finance_fact_allowed(day: str) -> str:
    return f"({day} <> date '{FORMAL_FINANCE_DAY}' or (select readable from finance_review) is true)"


def _finance_page_result(frame: pd.DataFrame) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if frame.empty:
        return [], {}
    summary_columns = [column for column in frame.columns if column.startswith("summary_")]
    # Keep the read model tolerant of isolated query doubles and older
    # database views that omit the aggregate CTE. The production query uses
    # ``summary_*`` aliases, while a page-only result can derive basic counts.
    derived_summary: dict[str, Any] = {}
    if not summary_columns:
        # A page-only result still has enough row-level facts to preserve the
        # envelope contract when an older view or a test double omits the
        # aggregate CTE.  Production queries take the explicit summary path.
        if "concept_id" in frame.columns:
            page_rows = frame.loc[frame["concept_id"].notna()]
            derived_summary = {
                "total_rows": len(page_rows),
                "unknown_knowledge_count": (
                    int(pd.to_numeric(page_rows["unknown_knowledge_count"], errors="coerce").fillna(0).sum())
                    if "unknown_knowledge_count" in page_rows else 0
                ),
                "no_visible_member_count": int(
                    ((pd.to_numeric(page_rows["member_count"], errors="coerce").fillna(0) <= 0)
                     if "member_count" in page_rows else
                     (pd.to_numeric(page_rows["visible_member_count"], errors="coerce").fillna(0) <= 0)
                     if "visible_member_count" in page_rows else pd.Series(False, index=page_rows.index)).sum()
                ),
            }
    summary = {
        column.removeprefix("summary_"): _plain(frame.iloc[0][column]) for column in summary_columns
    }
    summary.update(derived_summary)
    # The summary survives an empty or out-of-range page as one row with no concept.
    page = frame.loc[frame["concept_id"].notna()].drop(columns=summary_columns)
    return _records(page), summary


def get_daily_stats_research(
    concept_id: str | list[str], trade_date: str, start_date: str, end_date: str, limit: int, offset: int, data_version: str,
    pit_mode: PITMode = "strict",
) -> ConceptDailyStatsEnvelope:
    _validate_date_range(trade_date, start_date, end_date)
    version = require_market_data_version(data_version)
    pit_columns = _pit_columns_available()
    evidence = _concept_dated_evidence(trade_date, start_date, end_date, finance=True)
    clauses, params = _research_range_clauses(concept_id, trade_date, start_date, end_date)
    where_sql = f"where {' and '.join(clauses)}" if clauses else ""
    outside_scope = _membership_exists(
        "concept_daily.concept_id", "concept_daily.trade_date", outside=True, scope=_ordinary_membership_sql,
    )
    frame = query_dataframe(
        f"""
        with spine as (
            select concept_daily.concept_id, concept_daily.trade_date,
                   case when not ({outside_scope}) then concept_daily.amount end as turnover_amount,
                   {outside_scope} as outside_scope
            from fact.concept_daily_1d concept_daily
            where {_daily_concept_scope('concept_daily', pit_mode, scope=_candidate_membership_sql)}
        ), scoped as (
            select * from spine {where_sql}
        ), {_finance_review_sql(evidence)}, {_reviewed_stock_actions_ctes(evidence)},
        {_independent_halts_cte(evidence.stock_readable)}, member_facts as (
            select scoped.concept_id, scoped.trade_date, scoped.turnover_amount, scoped.outside_scope,
                   membership.stock_code, {_FINANCE_MEMBERSHIP_FIELDS},
                   stock_daily.close, price_band.upper_limit, price_band.lower_limit, price_band.price_band_status,
                   money_flow.net_inflow
            from scoped
            {_finance_membership_join(pit_mode, pit_columns)}
            left join fact.stock_daily_1d stock_daily
              on membership.ordinary and stock_daily.market = membership.stock_market and stock_daily.code = membership.stock_code
             and stock_daily.trade_date = scoped.trade_date
            {_finance_dated_joins(evidence)}
            left join fact.stock_price_band_daily price_band
              on membership.ordinary and price_band.market = membership.stock_market and price_band.code = membership.stock_code
             and price_band.trade_date = scoped.trade_date
            left join fact.stock_money_flow_daily money_flow
              on membership.ordinary and money_flow.market = membership.stock_market and money_flow.code = membership.stock_code
             and money_flow.trade_date = scoped.trade_date
             and {_finance_fact_allowed('scoped.trade_date')}
        ), aggregated as materialized (
            select concept_id, trade_date,
                   case when not bool_or(identity_unresolved or (stock_code is not null and not stock_eligible))
                        then max(turnover_amount) end as turnover_amount,
                   bool_or(outside_scope or identity_unresolved or (stock_code is not null and not stock_eligible)) as outside_scope,
                   count(*) filter (where identity_unresolved) as unresolved_identity_count,
                   count(*) filter (where pit_visible and stock_eligible and suspension_unresolved) as unresolved_suspension_count,
                   count(stock_code) filter (where pit_visible and stock_eligible)::int as member_count,
                   count(*) filter (
                       where pit_visible and stock_eligible and not is_suspended and not suspension_unresolved
                         and close is not null and upper_limit is not null
                         and abs(close - upper_limit) <= 0.001
                   )::int as limit_up_count,
                   sum(net_inflow) filter (
                       where pit_visible and stock_eligible and not is_suspended and not suspension_unresolved
                   ) as main_net_inflow_amount,
                    count(*) filter (
                        where stock_code is not null and pit_visible and stock_eligible
                          and not coalesce(
                              price_band_status = 'no_price_limit'
                              or (upper_limit is not null and lower_limit is not null)
                          , false)
                    )::int as missing_price_band_count,
                   count(*) filter (
                       where stock_code is not null and pit_visible and stock_eligible
                         and not is_suspended and (net_inflow is null or suspension_unresolved)
                   )::int as missing_money_flow_count,
                   count(*) filter (
                       where stock_code is not null and stock_eligible and not pit_visible
                   )::int as unknown_knowledge_count
            from member_facts
            group by concept_id, trade_date
        ), summary as (
            select count(*) as summary_total_rows,
                   count(*) filter (where outside_scope) as summary_outside_scope_bars,
                   coalesce(sum(unresolved_identity_count), 0)::bigint as summary_unresolved_identity_count,
                   coalesce(sum(unresolved_suspension_count), 0)::bigint as summary_unresolved_suspension_count,
                   (select count(*) from reviewed_receipt_conflicts) as summary_review_conflict_count,
                   coalesce(sum(missing_price_band_count), 0)::bigint as summary_missing_price_band_count,
                   coalesce(sum(missing_money_flow_count), 0)::bigint as summary_missing_money_flow_count,
                   coalesce(sum(unknown_knowledge_count), 0)::bigint as summary_unknown_knowledge_count,
                   count(*) filter (where member_count = 0)::bigint as summary_no_visible_member_count,
                   coalesce((select not readable from finance_review), false) as summary_finance_review_missing
            from aggregated
        ), page as (
            select concept_id, trade_date::text as trade_date, member_count, limit_up_count,
                   main_net_inflow_amount, turnover_amount, missing_price_band_count, missing_money_flow_count,
                   unknown_knowledge_count
            from aggregated
            order by concept_id, trade_date
            limit %s offset %s
        )
        select summary.*, page.*
        from summary left join page on true
        order by page.concept_id, page.trade_date
        """,
        tuple(params + [limit, offset]),
    )
    rows, summary = _finance_page_result(frame)
    _validate_after_read(version)
    total = int(summary.get("total_rows", 0))
    issues: list[str] = []
    if total == 0:
        issues.append("CONCEPT_DAILY_STATS_EMPTY")
    missing_price = int(summary.get("missing_price_band_count", 0))
    missing_flow = int(summary.get("missing_money_flow_count", 0))
    unknown_knowledge = int(summary.get("unknown_knowledge_count", 0))
    no_visible_members = int(summary.get("no_visible_member_count", 0))
    if missing_price:
        issues.append(f"CONCEPT_DAILY_STATS_PRICE_BAND_INCOMPLETE:{missing_price}")
    if missing_flow:
        issues.append(f"CONCEPT_DAILY_STATS_MONEY_FLOW_INCOMPLETE:{missing_flow}")
    if summary.get("finance_review_missing"):
        issues.append(FORMAL_FINANCE_REVIEW_UNAVAILABLE)
    outside_scope_bars = int(summary.get("outside_scope_bars", 0))
    if outside_scope_bars:
        issues.append(f"{OUTSIDE_SCOPE_BARS}:{outside_scope_bars}")
    unresolved_identity = int(summary.get("unresolved_identity_count", 0))
    if unresolved_identity:
        issues.append(f"{FINANCE_MEMBER_IDENTITY_UNRESOLVED}:{unresolved_identity}")
    review_conflict = int(summary.get("review_conflict_count", 0))
    if review_conflict:
        issues.append(f"{DATED_MEMBERSHIP_REVIEW_CONFLICT}:{review_conflict}")
    unresolved_suspension = int(summary.get("unresolved_suspension_count", 0))
    if unresolved_suspension:
        issues.append(f"{FINANCE_SUSPENSION_UNRESOLVED}:{unresolved_suspension}")
    if unknown_knowledge:
        issues.append(f"CONCEPT_MEMBERSHIP_KNOWLEDGE_TIME_UNKNOWN:{unknown_knowledge}")
    if no_visible_members:
        issues.append(f"CONCEPT_DAILY_STATS_NO_VISIBLE_MEMBERS:{no_visible_members}")
    if len(rows) != total:
        issues.append(f"CONCEPT_DAILY_STATS_TRUNCATED:{len(rows)}/{total}")
    pit_issues = [_effective_date_issue(pit_mode)] if _uses_effective_date(pit_mode) else ([] if pit_columns else ["CONCEPT_MEMBERSHIP_KNOWLEDGE_TIME_SCHEMA_UNAVAILABLE"])
    issues.extend(pit_issues)
    return ConceptDailyStatsEnvelope(
        items=[ConceptDailyStatsResearchItem(**row) for row in rows],
        meta=_meta(
            version=version,
            rows=len(rows),
            total_rows=total,
            issues=issues,
            unavailable=(bool(pit_issues) or unknown_knowledge > 0) and pit_mode == "strict",
            sources={
                "fact.concept_daily_1d",
                "ref.concept_stock_membership",
                "ref.stock",
                "schema.ref.concept_stock_membership.pit",
                "fact.stock_daily_1d",
                "fact.stock_suspension_history",
                "fact.stock_price_band_daily",
                "fact.stock_money_flow_daily",
            },
            source_semantics={
                "main_net_inflow_amount": "CNY; sum of non-suspended ordinary A-share member stock facts",
                "turnover_amount": "stored concept daily amount in CNY, withheld for non-ordinary or unresolved members",
                "limit_up_count": "member close equals stored upper_limit within 0.001; no synthetic limit price",
                "price_band_coverage": "both source-native limits, or explicit source-evidenced no_price_limit; one-sided, zero, and unknown states remain incomplete",
            },
            pit_mode=pit_mode,
        ),
    )


def get_money_flow_research(
    concept_id: str, trade_date: str, start_date: str, end_date: str, limit: int, offset: int, data_version: str,
    pit_mode: PITMode = "strict",
) -> ConceptMoneyFlowEnvelope:
    _validate_date_range(trade_date, start_date, end_date)
    version = require_market_data_version(data_version)
    pit_columns = _pit_columns_available()
    evidence = _concept_dated_evidence(trade_date, start_date, end_date, finance=True)
    clauses, params = _research_range_clauses(concept_id, trade_date, start_date, end_date)
    where_sql = f"where {' and '.join(clauses)}" if clauses else ""
    frame = query_dataframe(
        f"""
        with spine as (
            select concept_daily.concept_id, concept_daily.trade_date
            from fact.concept_daily_1d concept_daily
            where {_daily_concept_scope('concept_daily', pit_mode, scope=_candidate_membership_sql)}
        ), scoped as (
            select * from spine {where_sql}
        ), {_finance_review_sql(evidence)}, {_reviewed_stock_actions_ctes(evidence)},
        {_independent_halts_cte(evidence.stock_readable)}, member_flows as (
            select scoped.concept_id, scoped.trade_date, membership.stock_code, {_FINANCE_MEMBERSHIP_FIELDS},
                   flow.main_inflow, flow.main_outflow, flow.net_inflow
            from scoped
            {_finance_membership_join(pit_mode, pit_columns)}
            left join fact.stock_money_flow_daily flow
              on membership.ordinary and flow.market = membership.stock_market and flow.code = membership.stock_code
             and flow.trade_date = scoped.trade_date
             and {_finance_fact_allowed('scoped.trade_date')}
            left join fact.stock_daily_1d stock_daily
              on membership.ordinary and stock_daily.market = membership.stock_market and stock_daily.code = membership.stock_code
             and stock_daily.trade_date = scoped.trade_date
            {_finance_dated_joins(evidence)}
        ), aggregated as materialized (
            select concept_id, trade_date,
                   count(*) filter (where identity_unresolved) as unresolved_identity_count,
                   count(*) filter (where pit_visible and stock_eligible and suspension_unresolved) as unresolved_suspension_count,
                   sum(main_inflow) filter (
                       where pit_visible and stock_eligible and not is_suspended and not suspension_unresolved
                   ) as inflow,
                   sum(main_outflow) filter (
                       where pit_visible and stock_eligible and not is_suspended and not suspension_unresolved
                   ) as outflow,
                   sum(net_inflow) filter (
                       where pit_visible and stock_eligible and not is_suspended and not suspension_unresolved
                   ) as net_inflow,
                   count(*) filter (
                       where stock_code is not null and pit_visible and stock_eligible
                         and not is_suspended
                   )::int as visible_member_count,
                   count(*) filter (
                       where stock_code is not null and pit_visible and stock_eligible
                         and not is_suspended and (net_inflow is null or suspension_unresolved)
                   )::int as missing_flow_count,
                   count(*) filter (
                       where stock_code is not null and stock_eligible and not pit_visible
                   )::int as unknown_knowledge_count
            from member_flows
            group by concept_id, trade_date
        ), summary as (
            select count(*) as summary_total_rows,
                   coalesce(sum(missing_flow_count), 0)::bigint as summary_missing_flow_count,
                   coalesce(sum(unresolved_identity_count), 0)::bigint as summary_unresolved_identity_count,
                   coalesce(sum(unresolved_suspension_count), 0)::bigint as summary_unresolved_suspension_count,
                   (select count(*) from reviewed_receipt_conflicts) as summary_review_conflict_count,
                   coalesce(sum(unknown_knowledge_count), 0)::bigint as summary_unknown_knowledge_count,
                   count(*) filter (where visible_member_count = 0)::bigint as summary_no_visible_member_count,
                   coalesce((select not readable from finance_review), false) as summary_finance_review_missing
            from aggregated
        ), page as (
            select concept_id, trade_date::text as trade_date, 'concept' as scope, inflow, outflow, net_inflow
            from aggregated
            order by concept_id, trade_date
            limit %s offset %s
        )
        select summary.*, page.*
        from summary left join page on true
        order by page.concept_id, page.trade_date
        """,
        tuple(params + [limit, offset]),
    )
    rows, summary = _finance_page_result(frame)
    items = [ConceptMoneyFlowResearchItem(**row) for row in rows]
    _validate_after_read(version)
    total = int(summary.get("total_rows", 0))
    missing_flow = int(summary.get("missing_flow_count", 0))
    unknown_knowledge = int(summary.get("unknown_knowledge_count", 0))
    no_visible_members = int(summary.get("no_visible_member_count", 0))
    issues: list[str] = []
    if total == 0:
        issues.append("CONCEPT_MONEY_FLOW_EMPTY")
    if missing_flow:
        issues.append(f"CONCEPT_MONEY_FLOW_INCOMPLETE:{missing_flow}")
    if summary.get("finance_review_missing"):
        issues.append(FORMAL_FINANCE_REVIEW_UNAVAILABLE)
    unresolved_identity = int(summary.get("unresolved_identity_count", 0))
    if unresolved_identity:
        issues.append(f"{FINANCE_MEMBER_IDENTITY_UNRESOLVED}:{unresolved_identity}")
    review_conflict = int(summary.get("review_conflict_count", 0))
    if review_conflict:
        issues.append(f"{DATED_MEMBERSHIP_REVIEW_CONFLICT}:{review_conflict}")
    unresolved_suspension = int(summary.get("unresolved_suspension_count", 0))
    if unresolved_suspension:
        issues.append(f"{FINANCE_SUSPENSION_UNRESOLVED}:{unresolved_suspension}")
    if unknown_knowledge:
        issues.append(f"CONCEPT_MEMBERSHIP_KNOWLEDGE_TIME_UNKNOWN:{unknown_knowledge}")
    if no_visible_members:
        issues.append(f"CONCEPT_MONEY_FLOW_NO_VISIBLE_MEMBERS:{no_visible_members}")
    if len(items) != total:
        issues.append(f"CONCEPT_MONEY_FLOW_TRUNCATED:{len(items)}/{total}")
    if _uses_effective_date(pit_mode):
        issues.append(_effective_date_issue(pit_mode))
    elif not pit_columns:
        issues.append("CONCEPT_MEMBERSHIP_KNOWLEDGE_TIME_SCHEMA_UNAVAILABLE")
    return ConceptMoneyFlowEnvelope(
        items=items,
        meta=_meta(
            version=version,
            rows=len(items),
            total_rows=total,
            issues=issues,
            unavailable=(not pit_columns or unknown_knowledge > 0) and pit_mode == "strict",
            sources={
                "fact.concept_daily_1d",
                "ref.concept_stock_membership",
                "ref.stock",
                "schema.ref.concept_stock_membership.pit",
                "fact.stock_daily_1d",
                "fact.stock_suspension_history",
                "fact.stock_money_flow_daily",
            },
            source_semantics={
                "inflow": "CNY",
                "outflow": "CNY",
                "net_inflow": "CNY; sum of non-suspended ordinary A-share member stock facts",
            },
            pit_mode=pit_mode,
        ),
    )
