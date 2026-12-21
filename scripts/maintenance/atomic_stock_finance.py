"""Commit the approved dated money-flow and indicator facts in one transaction."""

from hashlib import sha256
import json
import math
import re

from psycopg import sql

import backfill_stock_market_indicators as indicators
import backfill_stock_money_flow as money_flow
from backfill_contracts import (
    ORDINARY_A_SHARE_FILTER,
    active_stock_universe,
    backfill_file_rows,
    require_complete_rows,
    stock_universe_digest,
)
from backfill_source_approval import APPROVED_DAY, require_approved_stock_quote


FINANCIAL_REVIEW_FIELDS = (
    "batch_identity_sha256", "source_approval_sha256", "input_sha256", "stock_universe_sha256",
    "fact_rehearsal_sha256", "quote_values_sha256", "money_flow_sha256", "market_indicators_sha256",
)
REVIEW_COLUMNS = sql.SQL(", ").join(map(sql.Identifier, FINANCIAL_REVIEW_FIELDS))
FINANCIAL_FIELDS = {
    "money_flow": money_flow.REQUIRED_FIELDS,
    "market_indicators": indicators.REQUIRED_BASIC_FIELDS + indicators.REQUIRED_VALUATION_FIELDS
    + indicators.REQUIRED_MARKET_VALUE_FIELDS,
}
SHA256 = re.compile(r"[0-9a-f]{64}")


def _read_receipt(cursor, *, required: bool) -> dict[str, str] | None:
    installed = cursor.execute(
        "select to_regclass('audit.stock_daily_financial_review') is not null as installed"
    ).fetchone()["installed"]
    if not installed:
        if required:
            raise RuntimeError("stock financial writes need the atomic review schema")
        return None
    return cursor.execute(sql.SQL("""
        select {} from audit.stock_daily_financial_review where trade_date = %s::date
    """).format(REVIEW_COLUMNS), (APPROVED_DAY,)).fetchone()


def _quote_proof(cursor, markets: dict[str, str]) -> dict[str, str]:
    proof = cursor.execute("""
        select fact_rehearsal_sha256, audit.stock_daily_recovery_value_sha256(trade_date) as quote_values_sha256
        from audit.stock_daily_recovery_scope where trade_date = %s::date
    """, (APPROVED_DAY,)).fetchone()
    if not proof or not all(isinstance(value, str) and SHA256.fullmatch(value) for value in proof.values()):
        raise RuntimeError("formal stock finance backfill needs committed dated quote coverage")
    return {"stock_universe_sha256": stock_universe_digest(markets), **proof}


def _read_financial_digests(cursor, markets: dict[str, str], days: dict | None = None) -> dict[str, str]:
    expected_keys = {(market, code) for code, market in markets.items()}
    digests = {}
    for stage, fields in FINANCIAL_FIELDS.items():
        rows = cursor.execute(sql.SQL("""
            select market, code, {}, source from {}
            where trade_date = %s::date and ({})
            order by market collate "C", code collate "C"
        """).format(sql.SQL(", ").join(map(sql.Identifier, fields)), sql.Identifier("fact", f"stock_{stage}_daily"),
                    sql.SQL(ORDINARY_A_SHARE_FILTER)), (APPROVED_DAY,)).fetchall()
        if len(rows) != len(expected_keys) or {(row["market"], row["code"]) for row in rows} != expected_keys:
            raise RuntimeError(f"stock financial rows differ from the approved universe: {stage}")
        expected_rows = None
        if days is not None:
            items, source = backfill_file_rows(days, APPROVED_DAY, stage, markets)
            expected_rows = require_complete_rows(
                trade_date=APPROVED_DAY, expected_markets=markets, items=items, required_fields=fields, label=stage,
            )
        values = []
        for row in rows:
            if (not isinstance(row["source"], str)
                    or not all(type(row[field]) in (int, float) and math.isfinite(row[field]) for field in fields)):
                raise RuntimeError(f"stored stock financial facts are invalid: {stage}:{row['code']}")
            if expected_rows is not None and (
                    row["source"] != source or any(row[field] != float(expected_rows[row["code"]][field]) for field in fields)
            ):
                raise RuntimeError(f"stored stock financial facts differ from the approved input: {stage}:{row['code']}")
            values.append([row["market"], row["code"], *(float(row[field]) for field in fields), row["source"]])
        data = json.dumps(values, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii")
        digests[f"{stage}_sha256"] = sha256(data).hexdigest()
    return digests


def read_current_finance_review(cursor) -> dict[str, str] | None:
    """Verify the committed receipt against the caller's database snapshot without taking write locks."""
    receipt = _read_receipt(cursor, required=False)
    if receipt is None:
        return None
    markets = active_stock_universe(APPROVED_DAY, cursor=cursor)
    current = {**_quote_proof(cursor, markets), **_read_financial_digests(cursor, markets)}
    if any(receipt[field] != value for field, value in current.items()):
        raise RuntimeError("committed stock financial review no longer matches the database")
    return receipt


def _ensure_financial_schema(cursor) -> None:
    for stage, prepare in (("money_flow", money_flow._ensure_table), ("market_indicators", indicators._ensure_table)):
        table = f"stock_{stage}_daily"
        present = cursor.execute("""
            select attname from pg_catalog.pg_attribute
            where attrelid = to_regclass(%s) and attnum > 0 and not attisdropped
        """, (f"fact.{table}",)).fetchall()
        needed = {"market", "code", "trade_date", "source", "loaded_at", *FINANCIAL_FIELDS[stage]}
        if needed <= {row["attname"] for row in present}:
            continue
        prepare(cursor)
        # A new relation was not present when the version bootstrap attached its triggers.
        for name, function in (
            ("markethub_dataset_version_bump", "bump_dataset_versions"),
            ("markethub_market_data_version_bump", "bump_market_data_version"),
        ):
            state = cursor.execute("""
                select to_regprocedure(%s) is not null as available,
                       exists (select from pg_catalog.pg_trigger
                               where tgrelid = to_regclass(%s) and tgname = %s) as present
            """, (f"audit.{function}()", f"fact.{table}", name)).fetchone()
            if state["available"] and not state["present"]:
                cursor.execute(sql.SQL("""
                    create trigger {} after insert or update or delete or truncate on {}
                    for each statement execute function {}()
                """).format(sql.Identifier(name), sql.Identifier("fact", table), sql.Identifier("audit", function)))


def apply_approved_finance(
    cursor, days: dict, *, batch_identity_sha256: str, source_approval_sha256: str,
    input_sha256: str, stock_universe_sha256: str, expected_receipt: dict[str, str] | None = None,
) -> dict[str, str]:
    """Write both approved stages and their receipt using only the caller's transaction."""
    from quotemux.infra.db.locks import acquire_stock_fact_publication_lock

    identity = {
        "batch_identity_sha256": batch_identity_sha256, "source_approval_sha256": source_approval_sha256,
        "input_sha256": input_sha256, "stock_universe_sha256": stock_universe_sha256,
    }
    if set(days) != {APPROVED_DAY} or not all(isinstance(value, str) and SHA256.fullmatch(value) for value in identity.values()):
        raise ValueError("invalid atomic dated stock financial input")
    acquire_stock_fact_publication_lock(cursor)
    stored = _read_receipt(cursor, required=True)
    if stored is None and expected_receipt is not None:
        raise RuntimeError("financial checkpoint has no committed database receipt")
    if stored is not None and (
        any(stored[field] != value for field, value in identity.items())
        or (expected_receipt is not None and stored != expected_receipt)
    ):
        raise RuntimeError("a different stock financial review is already committed for this date")

    cursor.execute("lock table fact.stock_daily_1d in share mode")
    approved_quote = require_approved_stock_quote(cursor)
    markets = active_stock_universe(APPROVED_DAY, cursor=cursor)
    if stock_universe_digest(markets) != stock_universe_sha256:
        raise RuntimeError("approved stock universe differs from committed dated quote coverage")
    quote = {key: approved_quote[key] for key in ("fact_rehearsal_sha256", "quote_values_sha256")}
    if stored is None:
        _ensure_financial_schema(cursor)
    cursor.execute("""
        lock table fact.stock_money_flow_daily, fact.stock_market_indicators_daily in share row exclusive mode
    """)
    if stored is not None:
        current = {**identity, **quote, **_read_financial_digests(cursor, markets, days)}
        if stored != current:
            raise RuntimeError("committed stock financial review no longer matches the database")
        identity_status = cursor.execute("""
            select audit.stock_daily_financial_readable(trade_date) as readable
            from audit.stock_daily_financial_read_identity where trade_date = %s::date
        """, (APPROVED_DAY,)).fetchone()
        if identity_status is not None and not identity_status["readable"]:
            raise RuntimeError("committed stock financial read identity no longer matches the database")
        return stored

    funds, funding_source = backfill_file_rows(days, APPROVED_DAY, "money_flow", markets)
    metrics, indicator_source = backfill_file_rows(days, APPROVED_DAY, "market_indicators", markets)
    money_flow._write_rows(APPROVED_DAY, markets, funds, source=funding_source, cursor=cursor)
    indicators._write_rows(APPROVED_DAY, markets, metrics, metrics, metrics, source=indicator_source,
                           funded_file=(funds, funding_source), cursor=cursor)
    if require_approved_stock_quote(cursor) != approved_quote:
        raise RuntimeError("approved dated quote publication review changed during stock financial recovery")
    receipt = {**identity, **quote, **_read_financial_digests(cursor, markets, days)}
    saved = cursor.execute(sql.SQL("""
        insert into audit.stock_daily_financial_review (trade_date, {}) values (%s::date, {}) returning {}
    """).format(REVIEW_COLUMNS, sql.SQL(", ").join(sql.Placeholder() for _ in FINANCIAL_REVIEW_FIELDS), REVIEW_COLUMNS),
        (APPROVED_DAY, *(receipt[field] for field in FINANCIAL_REVIEW_FIELDS)),
    ).fetchone()
    if saved != receipt:
        raise RuntimeError("stored stock financial review differs from its approved inputs")
    proof = cursor.execute("""
        select audit.stock_daily_financial_readable(%s::date) as readable
    """, (APPROVED_DAY,)).fetchone()
    if not proof["readable"]:
        raise RuntimeError("stored stock financial read identity differs from the approved facts")
    return receipt
