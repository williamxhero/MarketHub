"""Restore one reviewed stock day. The default mode only compares database state."""

from __future__ import annotations

import argparse
from collections.abc import Iterable
from fractions import Fraction
from hashlib import sha256
from ipaddress import ip_address
import json
from pathlib import Path
import sys
from types import ModuleType
from typing import TYPE_CHECKING
import unicodedata

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from preflight import (
    MARKET_PREFIXES, SHA256, ScopeError, add_evidence_arguments, check_quote_values, compare_keys,
    prepare_recovery, read_json, real_value, require, rows_by_key, scoped_rows,
)
from quotemux.infra.common import stock_market_name
from quotemux.infra.db import config
from quotemux.infra.db.locks import STOCK_FACT_PUBLICATION_LOCK
from quotemux.strict_read import reject_in_strict_public_read

if TYPE_CHECKING:
    from adjustment_basis import AdjustmentBasis, BasisSession


HALF_CENT = Fraction("0.005")
HALF_FACTOR_UNIT = Fraction("0.00005")
DAILY_COLUMNS = (
    "open", "high", "low", "close", "volume", "amount", "is_suspended", "is_st",
    "pre_close", "change", "pct_chg", "adj_factor",
)
BAND_COLUMNS = ("upper_limit", "lower_limit", "price_band_status", "source_evidence_sha256", "source")
CATALOG_REVIEW_FIELDS = (
    "catalog_release_review_sha256", "release_archive_sha256", "catalog_approval_sha256",
    "release_approval_sha256", "ordinary_facts_review_sha256", "membership_sha256",
    "source_provenance_sha256",
)
ACTIVE_SQL = """
    select s.market, s.code, exists (
        select 1 from fact.stock_suspension_history h
        where h.market = s.market and h.code = s.code and h.status = 'suspended'
          and h.suspend_start_date <= %(day)s and h.suspend_end_date >= %(day)s
    ) as halted
    from ref.stock s
    where s.market in ('SHSE', 'SZSE') and s.code <> '000000'
      and s.listed_date <= %(day)s and (s.delisted_date is null or s.delisted_date > %(day)s)
      and s.identity_status = 'authoritative'
      and not (s.market = 'SHSE' and left(s.code, 3) = '900')
      and not (s.market = 'SZSE' and left(s.code, 3) = '200')
"""


def checked_payload(facts: dict) -> tuple[dict, dict]:
    check_quote_values(facts["daily"], facts["price_bands"])
    daily, bands = {}, {}
    for key, row in facts["daily"].items():
        market, code = key
        require(market in MARKET_PREFIXES and stock_market_name(code) == market,
                f"market does not match stock code: {key}")
        combined = {**row, "adj_factor": facts["adjustment_factors"][key]["adj_factor"]}
        daily[key] = tuple(combined[col] for col in DAILY_COLUMNS)
    for key, row in facts["price_bands"].items():
        market, code = key
        require(market in MARKET_PREFIXES and stock_market_name(code) == market,
                f"market does not match stock code: {key}")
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
    statement = sql.SQL("select {} from {} where trade_date = %s and market in ('SHSE', 'SZSE')").format(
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


def adjusted_interval(price, factor) -> tuple[Fraction, Fraction]:
    # Use the reported decimal values, not their binary floating-point approximations.
    price, factor = Fraction(str(price)), Fraction(str(factor))
    return (max(0, price - HALF_CENT) * max(0, factor - HALF_FACTOR_UNIT),
            (price + HALF_CENT) * (factor + HALF_FACTOR_UNIT))


def _stored_neighbors(cursor, date: str, market: str) -> list[dict]:
    return cursor.execute("""
        select market, code, close, pre_close, adj_factor, amount, volume from fact.stock_daily_1d
        where trade_date = %s and market = %s and is_suspended is false
    """, (date, market)).fetchall()


def _market_factor_continuity(
    cursor, day: str, market: str, daily: dict, approved_sessions: dict[str, BasisSession] | None = None,
    *, preview: dict | None = None,
) -> dict:
    # Select by calendar, never by the closest available price. Every intervening
    # calendar date must be explicitly closed, including weekends and holidays.
    neighbors = cursor.execute("""
        with target as (
            select (select is_open from ref.trade_calendar
                    where exchange = %(market)s and trade_date = %(day)s) as is_open
        ), adjacent(side, neighbor) as (
            select 'previous', max(trade_date) from ref.trade_calendar
            where exchange = %(market)s and is_open and trade_date < %(day)s
            union all
            select 'next', min(trade_date) from ref.trade_calendar
            where exchange = %(market)s and is_open and trade_date > %(day)s
        )
        select side, target.is_open as target_is_open,
               case when target.is_open and abs(neighbor - %(day)s::date) - 1 = (
            select count(distinct trade_date) from ref.trade_calendar
            where exchange = %(market)s and is_open is false
              and trade_date > least(neighbor, %(day)s::date)
              and trade_date < greatest(neighbor, %(day)s::date)
        ) then to_char(neighbor, 'YYYY-MM-DD') end as trade_date
        from adjacent cross join target
    """, {"day": day, "market": market}).fetchall()
    target_is_open = neighbors[0]["target_is_open"]
    if approved_sessions is not None:
        target = approved_sessions["target"]
        require(target_is_open is True and target.trade_date == day,
                f"approved factor target has no matching open session: {market}")
        require(target.factors == {code: values[-1] for (_, code), values in daily.items()},
                f"approved target factors differ from recovery: {market}")
    result = {}
    unpaired = set(daily)
    for neighbor in neighbors:
        side, date = neighbor["side"], neighbor["trade_date"]
        previous = side == "previous"
        target_index = DAILY_COLUMNS.index("pre_close" if previous else "close")
        compared = 0
        disjoint = []
        approved = approved_sessions[side] if approved_sessions is not None else None
        compared_codes = set()
        waived = set()
        if approved is not None:
            require(date is not None and approved.trade_date == date,
                    f"approved factor {side} does not match the adjacent open session: {market}")
        if approved is not None and preview is not None and date is not None:
            waived.update(row["code"] for row in cursor.execute("""
                select code from fact.stock_suspension_history
                where market = %s and status = 'suspended'
                  and suspend_start_date <= %s and suspend_end_date >= %s
            """, (market, date, date)).fetchall())
            if side == "previous":
                lifecycle_rows = cursor.execute(
                    "select code from ref.stock "
                    "where market = %s and identity_status = 'authoritative' "
                    "and listed_date > %s and listed_date <= %s",
                    (market, date, day),
                ).fetchall()
            else:
                lifecycle_rows = cursor.execute(
                    "select code from ref.stock "
                    "where market = %s and identity_status = 'authoritative' "
                    "and delisted_date > %s and delisted_date <= %s",
                    (market, day, date),
                ).fetchall()
            waived.update(row["code"] for row in lifecycle_rows)
            waived.intersection_update(code for _, code in daily)
        if date is not None:
            if preview is not None and date in preview:
                rows = preview[date][market]
            else:
                rows = _stored_neighbors(cursor, date, market)
            for row in rows:
                key = row["market"], row["code"]
                if key not in daily:
                    continue
                price, factor = row["close" if previous else "pre_close"], row["adj_factor"]
                usable = all(real_value(x) and x > 0 for x in (price, factor))
                if preview is not None:
                    require(usable and all(real_value(x) and x > 0 for x in (row["amount"], row["volume"])),
                            f"unusable adjacent traded quote: {market}:{key[1]} {date}")
                if approved is not None:
                    traded = all(real_value(x) and x > 0 for x in (row["amount"], row["volume"]))
                    require(usable and traded and approved.factors.get(key[1]) == factor,
                            f"approved factor differs from stored traded quote: {market}:{key[1]} {date}")
                    compared_codes.add(key[1])
                elif not usable:
                    continue
                compared += 1
                unpaired.discard(key)
                lo, hi = adjusted_interval(price, factor)
                target_lo, target_hi = adjusted_interval(daily[key][target_index], daily[key][-1])
                if hi < target_lo or target_hi < lo:
                    disjoint.append(list(key))
        if approved is not None:
            if preview is None:
                missing_trades = {
                    code for code, factor in approved.factors.items() if factor is not None
                } - compared_codes
                require(
                    not missing_trades,
                    f"approved factor {side} has missing traded quotes: {market} "
                    f"{sorted(missing_trades)[:5]}",
                )
            else:
                scoped_codes = {code for _, code in daily}
                contradictory = compared_codes & waived
                require(
                    not contradictory,
                    f"a security is both traded and waived: {market} {sorted(contradictory)[:5]}",
                )
                missing_trades = scoped_codes - compared_codes - waived
                require(
                    not missing_trades,
                    f"approved {side} quote gap: {market} {sorted(missing_trades)[:5]}",
                )
        side_result = {
            "trade_date": date,
            "compared": compared,
            "missing": len(daily) - compared,
            "disjoint_keys": sorted(disjoint),
        }
        if preview is not None:
            side_result["missing"] = max(0, side_result["missing"] - len(waived))
            side_result["waived_missing"] = len(waived)
        result[side] = side_result
    status = "incomplete" if target_is_open is not True or unpaired else "consistent"
    if result["previous"]["disjoint_keys"] or result["next"]["disjoint_keys"]:
        status = "disjoint"
    return {**result, "target_is_open": target_is_open, "status": status,
            "unpaired_keys": [list(key) for key in sorted(unpaired)]}


def factor_continuity(
    cursor, day: str, daily: dict, *, markets: Iterable[str] = (), basis: AdjustmentBasis | None = None,
    preview: dict | None = None,
) -> dict:
    """Compare only observed pairs. Overlap does not certify the absolute factor basis."""
    per_market = {}
    represented = {market for market, _ in daily}.union(markets)
    if basis is not None:
        require(basis.sessions.keys() == represented, "approved factor markets differ from the recovery scope")
    for market in sorted(represented):
        scoped_daily = {key: row for key, row in daily.items() if key[0] == market}
        sessions = basis.sessions[market] if basis is not None else None
        per_market[market] = _market_factor_continuity(
            cursor, day, market, scoped_daily, sessions, preview=preview,
        )

    result = {}
    for side in ("previous", "next"):
        reports = [market[side] for market in per_market.values()]
        dates = {report["trade_date"] for report in reports}
        result[side] = {
            "trade_date": next(iter(dates)) if len(dates) == 1 else None,
            "compared": sum(report["compared"] for report in reports),
            "missing": sum(report["missing"] for report in reports),
            "disjoint_keys": sorted(key for report in reports for key in report["disjoint_keys"]),
        }

    statuses = {market["status"] for market in per_market.values()}
    status = "incomplete"
    if "disjoint" in statuses:
        status = "disjoint"
    elif daily and statuses == {"consistent"}:
        status = "consistent"
    return {**result, "status": status,
            "unpaired_keys": sorted(key for market in per_market.values() for key in market["unpaired_keys"]),
            "markets": per_market}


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
    if previous is not None:
        # Recheck the original input pins and the entire current scope. Keep the
        # stored historical receipt intact if its scoped content still agrees.
        projected = {**previous, **{key: scoped_rows(previous[key], key) for key in (
            "reviewed_changes", "baseline_active", "baseline_halted", "expected_priced", "provisional_keys",
        )}}
        require(projected == scope, "a different coverage receipt already exists for this date")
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


def _basis_review_exists(cursor, report: dict, basis: AdjustmentBasis) -> bool:
    installed = cursor.execute("""
        select to_regclass('audit.stock_daily_adjustment_basis_review') is not null as present
    """).fetchone()["present"]
    require(installed, "approved recovery requires the dated adjustment basis review schema")
    stored = cursor.execute("""
        select approval_sha256, fact_rehearsal_sha256
        from audit.stock_daily_adjustment_basis_review where trade_date = %s
    """, (report["target_trade_date"],)).fetchone()
    require(stored is None or stored == {
        "approval_sha256": basis.approval_sha256,
        "fact_rehearsal_sha256": report["fact_rehearsal_sha256"],
    }, "a different adjustment basis review already exists for this date")
    return stored is not None


def _record_reviewed_daily_values(cursor, report: dict, basis: AdjustmentBasis) -> str:
    day = report["target_trade_date"]
    digest = cursor.execute(
        "select audit.stock_daily_recovery_value_sha256(%s::date) as digest", (day,),
    ).fetchone()["digest"]
    require(digest is not None, "approved recovery has no daily value identity")
    expected = {
        "approval_sha256": basis.approval_sha256,
        "fact_rehearsal_sha256": report["fact_rehearsal_sha256"],
        "daily_values_sha256": digest,
    }
    actual = cursor.execute("""
        select approval_sha256, fact_rehearsal_sha256, daily_values_sha256
        from audit.stock_daily_reviewed_fact_identity where trade_date = %s
    """, (day,)).fetchone()
    if actual is None:
        actual = cursor.execute("""
            insert into audit.stock_daily_reviewed_fact_identity
                (trade_date, approval_sha256, fact_rehearsal_sha256, daily_values_sha256)
            values (%s, %s, %s, %s)
            returning approval_sha256, fact_rehearsal_sha256, daily_values_sha256
        """, (day, basis.approval_sha256, report["fact_rehearsal_sha256"], digest)).fetchone()
    require(actual == expected, "stored daily value identity differs from the approved recovery")
    return digest


def _catalog_originals_sha256(path: Path, approved_sha256: str, document: dict) -> str:
    content = path.read_bytes()
    digest = sha256(content).hexdigest()
    require(digest == approved_sha256, "running lifecycle reviewer differs from the approved release")
    # Execute the exact approved bytes and register the module for its dataclasses.
    module = ModuleType("_markethub_recovery_catalog_reviewer_" + digest)
    module.__file__ = str(path)
    sys.modules[module.__name__] = module
    exec(compile(content, str(path), "exec", dont_inherit=True), module.__dict__)
    validator = getattr(module, "validate_catalog_originals_proof", None)
    require(callable(validator), "the approved lifecycle reviewer has no catalog originals proof validator")
    return validator(document)


def _load_catalog_review(path: Path, pin: str, report: dict, daily: dict, bands: dict) -> dict[str, str]:
    document = read_json(path, pin)
    require(document.get("decision") == "evidence-verified"
            and document.get("formal_dated_recovery_reviewed") is True
            and document.get("production_admission") is False
            and document.get("blockers") == []
            and document.get("cutoff") == "asia-shanghai-1530"
            and document.get("target_trade_date") == report["target_trade_date"],
            "expected an independently pinned formal dated catalog and release review")
    markets, membership = document["markets"], document["membership"]
    require(isinstance(markets, dict) and set(markets) == set(MARKET_PREFIXES)
            and isinstance(membership, list), "formal catalog review must cover both SHSE and SZSE")
    encoded = json.dumps(membership, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")
    require(sha256(encoded).hexdigest() == document["membership_sha256"],
            "formal catalog membership differs from its reviewed digest")
    catalog = rows_by_key(membership, "formal catalog membership")
    require(all(market in MARKET_PREFIXES and row["status"] in {"L", "P", "D"}
                for (market, _), row in catalog.items()), "unexpected market or listing status in formal catalog")

    release = document["release"]
    require(release.get("archive_stock_backfill_dependencies_verified") is True,
            "formal catalog review does not bind a verified release archive")
    directory = Path(__file__).resolve().parent
    for filename, field in (
        ("preflight.py", "ordinary_preflight_sha256"),
        ("recover.py", "ordinary_recovery_sha256"),
        ("adjustment_basis.py", "ordinary_adjustment_basis_sha256"),
    ):
        require(sha256((directory / filename).read_bytes()).hexdigest() == release.get(field),
                f"running recovery member differs from the approved release: {filename}")
    source_provenance_pin = _catalog_originals_sha256(
        directory.parent / "stock_catalog_authority_v2" / "lifecycle_review.py",
        release.get("lifecycle_reviewer_sha256"), document,
    )

    ordinary = document["ordinary_facts_review"]
    require(all(ordinary[field] == report[field]
                for field in ("reference_sha256", "notice_receipt_sha256", "fact_rehearsal_sha256")),
            "recovery inputs differ from the independently reviewed catalog and ordinary facts")
    excluded = ordinary["excluded_security"]
    cdr = excluded["market"], excluded["code"]
    require(cdr[0] == "SHSE" and cdr[1].startswith("689") and cdr in bands and cdr in daily and cdr not in catalog,
            "ordinary review must separately identify the reviewed Shanghai depositary receipt")
    listed = {key for key, row in catalog.items() if row["status"] == "L"}
    priced = set(daily) - {cdr}
    compare_keys(set(bands) - {cdr}, listed, "formal ordinary catalog L partition")
    st_index = DAILY_COLUMNS.index("is_st")
    for key in sorted(priced):
        require(key in listed, f"priced ordinary security missing from dated L membership: {key}")
        name = catalog[key].get("name")
        require(isinstance(name, str) and name.strip(), f"missing dated listing name: {key}")
        normalized = "".join(unicodedata.normalize("NFKC", name).split()).upper()
        require(daily[key][st_index] is normalized.startswith(("ST", "*ST")),
                f"daily is_st differs from dated listing name: {key}")
    roster_sha256 = sha256(json.dumps(sorted(listed), separators=(",", ":")).encode("ascii")).hexdigest()
    require(ordinary["roster_sha256"] == roster_sha256
            and ordinary["unpriced_listed_securities"] == [list(key) for key in sorted(listed - priced)]
            and ordinary["scope_counts"] == {
                "daily": len(priced), "adjustment_factors": len(priced), "price_bands": len(listed),
            }, "actual listed or suspended keys differ from the ordinary facts review")
    values = (
        pin, release["archive_sha256"], document["approval_sha256"], release["release_approval_sha256"],
        release["ordinary_facts_review_sha256"], document["membership_sha256"], source_provenance_pin,
    )
    require(all(isinstance(value, str) and SHA256.fullmatch(value) for value in values),
            "formal catalog and release review contains an invalid digest")
    return dict(zip(CATALOG_REVIEW_FIELDS, values, strict=True))


def _read_catalog_review(cursor, day: str) -> dict[str, str] | None:
    fields = sql.SQL(", ").join(map(sql.Identifier, CATALOG_REVIEW_FIELDS))
    return cursor.execute(sql.SQL("""
        select {} from audit.stock_daily_catalog_originals_review where trade_date = %s
    """).format(fields), (day,)).fetchone()


def _write_catalog_review(cursor, day: str, review: dict[str, str]) -> None:
    fields = sql.SQL(", ").join(map(sql.Identifier, CATALOG_REVIEW_FIELDS))
    parameters = sql.SQL(", ").join(sql.Placeholder() for _ in CATALOG_REVIEW_FIELDS)
    saved = cursor.execute(sql.SQL("""
        insert into audit.stock_daily_catalog_originals_review (trade_date, {})
        values (%s, {}) returning {}
    """).format(fields, parameters, fields), (day, *(review[field] for field in CATALOG_REVIEW_FIELDS))).fetchone()
    require(saved == review, "stored catalog recovery review differs from its approved evidence")


def recover(conn, report: dict, snapshot: dict, daily: dict, bands: dict, expected_database: str, apply: bool,
            *, require_factor_continuity: bool = False, basis: AdjustmentBasis | None = None,
            catalog_review: dict[str, str] | None = None) -> dict:
    from adjustment_basis import FORMAL_FACTOR_DAY

    day = report["target_trade_date"]
    require(basis is None or day == FORMAL_FACTOR_DAY, "adjustment basis approval does not apply to this recovery date")
    require(catalog_review is None or basis is not None,
            "formal dated catalog recovery also requires independent adjustment basis approval")
    require_strict_continuity = require_factor_continuity or basis is not None
    approved_values_sha256 = None
    protected_apply = apply and day == FORMAL_FACTOR_DAY
    rehearsal = protected_apply and expected_database.endswith("_rehearsal")
    if protected_apply and not rehearsal:
        require(basis is not None and catalog_review is not None,
                "formal dated recovery requires independent adjustment basis and catalog release approvals")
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
        if rehearsal:
            address = cursor.execute("select pg_catalog.host(pg_catalog.inet_server_addr()) as address").fetchone()["address"]
            connected_address = conn.info.hostaddr
            require((address is None and not connected_address) or (
                address and connected_address and ip_address(address).is_loopback and ip_address(connected_address).is_loopback
            ),
                    "dated recovery rehearsal requires a loopback server or Unix socket")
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
        if not require_strict_continuity:
            open_day = cursor.execute("""
                select exists(select 1 from ref.trade_calendar where exchange = 'SHSE'
                              and trade_date = %s and is_open) as open
            """, (day,)).fetchone()["open"]
            require(open_day, "reviewed recovery date is not an open trading day")
        basis_exists = _basis_review_exists(cursor, report, basis) if basis is not None else False
        saved_catalog_review = _read_catalog_review(cursor, day) if catalog_review is not None else None
        require(saved_catalog_review is None or saved_catalog_review == catalog_review,
                "a different catalog recovery review already exists for this date")
        receipt_exists, scope, schema_ready = stored_coverage_scope(cursor, report, snapshot, apply)
        missing_references = check_reference(cursor, snapshot, report)
        current_daily = read_target(cursor, "stock_daily_1d", DAILY_COLUMNS, day)
        current_bands = read_target(cursor, "stock_price_band_daily", BAND_COLUMNS, day)
        check_existing(current_daily, daily, "daily", allow_null_factor=True)
        check_existing(current_bands, bands, "price band")
        continuity = factor_continuity(cursor, day, daily, markets={market for market, _ in bands}, basis=basis)
        if require_strict_continuity and continuity["status"] != "consistent":
            raise ScopeError("factor continuity required: " + json.dumps(continuity, sort_keys=True))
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
            if basis is not None and not basis_exists:
                saved = cursor.execute("""
                    insert into audit.stock_daily_adjustment_basis_review
                        (trade_date, approval_sha256, fact_rehearsal_sha256)
                    values (%s, %s, %s)
                    returning approval_sha256, fact_rehearsal_sha256
                """, (day, basis.approval_sha256, report["fact_rehearsal_sha256"])).fetchone()
                require(saved == {"approval_sha256": basis.approval_sha256,
                                  "fact_rehearsal_sha256": report["fact_rehearsal_sha256"]},
                        "stored adjustment basis review differs from the approved evidence")
            if basis is not None:
                approved_values_sha256 = _record_reviewed_daily_values(cursor, report, basis)
            if catalog_review is not None and saved_catalog_review is None:
                _write_catalog_review(cursor, day, catalog_review)
    result = {
        "format": "markethub-dated-stock-recovery-run-v1",
        "target_trade_date": day,
        "database": database,
        "mode": "applied" if apply else "checked",
        "changes" if apply else "would_change": counts,
        "factor_continuity": continuity,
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
    if basis is not None:
        result.update(
            adjustment_basis_approval_sha256=basis.approval_sha256,
            adjustment_basis_review_present=basis_exists or apply,
            adjustment_basis_review_written=apply and not basis_exists,
        )
    if approved_values_sha256 is not None:
        result["approved_daily_values_sha256"] = approved_values_sha256
    if catalog_review is not None:
        result.update(
            catalog_release_review_sha256=catalog_review["catalog_release_review_sha256"],
            source_provenance_sha256=catalog_review["source_provenance_sha256"],
            catalog_recovery_review_present=saved_catalog_review is not None or apply,
            catalog_recovery_review_written=apply and saved_catalog_review is None,
        )
    return result


def main() -> int:
    from adjustment_basis import FORMAL_FACTOR_DAY, verify_adjustment_basis

    parser = argparse.ArgumentParser(description=__doc__)
    add_evidence_arguments(parser)
    parser.add_argument("--expect-database", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--adjustment-basis-approval", type=Path, help="independent source review for the target factor basis")
    parser.add_argument("--adjustment-basis-approval-sha256", help="independently retained digest of the factor basis approval")
    parser.add_argument("--catalog-release-review", type=Path, help="formal dated review from the approved catalog and release")
    parser.add_argument("--catalog-release-review-sha256", help="independently retained digest of the formal dated review")
    parser.add_argument("--require-factor-continuity", action="store_true",
                        help="Require an open target session and comparable adjacent prices on the same exchange "
                             "for every target key. Reject disjoint adjusted prices.")
    args = parser.parse_args()
    try:
        require((args.adjustment_basis_approval is None) == (args.adjustment_basis_approval_sha256 is None),
                "supply --adjustment-basis-approval and --adjustment-basis-approval-sha256 together")
        require((args.catalog_release_review is None) == (args.catalog_release_review_sha256 is None),
                "supply --catalog-release-review and --catalog-release-review-sha256 together")
        if args.catalog_release_review is not None:
            require(args.trade_date == FORMAL_FACTOR_DAY and args.adjustment_basis_approval is not None,
                    "formal dated catalog recovery also requires independent adjustment basis approval")
        if args.apply and args.trade_date == FORMAL_FACTOR_DAY and not args.expect_database.endswith("_rehearsal"):
            require(args.adjustment_basis_approval is not None and args.catalog_release_review is not None,
                    "formal dated recovery requires independent adjustment basis and catalog release approvals")
        report, snapshot, facts = prepare_recovery(args)
        basis = None
        if args.adjustment_basis_approval is not None:
            basis = verify_adjustment_basis(args.adjustment_basis_approval, args.adjustment_basis_approval_sha256,
                                            report, facts, args.facts)
        daily, bands = checked_payload(facts)
        catalog_review = None
        if args.catalog_release_review is not None:
            catalog_review = _load_catalog_review(args.catalog_release_review, args.catalog_release_review_sha256,
                                                  report, daily, bands)
        with psycopg.connect(host=config.DB_HOST, port=config.DB_PORT, dbname=config.DB_NAME,
                             user=config.DB_USER, password=config.DB_PASSWORD,
                             connect_timeout=config.DB_CONNECT_TIMEOUT, row_factory=dict_row) as conn:
            result = recover(conn, report, snapshot, daily, bands, args.expect_database, args.apply,
                             require_factor_continuity=args.require_factor_continuity, basis=basis,
                             catalog_review=catalog_review)
        print(json.dumps(result, sort_keys=True))
    except (ScopeError, OSError, KeyError, TypeError, ValueError, OverflowError, psycopg.Error) as error:
        parser.exit(2, f"{parser.prog}: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
