"""Restore one reviewed stock day. The default mode only compares database state."""

from __future__ import annotations

import argparse
import json

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from preflight import (
    ScopeError, add_evidence_arguments, compare_keys, prepare_recovery, real_value, require, rows_by_key,
)
from quotemux.infra.common import stock_market_name
from quotemux.infra.db import config
from quotemux.infra.db.locks import STOCK_FACT_PUBLICATION_LOCK
from quotemux.strict_read import reject_in_strict_public_read


DAILY_COLUMNS = (
    "open", "high", "low", "close", "volume", "amount", "is_suspended", "is_st",
    "pre_close", "change", "pct_chg", "adj_factor",
)
BAND_COLUMNS = ("upper_limit", "lower_limit", "price_band_status", "source_evidence_sha256", "source")
ACTIVE_SQL = """
    select s.market, s.code, exists (
        select 1 from fact.stock_suspension_history h
        where h.market = s.market and h.code = s.code and h.status = 'suspended'
          and h.suspend_start_date <= %(day)s and h.suspend_end_date >= %(day)s
    ) as halted
    from ref.stock s
    where s.market in ('SHSE', 'SZSE', 'BJSE') and s.code <> '000000'
      and s.listed_date <= %(day)s and (s.delisted_date is null or s.delisted_date > %(day)s)
      and s.identity_status = 'authoritative'
      and not (s.market = 'SHSE' and left(s.code, 3) = '900')
      and not (s.market = 'SZSE' and left(s.code, 3) = '200')
"""


def checked_payload(facts: dict) -> tuple[dict, dict]:
    daily, bands = {}, {}
    for key, row in facts["daily"].items():
        market, code = key
        require(stock_market_name(code) == market, f"market does not match stock code: {key}")
        require(type(row["is_st"]) is bool and row["is_suspended"] is False
                and all(real_value(row[col]) for col in ("pre_close", "change", "pct_chg"))
                and row["pre_close"] > 0 and row["low"] <= min(row["open"], row["close"])
                and max(row["open"], row["close"]) <= row["high"], f"invalid daily values: {key}")
        combined = {**row, "adj_factor": facts["adjustment_factors"][key]["adj_factor"]}
        daily[key] = tuple(combined[col] for col in DAILY_COLUMNS)
    for key, row in facts["price_bands"].items():
        market, code = key
        require(stock_market_name(code) == market, f"market does not match stock code: {key}")
        upper, lower, status = row["upper_limit"], row["lower_limit"], row["price_band_status"]
        valid = (
            status == "price_limits" and all(real_value(value) for value in (upper, lower)) and 0 < lower < upper
        ) or (status == "no_price_limit" and upper is None and lower is None)
        require(valid and row["source"] == "a_stock_data.tdx_md1", f"invalid price band values: {key}")
        bands[key] = tuple(row[col] for col in BAND_COLUMNS)
    return daily, bands


def check_reference(cursor, snapshot: dict, report: dict) -> list[tuple[str, str]]:
    rows = rows_by_key(cursor.execute(ACTIVE_SQL, {"day": report["target_trade_date"]}).fetchall(), "live active reference")
    compare_keys(set(rows), set(rows_by_key(snapshot["active"], "baseline active reference")), "live active reference")
    halted = {key for key, row in rows.items() if row["halted"]}
    compare_keys(halted, {tuple(row) for row in report["suspended"]}, "live suspension")
    missing = []
    for item in snapshot["controls"]:
        key = item["market"], item["code"]
        observed = cursor.execute(
            """
            select market, code, listed_date::text as listed_date, delisted_date::text as delisted_date,
                   identity_status, identity_source, authority_provider, authority_input_id
            from ref.stock where market = %s and code = %s
            """, key,
        ).fetchone()
        previous = item["reference"]
        if previous is None:
            if observed is None:
                missing.append(key)
            else:
                # A prior execution is the only supported reason for the formerly
                # absent reference to have this exact, still-provisional shape.
                require(observed["identity_status"] == "provisional"
                        and observed["identity_source"] == "stock_daily_1d"
                        and observed["authority_provider"] is None and observed["authority_input_id"] is None
                        and observed["listed_date"] == report["target_trade_date"] and observed["delisted_date"] is None,
                        f"live reference appeared since review: {key}")
        else:
            require(observed is not None and all(observed[field] == value for field, value in previous.items()),
                    f"live reference changed since review: {key}")
    return missing


def read_target(cursor, table: str, columns: tuple[str, ...], day: str) -> dict:
    statement = sql.SQL("select {} from {} where trade_date = %s").format(
        sql.SQL(", ").join(map(sql.Identifier, ("market", "code", *columns))),
        sql.Identifier("fact", table),
    )
    rows = rows_by_key(cursor.execute(statement, (day,)).fetchall(), f"existing {table}")
    return {key: tuple(row[col] for col in columns) for key, row in rows.items()}


def check_existing(actual: dict, expected: dict, label: str, *, allow_null_factor: bool = False) -> None:
    extra = actual.keys() - expected.keys()
    require(not extra, f"unexpected existing {label} rows: {sorted(extra)[:5]}")
    for key, values in actual.items():
        wanted = expected[key]
        if allow_null_factor and values[-1] is None:
            wanted = (*wanted[:-1], None)
        require(wanted == values, f"existing {label} disagrees with the reviewed facts: {key}")


def insert_missing(cursor, table: str, cols: tuple[str, ...], day: str, expected: dict, existing: dict) -> int:
    missing = sorted(expected.keys() - existing.keys())
    if missing:
        columns = ("market", "code", "trade_date", *cols)
        statement = sql.SQL("insert into {} ({}) values ({})").format(
            sql.Identifier("fact", table),
            sql.SQL(", ").join(map(sql.Identifier, columns)),
            sql.SQL(", ").join(sql.Placeholder() for _ in columns),
        )
        cursor.executemany(statement, [(*key, day, *expected[key]) for key in missing])
    return len(missing)


def stored_coverage_scope(cursor, report: dict, snapshot: dict, apply: bool) -> tuple[bool, dict, bool]:
    available = cursor.execute(
        "select to_regclass('audit.stock_daily_recovery_scope') is not null as present"
    ).fetchone()["present"]
    require(available or not apply, "dated coverage schema must be installed before applying a recovery")
    scope = {key: report[key] for key in ("reference_sha256", "notice_receipt_sha256", "fact_rehearsal_sha256",
                                        "reviewed_changes")}
    scope["baseline_active"] = sorted(snapshot["active"], key=lambda row: (row["market"], row["code"]))
    scope["baseline_halted"] = [{"market": market, "code": code} for market, code in report["suspended"]]
    scope["expected_priced"] = [{"market": market, "code": code} for market, code in report["priced"]]
    scope["provisional_keys"] = sorted(
        ({"market": row["market"], "code": row["code"]} for row in snapshot["controls"] if row["reference"] is None),
        key=lambda row: (row["market"], row["code"]),
    )
    if not available:
        return False, scope, False
    previous = cursor.execute("""
        select reference_sha256, notice_receipt_sha256, fact_rehearsal_sha256, reviewed_changes,
               baseline_active, baseline_halted, expected_priced, provisional_keys
        from audit.stock_daily_recovery_scope where trade_date = %s
    """, (report["target_trade_date"],)).fetchone()
    require(previous is None or previous == scope, "a different coverage receipt already exists for this date")
    return previous is not None, scope, True


def write_coverage_scope(cursor, day: str, scope: dict) -> None:
    cursor.execute("""
        insert into audit.stock_daily_recovery_scope
            (trade_date, reference_sha256, notice_receipt_sha256, fact_rehearsal_sha256,
             reviewed_changes, baseline_active, baseline_halted, expected_priced, provisional_keys)
        values (%s, %s, %s, %s, %s, %s, %s, %s, %s)
    """, (day, scope["reference_sha256"], scope["notice_receipt_sha256"], scope["fact_rehearsal_sha256"],
          Jsonb(scope["reviewed_changes"]), Jsonb(scope["baseline_active"]), Jsonb(scope["baseline_halted"]),
          Jsonb(scope["expected_priced"]), Jsonb(scope["provisional_keys"])))


def recover(conn, report: dict, snapshot: dict, daily: dict, bands: dict, expected_database: str, apply: bool) -> dict:
    day = report["target_trade_date"]
    with conn.transaction(), conn.cursor() as cursor:
        if apply:
            reject_in_strict_public_read("stock_daily_dated_recovery")
            cursor.execute("set transaction isolation level read committed")
        else:
            cursor.execute("set transaction isolation level repeatable read read only")
        cursor.execute("set local statement_timeout = '60s'")
        cursor.execute("set local lock_timeout = '2s'")
        database = cursor.execute("select current_database() as name").fetchone()["name"]
        require(database == expected_database, f"connected to a different database: {database}")
        if apply:
            # The normal daily writer and reference reconciliation share this lock.
            locked = cursor.execute("select pg_try_advisory_xact_lock(hashtext(%s)) as locked",
                                    (STOCK_FACT_PUBLICATION_LOCK,)).fetchone()["locked"]
            require(locked, "stock fact publication or reference work already holds the database lock")
            # Price band and suspension writers can run without that advisory lock.
            cursor.execute("""
                lock table ref.stock, fact.stock_suspension_history, fact.stock_daily_1d,
                           fact.stock_price_band_daily, ref.trade_calendar in share row exclusive mode nowait
            """)
        open_day = cursor.execute("""
            select exists(select 1 from ref.trade_calendar where exchange = 'SHSE'
                          and trade_date = %s and is_open) as open
        """, (day,)).fetchone()["open"]
        require(open_day, "reviewed recovery date is not an open trading day")
        receipt_exists, scope, schema_ready = stored_coverage_scope(cursor, report, snapshot, apply)
        missing_references = check_reference(cursor, snapshot, report)
        current_daily = read_target(cursor, "stock_daily_1d", DAILY_COLUMNS, day)
        current_bands = read_target(cursor, "stock_price_band_daily", BAND_COLUMNS, day)
        check_existing(current_daily, daily, "daily", allow_null_factor=True)
        check_existing(current_bands, bands, "price band")
        factor_gaps = sorted(key for key, row in current_daily.items() if row[-1] is None)
        counts = {"new_provisional_references": len(missing_references),
                  "new_daily_rows": len(daily.keys() - current_daily.keys()),
                  "new_price_band_rows": len(bands.keys() - current_bands.keys()),
                  "existing_rows_missing_factor": len(factor_gaps)}
        if apply:
            if missing_references:
                # Record the first trade date this transaction actually observes.
                # A null date expands ordinary coverage into earlier history.
                cursor.executemany("""
                    insert into ref.stock (market, code, name, listed_date, identity_status, identity_source)
                    values (%s, %s, '', %s, 'provisional', 'stock_daily_1d')
                """, [(*key, day) for key in missing_references])
            insert_missing(cursor, "stock_daily_1d", DAILY_COLUMNS, day, daily, current_daily)
            insert_missing(cursor, "stock_price_band_daily", BAND_COLUMNS, day, bands, current_bands)
            if factor_gaps:
                cursor.executemany("""
                    update fact.stock_daily_1d set adj_factor = %s, loaded_at = now()
                    where market = %s and code = %s and trade_date = %s and adj_factor is null
                """, [(daily[key][-1], *key, day) for key in factor_gaps])
            require(read_target(cursor, "stock_daily_1d", DAILY_COLUMNS, day) == daily,
                    "daily facts or factors differ after write")
            require(read_target(cursor, "stock_price_band_daily", BAND_COLUMNS, day) == bands,
                    "price bands differ after write")
            check_reference(cursor, snapshot, report)
            if not receipt_exists:
                write_coverage_scope(cursor, day, scope)
    return {
        "format": "markethub-dated-stock-recovery-run-v1",
        "target_trade_date": day,
        "database": database,
        "mode": "applied" if apply else "checked",
        "changes" if apply else "would_change": counts,
        "totals": {"daily": len(daily), "price_bands": len(bands), "adjustment_factors": len(daily)},
        "reference_sha256": report["reference_sha256"],
        "notice_receipt_sha256": report["notice_receipt_sha256"],
        "fact_rehearsal_sha256": report["fact_rehearsal_sha256"],
        "coverage_schema_ready": schema_ready,
        "coverage_receipt_present": receipt_exists or apply,
        "coverage_receipt_written": apply and not receipt_exists,
        "catalog_authority_granted": False,
        "publication_changed": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    add_evidence_arguments(parser)
    parser.add_argument("--expect-database", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        report, snapshot, facts = prepare_recovery(args)
        daily, bands = checked_payload(facts)
        with psycopg.connect(host=config.DB_HOST, port=config.DB_PORT, dbname=config.DB_NAME,
                             user=config.DB_USER, password=config.DB_PASSWORD,
                             connect_timeout=config.DB_CONNECT_TIMEOUT, row_factory=dict_row) as conn:
            result = recover(conn, report, snapshot, daily, bands, args.expect_database, args.apply)
        print(json.dumps(result, sort_keys=True))
    except (ScopeError, OSError, KeyError, TypeError, ValueError, OverflowError, psycopg.Error) as error:
        parser.exit(2, f"{parser.prog}: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
