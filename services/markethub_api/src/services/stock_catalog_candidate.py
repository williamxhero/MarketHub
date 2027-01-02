from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

import psycopg
from psycopg.rows import dict_row
from quotemux.stock_scope import stock_market_condition, stock_in_scope

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_CODE = re.compile(r"^[0-9]{6}$")
_AUTHORITY_IDENTITY_SOURCE = {
    "tushare": "tushare_catalog",
    "exchange_official": "exchange_official_catalog",
}
_PUBLIC_FIELDS = (
    "code",
    "name",
    "exchange",
    "market",
    "list_status",
    "list_date",
    "delist_date",
    "industry",
    "listing_board",
    "area",
)

_AUTHORITATIVE_SOURCE_QUERY = f"""
select stock.identity_status, stock.identity_source, stock.market, stock.code, stock.name,
       stock.authority_provider, stock.authority_input_id, item.input_id as evidence_input_id,
       stock.industry, stock.listing_board, stock.listed_date::text as listed_date,
       stock.delisted_date::text as delisted_date, stock.area, item.list_status
from ref.stock stock
left join audit.stock_authority_input_item item
  on item.input_id = stock.authority_input_id
 and item.market = stock.market
 and item.code = stock.code
where stock.code <> '000000'
  and {stock_market_condition('stock', market_column='market', code_column='code')}
order by stock.code, stock.market
"""

_LATEST_AUTHORITY_EVIDENCE_QUERY = f"""
select reconciliation.input_id, authority_input.content_sha256, authority_input.provider,
       authority_input.source_refreshed_at, authority_input.fresh_through,
       (select case when count(*) = authority_input.candidate_count
                    then count(*) filter (where {stock_market_condition("member")})
                    else null end
          from audit.stock_authority_input_item member
         where member.input_id = authority_input.input_id) as candidate_count,
       to_jsonb(authority_input)->>'format_version' as format_version,
       to_jsonb(authority_input)->'scope' as scope,
       reconciliation.provisional_count, reconciliation.conflict_count,
       -- Reconcile the unfiltered count before excluding out-of-scope identities.
       -- An unexplained difference must still fail the audit count check.
       (select case when count(*) = reconciliation.missing_count
                    then count(*) filter (where {stock_market_condition("prior")})
                    else null end
          from ref.stock prior
         where prior.identity_status = 'authoritative'
           and not exists (
               select 1 from audit.stock_authority_input_item incoming
                where incoming.input_id = authority_input.input_id
                  and incoming.market = prior.market and incoming.code = prior.code
           )) as missing_count
from audit.stock_reference_reconciliation reconciliation
join audit.stock_authority_input authority_input
  on authority_input.input_id = reconciliation.input_id
where authority_input.request_status = 'accepted'
  and reconciliation.transaction_result = 'committed'
order by reconciliation.committed_at desc
limit 1
"""

_LATEST_COMPLETED_TRADING_DAY_QUERY = """
with local_time as (
    select now() at time zone 'Asia/Shanghai' as value
)
select max(calendar.trade_date)::text as trade_date
from ref.trade_calendar calendar, local_time
where calendar.exchange in ('SHSE','SZSE')
  and calendar.is_open
  and calendar.trade_date <= case
      when local_time.value::time < time '15:30' then local_time.value::date - 1
      else local_time.value::date
  end
"""


class CatalogCandidateRejected(ValueError):
    """The input cannot become a client-visible catalog version."""


@dataclass(frozen=True)
class CatalogSourceEvidence:
    input_id: str
    content_sha256: str
    provider: str
    source_refreshed_at: datetime
    fresh_through: date
    provisional_count: int
    conflict_count: int
    candidate_count: int
    missing_count: int
    format_version: str = "markethub-stock-authority-bundle-v1"
    scope: Mapping[str, object] | None = None


@dataclass(frozen=True)
class StockCatalogItem:
    code: str
    name: str
    exchange: str
    market: str
    list_status: str
    list_date: str
    delist_date: str
    industry: str = ""
    listing_board: str = ""
    area: str = ""

    def public_payload(self) -> dict[str, str]:
        return {field: getattr(self, field) for field in _PUBLIC_FIELDS}


@dataclass(frozen=True)
class StockCatalogCandidate:
    version: str
    content_sha256: str
    items: tuple[StockCatalogItem, ...]
    source: CatalogSourceEvidence

    @property
    def provisional_count(self) -> int:
        return self.source.provisional_count


@dataclass(frozen=True)
class OfflineExchangeCatalogCandidate:
    """Validated exchange input kept outside authority and publication paths."""

    candidate: StockCatalogCandidate
    formal_admission: bool = False
    production_write: bool = False


def _text(value: object, field: str, *, required: bool = False) -> str:
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise CatalogCandidateRejected(f"{field} must be a string")
    return value.strip()


def _normalize_date(value: object, field: str) -> str:
    if value is None:
        return ""
    text = _text(value, field)
    if text == "":
        return ""
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError as exc:
        raise CatalogCandidateRejected(f"{field} must be an ISO date") from exc


def _validated_evidence(
    evidence: CatalogSourceEvidence, expected_fresh_through: date
) -> CatalogSourceEvidence:
    if (
        evidence.format_version == "markethub-stock-authority-bundle-v2"
        or evidence.scope is not None
    ):
        raise CatalogCandidateRejected(
            "scoped authority cannot authorize a global stock catalog"
        )
    if evidence.format_version != "markethub-stock-authority-bundle-v1":
        raise CatalogCandidateRejected("unsupported global authority evidence version")
    if evidence.provider not in _AUTHORITY_IDENTITY_SOURCE:
        raise CatalogCandidateRejected("authoritative provider is unsupported")
    if (
        _SHA256.fullmatch(evidence.input_id) is None
        or _SHA256.fullmatch(evidence.content_sha256) is None
    ):
        raise CatalogCandidateRejected("authority input identity must be SHA-256")
    if (
        evidence.source_refreshed_at.tzinfo is None
        or evidence.source_refreshed_at.utcoffset() is None
    ):
        raise CatalogCandidateRejected("source_refreshed_at must be timezone-aware")
    if evidence.fresh_through < expected_fresh_through:
        raise CatalogCandidateRejected(
            "authority input is not fresh through the required trading day"
        )
    if any(
        isinstance(value, bool) or not isinstance(value, int) or value < 0
        for value in (
            evidence.provisional_count, evidence.conflict_count,
            evidence.candidate_count, evidence.missing_count,
        )
    ):
        raise CatalogCandidateRejected("authority audit counts must be non-negative integers")
    if evidence.conflict_count != 0:
        raise CatalogCandidateRejected("authority input has unresolved conflict count")
    if evidence.missing_count != 0:
        raise CatalogCandidateRejected("authority input has unresolved missing authoritative rows")
    return evidence


def _normalize_item(
    row: Mapping[str, object], *, expected_identity_source: str = "tushare_catalog"
) -> StockCatalogItem:
    actual_identity_source = _text(row.get("identity_source"), "identity_source", required=True)
    if actual_identity_source != expected_identity_source:
        raise CatalogCandidateRejected("authoritative identity has an unsupported provenance")
    code = _text(row.get("code"), "code", required=True)
    if _CODE.fullmatch(code) is None:
        raise CatalogCandidateRejected("code must be a six-digit stock code")
    name = _text(row.get("name"), "name", required=True)
    if name == "":
        raise CatalogCandidateRejected("name must be non-empty after Unicode trim")
    exchange = _text(row.get("market"), "market", required=True)
    if exchange not in {"SHSE", "SZSE"}:
        raise CatalogCandidateRejected("market must be SHSE or SZSE ordinary A-share scope")
    if not stock_in_scope(code, exchange):
        raise CatalogCandidateRejected("code is outside SH/SZ ordinary A-share scope")
    listing_board = _text(row.get("listing_board"), "listing_board")
    list_status = _text(row.get("list_status"), "list_status")
    delist_date = _normalize_date(row.get("delisted_date"), "delisted_date")
    if list_status == "":
        list_status = "D" if delist_date else "L"
    if list_status not in {"L", "P", "D"}:
        raise CatalogCandidateRejected("list_status must be L, P, or D")
    if list_status == "D" and delist_date == "":
        raise CatalogCandidateRejected("delisted catalog item requires delisted_date")
    return StockCatalogItem(
        code=code,
        name=name,
        exchange=exchange,
        market=listing_board,
        list_status=list_status,
        list_date=_normalize_date(row.get("listed_date"), "listed_date"),
        delist_date=delist_date,
        industry=_text(row.get("industry"), "industry"),
        listing_board=listing_board,
        area=_text(row.get("area"), "area"),
    )


def build_stock_catalog_candidate(
    rows: Iterable[Mapping[str, object]],
    evidence: CatalogSourceEvidence,
    *,
    expected_fresh_through: date,
) -> StockCatalogCandidate:
    """Freeze a full, authoritative public catalog before any version is published."""
    source = _validated_evidence(evidence, expected_fresh_through)
    items: list[StockCatalogItem] = []
    seen_codes: set[str] = set()
    for row in rows:
        identity_status = _text(row.get("identity_status"), "identity_status", required=True)
        if identity_status == "provisional":
            continue
        if identity_status != "authoritative":
            raise CatalogCandidateRejected("identity_status must be authoritative or provisional")
        if source.provider != "exchange_official" and (
            row.get("authority_provider") == "exchange_official"
            or row.get("identity_source") == "exchange_official_catalog"
        ):
            raise CatalogCandidateRejected(
                "scoped authority rows cannot enter a global stock catalog"
            )
        if (
            _text(row.get("authority_provider"), "authority_provider", required=True)
            != source.provider
            or _text(row.get("authority_input_id"), "authority_input_id", required=True)
            != source.input_id
            or _text(row.get("evidence_input_id"), "evidence_input_id", required=True)
            != source.input_id
        ):
            raise CatalogCandidateRejected(
                "authoritative row is not covered by the selected authority input"
            )
        item = _normalize_item(
            row, expected_identity_source=_AUTHORITY_IDENTITY_SOURCE[source.provider]
        )
        if item.code in seen_codes:
            raise CatalogCandidateRejected("authoritative catalog contains duplicate code")
        seen_codes.add(item.code)
        items.append(item)
    if not items:
        raise CatalogCandidateRejected("authoritative catalog candidate is empty")
    if len(items) != source.candidate_count:
        raise CatalogCandidateRejected("catalog candidate does not cover the complete authority input")
    frozen_items = tuple(sorted(items, key=lambda item: (item.code, item.exchange)))
    encoded = json.dumps(
        [item.public_payload() for item in frozen_items],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    content_sha256 = hashlib.sha256(encoded).hexdigest()
    return StockCatalogCandidate(f"mhc-v1-{content_sha256}", content_sha256, frozen_items, source)


def build_offline_exchange_catalog_candidate(
    rows: Iterable[Mapping[str, object]],
    evidence: CatalogSourceEvidence,
    *,
    expected_fresh_through: date,
) -> OfflineExchangeCatalogCandidate:
    """Validate an official SH/SZ exchange snapshot without granting authority.

    The explicit ``exchange_catalog`` provenance is accepted only into an
    offline candidate with a distinct version prefix.  The returned flags are
    fixed false and this function has no database or publication side effect.
    The normal Tushare authority builder remains unchanged.
    """
    if evidence.provider != "exchange_catalog":
        raise CatalogCandidateRejected("offline exchange candidate requires exchange_catalog provider")
    source = _validated_offline_evidence(evidence, expected_fresh_through)
    items: list[StockCatalogItem] = []
    seen_codes: set[str] = set()
    for row in rows:
        status = _text(row.get("identity_status"), "identity_status", required=True)
        if status == "provisional":
            continue
        if status != "candidate":
            raise CatalogCandidateRejected("offline exchange rows must have candidate identity_status")
        if (
            _text(row.get("authority_provider"), "authority_provider", required=True)
            != "exchange_catalog"
            or _text(row.get("authority_input_id"), "authority_input_id", required=True)
            != source.input_id
            or _text(row.get("evidence_input_id"), "evidence_input_id", required=True)
            != source.input_id
        ):
            raise CatalogCandidateRejected("exchange row is not covered by the selected input")
        item = _normalize_item(row, expected_identity_source="exchange_catalog")
        if item.code in seen_codes:
            raise CatalogCandidateRejected("offline exchange catalog contains duplicate code")
        seen_codes.add(item.code)
        items.append(item)
    if not items:
        raise CatalogCandidateRejected("offline exchange catalog candidate is empty")
    if len(items) != source.candidate_count:
        raise CatalogCandidateRejected("offline exchange candidate does not cover the selected input")
    frozen_items = tuple(sorted(items, key=lambda item: (item.code, item.exchange)))
    encoded = json.dumps(
        [item.public_payload() for item in frozen_items],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    content_sha256 = hashlib.sha256(encoded).hexdigest()
    candidate = StockCatalogCandidate(
        f"mhc-offline-v1-{content_sha256}", content_sha256, frozen_items, source
    )
    return OfflineExchangeCatalogCandidate(candidate)


def _validated_offline_evidence(
    evidence: CatalogSourceEvidence, expected_fresh_through: date
) -> CatalogSourceEvidence:
    if (
        _SHA256.fullmatch(evidence.input_id) is None
        or _SHA256.fullmatch(evidence.content_sha256) is None
    ):
        raise CatalogCandidateRejected("exchange input identity must be SHA-256")
    if evidence.source_refreshed_at.tzinfo is None or evidence.source_refreshed_at.utcoffset() is None:
        raise CatalogCandidateRejected("source_refreshed_at must be timezone-aware")
    if evidence.fresh_through < expected_fresh_through:
        raise CatalogCandidateRejected("exchange input is not fresh through the required trading day")
    counts = (
        evidence.provisional_count,
        evidence.conflict_count,
        evidence.candidate_count,
        evidence.missing_count,
    )
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in counts):
        raise CatalogCandidateRejected("exchange audit counts must be non-negative integers")
    if evidence.conflict_count or evidence.missing_count:
        raise CatalogCandidateRejected("exchange input has unresolved conflicts or missing rows")
    return evidence


def _connect() -> psycopg.Connection[Any]:
    return psycopg.connect(
        host=os.environ["MARKETHUB_DB_HOST"],
        port=int(os.environ["MARKETHUB_DB_PORT"]),
        dbname=os.environ["MARKETHUB_DB_NAME"],
        user=os.environ["MARKETHUB_DB_USER"],
        password=os.environ["MARKETHUB_DB_PASSWORD"],
        connect_timeout=10,
        row_factory=dict_row,
        application_name="markethub-stock-catalog-candidate",
    )


def _record_value(row: Mapping[str, object], field: str) -> object:
    try:
        return row[field]
    except KeyError as exc:
        raise CatalogCandidateRejected(f"authority query omitted {field}") from exc


def _parse_date(value: object, field: str) -> date:
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        raise CatalogCandidateRejected(f"{field} must be a date")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise CatalogCandidateRejected(f"{field} must be an ISO date") from exc


def _parse_timestamp(value: object, field: str) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise CatalogCandidateRejected(f"{field} must be an ISO timestamp") from exc
    else:
        raise CatalogCandidateRejected(f"{field} must be a timestamp")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise CatalogCandidateRejected(f"{field} must be timezone-aware")
    return parsed.astimezone(UTC)


def build_current_stock_catalog_candidate(
    *, connection_factory: Callable[[], Any] = _connect
) -> StockCatalogCandidate:
    """Read the completed authoritative reconciliation into an immutable candidate."""
    with connection_factory() as connection:
        connection.execute("set transaction isolation level repeatable read read only")
        expected_row = connection.execute(_LATEST_COMPLETED_TRADING_DAY_QUERY).fetchone()
        evidence_row = connection.execute(_LATEST_AUTHORITY_EVIDENCE_QUERY).fetchone()
        rows = connection.execute(_AUTHORITATIVE_SOURCE_QUERY).fetchall()
    if expected_row is None or evidence_row is None:
        raise CatalogCandidateRejected("fresh authoritative source evidence is unavailable")
    expected_fresh_through = _parse_date(
        _record_value(expected_row, "trade_date"), "latest completed trading day"
    )
    evidence = CatalogSourceEvidence(
        input_id=str(_record_value(evidence_row, "input_id") or ""),
        content_sha256=str(_record_value(evidence_row, "content_sha256") or ""),
        provider=str(_record_value(evidence_row, "provider") or ""),
        source_refreshed_at=_parse_timestamp(
            _record_value(evidence_row, "source_refreshed_at"), "source_refreshed_at"
        ),
        fresh_through=_parse_date(_record_value(evidence_row, "fresh_through"), "fresh_through"),
        provisional_count=int(_record_value(evidence_row, "provisional_count") or 0),
        conflict_count=int(_record_value(evidence_row, "conflict_count") or 0),
        candidate_count=_record_value(evidence_row, "candidate_count"),
        missing_count=_record_value(evidence_row, "missing_count"),
        format_version=str(
            "markethub-stock-authority-bundle-v1"
            if evidence_row.get("format_version") is None
            else evidence_row["format_version"]
        ),
        scope=evidence_row.get("scope"),
    )
    return build_stock_catalog_candidate(
        rows, evidence, expected_fresh_through=expected_fresh_through
    )
