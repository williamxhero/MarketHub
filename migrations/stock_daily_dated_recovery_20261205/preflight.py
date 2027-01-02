"""Check a one-day daily recovery roster against reviewed evidence and dated facts.

This entry point prepares the exact roster for an isolated or separately admitted
recovery. It has no database connection or catalogue/publication write path.
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import date
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import stat
from urllib.parse import urlsplit


MARKET_PREFIXES = {
    "SHSE": ("600", "601", "603", "605", "688"),
    "SZSE": ("000", "001", "002", "003", "300", "301", "302"),
}
MARKET_ALIASES = {
    "SHSE": ("SHSE", "SH", "SSE", "XSHG"),
    "SZSE": ("SZSE", "SZ", "XSHE"),
    "BJSE": ("BJSE", "BSE", "BJ", "XBEI", "XBSE", "BEIJING", "北交所", "北京证券交易所"),
    "HKEX": ("HKEX", "HK", "HKSE", "SEHK", "XHKG", "香港", "港股", "港交所", "香港交易所"),
}
HISTORICAL_OUTSIDE = {
    "SHSE": "(689|900)[0-9]{3}",
    "SZSE": "(200|201)[0-9]{3}",
    "BJSE": "(43|83|87|88|92)[0-9]{4}",
    "HKEX": "[0-9]{4,5}",
}
# The original #90 recovery was reviewed against this exact three-market bundle.
HISTORICAL_RECOVERY_PINS = frozenset({
    (
        "2026-11-19",
        "e2156f91dba11b8efe91ab1890d0e686307e99ed769d77a127d2a480b40ae4cb",
        "a1fd232541e3e55fbfbca900e0064f7b1a11437e69f2106d37a297b4a120c109",
        "8c47fd142763efa50394c25bd3b053ef266bf24447fc5ee1c55e6ce009bf9f4a",
    ),
})
AUTHORITY_HOSTS = {
    "SHSE": {"www.sse.com.cn", "static.sse.com.cn", "static.cninfo.com.cn"},
    "SZSE": {"www.szse.cn", "disc.static.szse.cn", "static.cninfo.com.cn"},
}
SHA256 = re.compile(r"[a-f0-9]{64}")
ARTIFACTS = ("daily", "price_bands", "adjustment_factors")
ORDINARY_DRAFT_FORMAT = "markethub-dated-ordinary-ashare-facts-draft-v1"
MAX_BYTES = 40 * 1024 * 1024
# TDX change and percentage change are rounded to four decimal places.
QUOTE_UNIT = Fraction("0.0001")
HALF_QUOTE_UNIT = QUOTE_UNIT / 2
# Archived TDX consideration can be rounded to the nearest whole yuan.
HALF_YUAN = Fraction(1, 2)


class ScopeError(ValueError):
    """The input cannot prove the exact requested recovery scope."""


class FactNumberToken(str):
    """A JSON decimal retained exactly until its market row has been selected."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ScopeError(message)


def unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        require(key not in result, f"duplicate JSON member: {key}")
        result[key] = value
    return result


def require_local_regular_path(path: Path) -> Path:
    if str(path).startswith(("\\\\", "//")):
        raise ScopeError("network or device paths are not supported")
    absolute = path.absolute()
    if os.name == "nt":
        require(re.fullmatch(r"[A-Za-z]:", absolute.drive) is not None,
                "only local drive paths are supported")
        import ctypes

        drive_type = ctypes.windll.kernel32.GetDriveTypeW(str(absolute.anchor))
        # Unknown, disconnected, remote, and device roots cannot establish a
        # local evidence source. Check the root before stat'ing any descendants.
        require(drive_type in {2, 3, 5, 6}, "only local drive paths are supported")
    for component in (*reversed(absolute.parents), absolute):
        attributes = component.lstat()
        require(not stat.S_ISLNK(attributes.st_mode)
                and not (getattr(attributes, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT),
                f"linked input paths are not supported: {path.name}")
    require(stat.S_ISREG(attributes.st_mode), f"expected a regular local file: {path.name}")
    return absolute


def read_verified(path: Path, expected: str, *, size: int | None = None) -> bytes:
    require(isinstance(expected, str) and SHA256.fullmatch(expected) is not None,
            f"invalid SHA-256: {path.name}")
    local_path = require_local_regular_path(path)
    with local_path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    require(len(data) <= MAX_BYTES and (size is None or len(data) == size)
            and sha256(data).hexdigest() == expected, f"size or SHA-256 mismatch: {path.name}")
    return data


def fact_number(token: str) -> float:
    # A fractional share or a value just outside a rounding boundary can
    # otherwise become valid during JSON decoding, before any checks run.
    value = float(token)
    try:
        require(math.isfinite(value) and Decimal(token) == Decimal(str(value)),
                "fact number loses precision on decoding")
    except InvalidOperation as error:
        raise ScopeError("invalid fact number") from error
    return value


def decode_fact_numbers(value):
    if isinstance(value, FactNumberToken):
        return fact_number(value)
    if isinstance(value, dict):
        return {key: decode_fact_numbers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [decode_fact_numbers(item) for item in value]
    return value


def read_json(path: Path, expected: str, *, size: int | None = None, parse_float=float) -> dict:
    result = json.loads(read_verified(path, expected, size=size), object_pairs_hook=unique_object,
                        parse_float=parse_float)
    require(isinstance(result, dict), f"expected a JSON object: {path.name}")
    return result


def child(directory: Path, file_name: str) -> Path:
    require(isinstance(file_name, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", file_name) is not None
            and file_name not in {".", ".."}, "invalid input member name")
    return directory / file_name


def exact_day(value: str) -> date:
    day = date.fromisoformat(value)
    require(day.isoformat() == value, f"invalid date form: {value}")
    return day


def ordinary_a_share(market: object, code: object) -> bool:
    return (
        isinstance(market, str) and market in MARKET_PREFIXES and isinstance(code, str)
        and re.fullmatch(r"[0-9]{6}", code) is not None and code != "000000"
        and code.startswith(MARKET_PREFIXES[market])
    )


def _confirmed_outside(market: object, code: object) -> bool:
    return isinstance(code, str) and any(
        market in MARKET_ALIASES[venue] and re.fullmatch(pattern, code) is not None
        for venue, pattern in HISTORICAL_OUTSIDE.items()
    )


def legacy_scope_sql(market: str, code: str) -> str:
    """Filter known archived security classes. Leave unknown rows for strict validation."""
    outside = []
    for venue, pattern in HISTORICAL_OUTSIDE.items():
        aliases = ", ".join(f"'{alias}'" for alias in MARKET_ALIASES[venue])
        outside.append(f"({market} in ({aliases}) and {code} ~ '^{pattern}$')")
    return "(" + " or ".join(outside) + ") is not true"


def _check_identity_aliases(row: dict, label: str) -> None:
    market, code = row.get("market"), row.get("code")
    aliases = next((group for group in MARKET_ALIASES.values() if market in group), ())
    for field in ("exchange", "stock_market"):
        value = row.get(field)
        if value not in (None, ""):
            require(isinstance(value, str) and value.strip().upper() in aliases,
                    f"conflicting {label} {field}: {market}:{code}")
    ts_code = row.get("ts_code")
    if ts_code not in (None, ""):
        require(isinstance(ts_code, str) and (
            ts_code.strip().upper() == code
            or any(ts_code.strip().upper() in {f"{venue}.{code}", f"{code}.{venue}"} for venue in aliases)
        ), f"conflicting {label} ts_code: {market}:{code}")


def scoped_rows(rows: list[dict], label: str) -> list[dict]:
    """Project pinned historical inputs after checking their original identities."""
    require(isinstance(rows, list), f"{label} is not a row list")
    selected = []
    for row in rows:
        require(isinstance(row, dict), f"invalid {label} row")
        _check_identity_aliases(row, label)
        market, code = row.get("market"), row.get("code")
        if _confirmed_outside(market, code):
            continue
        require(ordinary_a_share(market, code), f"invalid {label} A-share identity: {market}:{code}")
        selected.append(row)
    return selected


def rows_by_key(rows: list[dict], label: str) -> dict[tuple[str, str], dict]:
    require(isinstance(rows, list), f"{label} is not a row list")
    result = {}
    for row in rows:
        require(isinstance(row, dict), f"invalid {label} row")
        market, code = row.get("market"), row.get("code")
        require(ordinary_a_share(market, code), f"invalid {label} A-share identity: {market}:{code}")
        _check_identity_aliases(row, label)
        key = market, code
        require(key not in result, f"duplicate {label} identity: {market}:{code}")
        result[key] = row
    require(len({code for _, code in result}) == len(result), f"ambiguous {label} code across markets")
    return result


def compare_keys(actual: set, expected: set, label: str) -> None:
    if actual != expected:
        missing, extra = sorted(expected - actual), sorted(actual - expected)
        raise ScopeError(f"{label} identity mismatch: missing={len(missing)} {missing[:5]}, "
                         f"extra={len(extra)} {extra[:5]}")


def reviewed_roster(target: date, snapshot: dict, receipt: dict, notice_path: Path) -> tuple[set, set, list]:
    active = set(rows_by_key(snapshot["active"], "active reference"))
    halted = set(rows_by_key(snapshot["halted"], "suspension"))
    controls = rows_by_key(snapshot["controls"], "production comparison")
    events = rows_by_key(receipt["identity_differences"], "notice evidence")
    require(set(controls) == set(events), "notice list differs from the reference comparison")
    require(halted <= active, "a suspended identity is missing from the active reference")
    added, removed = set(), set()
    changes = []
    for key, event in sorted(events.items()):
        market, code = key
        reference = controls[key]["reference"]
        require(reference == event["production_reference"], f"reference state changed: {market}:{code}")
        effective = exact_day(event["effective_date"])
        require(effective <= target, f"notice is not effective by the target date: {market}:{code}")
        url = urlsplit(event["url"])
        require(url.scheme == "https" and url.hostname in AUTHORITY_HOSTS[market]
                and not url.username and not url.password and not url.port and not url.query
                and not url.fragment and url.path.lower().endswith(".pdf"),
                f"unexpected disclosure origin: {market}:{code}")
        size, page = event["bytes"], event["pdf_page"]
        require(type(size) is int and size > 5 and type(page) is int and page > 0,
                f"invalid PDF receipt: {market}:{code}")
        pdf = read_verified(child(notice_path, event["file"]), event["sha256"], size=size)
        require(pdf.startswith(b"%PDF-"), f"invalid PDF header: {market}:{code}")
        action = event["action"]
        if action == "listed":
            require(key not in active and (reference is None or reference["identity_status"] == "provisional"),
                    f"listing conflicts with current authoritative roster: {market}:{code}")
            added.add(key)
        elif action == "delisted":
            require(key in active and key not in halted and reference is not None
                    and reference["identity_status"] == "authoritative",
                    f"delisting cannot remove an unproven baseline identity: {market}:{code}")
            removed.add(key)
        else:
            raise ScopeError(f"unsupported lifecycle event: {action}")
        changes.append({"market": market, "code": code, "action": action,
                        "effective_date": effective.isoformat(), "notice_sha256": event["sha256"]})
    effective_roster = active - removed | added
    require(len({code for _, code in effective_roster}) == len(effective_roster),
            "effective roster contains an ambiguous code across markets")
    return effective_roster, halted, changes


def real_value(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def check_quote_values(daily: dict, bands: dict) -> None:
    for key, band in bands.items():
        upper, lower, status = band["upper_limit"], band["lower_limit"], band["price_band_status"]
        valid = (
            status == "price_limits" and all(real_value(value) for value in (upper, lower)) and 0 < lower < upper
        ) or (status == "no_price_limit" and upper is None and lower is None)
        require(valid and band["source"] == "a_stock_data.tdx_md1", f"invalid price band values: {key}")

    for key, row in daily.items():
        require(row["is_suspended"] is False and type(row["is_st"]) is bool
                and all(real_value(row[col]) and row[col] > 0 for col in
                        ("open", "high", "low", "close", "pre_close", "volume", "amount"))
                and int(row["volume"]) == row["volume"]
                and all(real_value(row[col]) for col in ("change", "pct_chg"))
                and row["low"] <= min(row["open"], row["close"])
                and max(row["open"], row["close"]) <= row["high"], f"invalid daily values: {key}")
        # Bound consideration in CNY using shares. Never infer a scale or
        # reconstruct odd lots from a truncated volume.
        shares = int(row["volume"])
        amount = Fraction(str(row["amount"]))
        require(Fraction(str(row["low"])) * shares - HALF_YUAN <= amount
                <= Fraction(str(row["high"])) * shares + HALF_YUAN,
                f"daily volume and amount disagree with price range: {key}")
        change, pct_chg = Fraction(str(row["change"])), Fraction(str(row["pct_chg"]))
        require(change % QUOTE_UNIT == 0 and pct_chg % QUOTE_UNIT == 0,
                f"daily change or percentage exceeds four decimal places: {key}")
        # Compare against the unrounded price difference, including exact half-unit ties.
        previous = Fraction(str(row["pre_close"]))
        delta = Fraction(str(row["close"])) - previous
        require(abs(change - delta) <= HALF_QUOTE_UNIT
                and abs(pct_chg - delta * 100 / previous) <= HALF_QUOTE_UNIT,
                f"daily change disagrees with closing prices: {key}")
        require(key in bands, f"missing price band: {key}")
        band = bands[key]
        if band["price_band_status"] == "price_limits":
            require(band["lower_limit"] <= row["low"] and row["high"] <= band["upper_limit"],
                    f"daily prices outside price band: {key}")


def _fact_artifact_rows(target: date, directory: Path, kind: str, item: dict) -> list[dict]:
    require(type(item["bytes"]) is int and type(item["row_count"]) is int,
            f"invalid {kind} file receipt")
    file = child(directory, item["file"])
    data = read_json(file, item["sha256"], size=item["bytes"], parse_float=FactNumberToken)
    require(data["trade_date"] == target.isoformat(), f"wrong trade date for {kind}")
    rows = data["rows"]
    require(isinstance(rows, list) and len(rows) == item["row_count"], f"wrong row count for {kind}")
    return rows


def checked_facts(
    target: date, manifest: dict, directory: Path, *, project_legacy: bool = False,
    archived_cdr: dict[str, set[tuple[str, str]]] | None = None,
) -> dict:
    artifacts = manifest["facts"]["input_artifacts"]
    require(set(artifacts) == set(ARTIFACTS), "rehearsal must contain all three fact files")
    facts = {}
    for kind in ARTIFACTS:
        raw_rows = _fact_artifact_rows(target, directory, kind, artifacts[kind])
        selected = scoped_rows(raw_rows, kind) if project_legacy else raw_rows
        if archived_cdr is not None:
            archived_cdr[kind] = {
                ("SHSE", row["code"]) for row in raw_rows
                if row.get("market") == "SHSE" and re.fullmatch(r"689[0-9]{3}", str(row.get("code")))
            }
        rows = {key: decode_fact_numbers(row) for key, row in rows_by_key(selected, kind).items()}
        require(rows, f"no scoped {kind} rows")
        require(all(row.get("trade_date", target.isoformat()) == target.isoformat() for row in rows.values()),
                f"wrong row trade date for {kind}")
        facts[kind] = rows
    check_quote_values(facts["daily"], facts["price_bands"])
    for row in facts["adjustment_factors"].values():
        require(real_value(row["adj_factor"]) and row["adj_factor"] > 0, "invalid adjustment factor")
    tdx_hash = manifest["source_inputs"]["tdx_daily_and_price_band_sha256"]
    require(isinstance(tdx_hash, str) and SHA256.fullmatch(tdx_hash) is not None, "invalid TDX source digest")
    require(all(row["source_evidence_sha256"] == tdx_hash for row in facts["price_bands"].values()),
            "price band source digest differs from the rehearsed archive")
    return facts


# Immutable applied run receipts for historical inspection only. Never extend
# HISTORICAL_RECOVERY_PINS from these or accept a caller-supplied receipt hash.
_ARCHIVED_RUNS = {
    "2026-11-13": "3e87a0bc4cddd928e275d19bbcaa6069de2be01c39e746d3f133d957440408c0",
    "2026-11-16": "080843ed414372b3cb2d7db19964f935c9cf0625d7493eb7704f626f779c1218",
    "2026-11-17": "cc4ad9b9a49f92a8fc9e8672da07a9a3b81a3f1c054aeed56e04efdaa9b2b056",
    "2026-11-18": "9685c84959b60cbd1345945ea7e2e2eab3e6b1b311cb6d990b024f174b02516e",
    "2026-11-19": "d05a0ff52db6ad8b6f695b3dacfc91824737e6c5b70daa984bd99ada5e837a25",
    "2026-11-20": "66f48549b79a83db2d914c8be76e760d34f0c7be2a11d396b027c119948d065c",
    "2026-11-23": "c69ef83cb946f16fcb2e5edb2c91621179089007919ca5d33f6ff31afc5b65fd",
    "2026-11-24": "219b29008f5beb94cc8474f6a56c0996a3fc2adcd9357acb366f2142f482fd7c",
    "2026-11-25": "b8b0fda394727079e11e7a72bdebbab558f5859305978b829d11316779ca40b0",
    "2026-11-26": "7ce4351307c65cff30d110a3a48b7632d4a780ac9cfe97a6eda2390754a49282",
    "2026-11-27": "93dc3c353ea11fdefe3c59323d2a312635b954da5f89558cc284879f1ffa823c",
    "2026-11-30": "4477d3780d26ce3d3d9e3f04a06d89bdcebcd6afaf72ed36c8c9a3fa3d5c15cd",
    "2026-12-01": "1f747c0f2bcccba74798a92bf36a12ec74e74589bc9e2ac04a9a9aaa4640bcb3",
    "2026-12-02": "54fda5cbef15df14208cdbe19bff9de8d3b36edd528d0cf6b82ade4895b86e2a",
    "2026-12-03": "5df4568231f929629fd3b4a0feefcc968681fa68a7d3b47c7480451d45423e7b",
    "2026-12-04": "ff51e51bdad7739c2c55117cc50821f08cf50339dbefe70ee782f7f07009335b",
}


def _verify_applied_run(args: argparse.Namespace, path: Path) -> str:
    pin = _ARCHIVED_RUNS.get(args.trade_date)
    require(pin is not None, "no archived run for this trade date")
    run = read_json(path, pin)
    require(run["format"] == "markethub-dated-stock-recovery-run-v1"
            and run["mode"] == "applied"
            and run["coverage_receipt_written"] is True
            and run["coverage_receipt_present"] is True
            and run["target_trade_date"] == args.trade_date,
            "expected the applied run for this date")
    require(run["reference_sha256"] == args.reference_sha256
            and run["notice_receipt_sha256"] == args.notices_sha256
            and run["fact_rehearsal_sha256"] == args.facts_sha256,
            "evidence does not match the archived run")
    return pin


def prepare_recovery(args: argparse.Namespace) -> tuple[dict, dict, dict]:
    return _prepare_recovery(args, applied_receipt=None)


def _prepare_recovery(
    args: argparse.Namespace, *, applied_receipt: Path | None,
) -> tuple[dict, dict, dict]:
    target = exact_day(args.trade_date)
    run_pin = _verify_applied_run(args, applied_receipt) if applied_receipt is not None else None
    snapshot = read_json(args.reference, args.reference_sha256)
    receipt = read_json(args.notices, args.notices_sha256)
    manifest = read_json(args.facts, args.facts_sha256)
    require(all(doc["target_trade_date"] == args.trade_date for doc in (snapshot, receipt, manifest)),
            "inputs describe a different trade date")
    require(snapshot.get("format") == "markethub-stock-reference-observation-v1"
            and snapshot.get("read_only") is True, "expected a read-only reference observation")
    require(snapshot.get("evidence_receipt_sha256") == args.notices_sha256,
            "reference observation did not reconcile these notices")
    require(receipt.get("catalog_population_complete") is False and receipt.get("production_writes") == 0
            and manifest.get("format") == "markethub-dated-stock-data-rehearsal-v1"
            and manifest.get("production_writes") == 0, "inputs must be scoped recovery evidence")
    project_legacy = run_pin is not None or (
        args.trade_date, args.reference_sha256, args.notices_sha256, args.facts_sha256,
    ) in HISTORICAL_RECOVERY_PINS
    if project_legacy:
        snapshot = {**snapshot, **{key: scoped_rows(snapshot[key], key) for key in ("active", "halted", "controls")}}
        receipt = {**receipt, "identity_differences": scoped_rows(receipt["identity_differences"], "notice evidence")}
    listed, halted, changes = reviewed_roster(target, snapshot, receipt, args.notices.parent)
    archived_cdr = {}
    facts = checked_facts(
        target, manifest, args.facts.parent, project_legacy=project_legacy,
        archived_cdr=archived_cdr if project_legacy else None,
    )
    compare_keys(set(facts["daily"]), listed - halted, "daily")
    compare_keys(set(facts["price_bands"]), listed, "price bands")
    compare_keys(set(facts["adjustment_factors"]), listed - halted, "adjustment factors")
    report = {
        "format": "markethub-dated-stock-reference-scope-v1",
        "target_trade_date": args.trade_date,
        "decision": "ready_for_isolated_replay",
        "reference_sha256": args.reference_sha256,
        "notice_receipt_sha256": args.notices_sha256,
        "fact_rehearsal_sha256": args.facts_sha256,
        "native_release_archive_sha256": manifest["native_release_archive_sha256"],
        "baseline_release": snapshot["release"],
        "scope_counts": {market: {"listed": sum(entry[0] == market for entry in listed),
                                  "halted": sum(entry[0] == market for entry in halted),
                                  "priced": sum(entry[0] == market for entry in listed - halted)}
                         for market in MARKET_PREFIXES},
        "reviewed_changes": changes,
        "archived_cdr_keys": sorted(set.intersection(*archived_cdr.values())) if archived_cdr else [],
        "priced": sorted(listed - halted),
        "suspended": sorted(halted),
        "catalog_authority_granted": False,
        "production_admission": False,
        "production_writes": 0,
    }
    if run_pin is not None:
        report.update(
            format="markethub-archived-stock-review-v1",
            decision="historical_review_only",
            applied_receipt_sha256=run_pin,
        )
    return report, snapshot, facts


def _projection_digest(rows: list) -> str:
    payload = json.dumps(
        rows, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False,
    )
    return sha256(payload.encode("ascii")).hexdigest()


def review_archived_day(args: argparse.Namespace, applied_receipt: Path) -> dict:
    """Compare a pinned historical run without producing a recovery input."""
    require(applied_receipt is not None, "an archived run receipt is required")
    report, _, facts = _prepare_recovery(args, applied_receipt=applied_receipt)
    return {
        key: report[key] for key in (
            "format", "decision", "target_trade_date", "applied_receipt_sha256",
            "reference_sha256", "notice_receipt_sha256", "fact_rehearsal_sha256",
            "native_release_archive_sha256", "baseline_release", "scope_counts",
            "catalog_authority_granted", "production_admission", "production_writes",
        )
    } | {
        "projection_sha256": {
            "listed": _projection_digest(sorted(facts["price_bands"])),
            "halted": _projection_digest(report["suspended"]),
            **{kind: _projection_digest([rows[key] for key in sorted(rows)])
               for kind, rows in facts.items()},
        },
    }


def preflight(args: argparse.Namespace) -> dict:
    report, _, _ = prepare_recovery(args)
    return report


def review_ordinary_facts(args: argparse.Namespace, *, broad: dict | None = None) -> dict:
    """Compare the approved draft with the checked ordinary A-share projection."""
    report, _, projected = prepare_recovery(args)
    require(broad is None or broad == projected, "ordinary draft differs from the verified recovery inputs")
    original = read_json(args.facts, args.facts_sha256)
    draft = read_json(args.ordinary_facts, args.ordinary_facts_sha256)
    require(draft.get("format") == ORDINARY_DRAFT_FORMAT and draft["target_trade_date"] == args.trade_date
            and draft.get("production_admission") is False and draft.get("catalog_population_approved") is False,
            "expected an ordinary A-share draft for this trade date")
    require(draft["original_rehearsal_sha256"] == args.facts_sha256
            and draft["fact_sources"] == original["source_inputs"], "ordinary facts refer to different source evidence")

    directory = args.ordinary_facts.parent
    evidence = directory / "evidence"
    reviewed = read_json(evidence / "ordinary-a-share-verification.json", draft["scope_verification_sha256"])
    require(reviewed["target_trade_date"] == args.trade_date and reviewed.get("production_admission") is False,
            "ordinary scope evidence describes a different date or admission state")
    scope = reviewed["ordinary_a_share_scope"]
    exclusion = draft["excluded_security"]
    require(isinstance(exclusion, dict) and scope["excluded_depositary_receipts"] == [exclusion],
            "ordinary draft exclusion differs from the reviewed scope")
    market, code = exclusion["market"], exclusion["code"]
    require(market == "SHSE" and isinstance(code, str) and re.fullmatch(r"689[0-9]{3}", code) is not None,
            "ordinary scope exclusion is not a Shanghai depositary receipt")
    source = urlsplit(exclusion["source"])
    require(source.scheme == "https" and source.netloc == "www.sse.com.cn"
            and source.path.startswith("/disclosure/announcement/listing/") and not source.query and not source.fragment,
            "unexpected depositary receipt notice origin")
    read_verified(evidence / f"{code}-sse-listing.html", exclusion["sha256"])
    excluded = market, code
    require(excluded in report["archived_cdr_keys"], "depositary receipt is missing from the original broader priced facts")

    manifests = draft["artifacts"]
    require(isinstance(manifests, dict) and set(manifests) == set(ARTIFACTS),
            "ordinary draft must contain all three fact files")
    for kind in ARTIFACTS:
        member, old = manifests[kind], original["facts"]["input_artifacts"][kind]
        require(isinstance(member, dict)
                and (member["input_file"], member["input_sha256"], member["input_rows"])
                == (old["file"], old["sha256"], old["row_count"]),
                f"ordinary {kind} does not identify its checked broader file")
    ordinary = checked_facts(exact_day(args.trade_date), {
        "facts": {"input_artifacts": manifests}, "source_inputs": draft["fact_sources"],
    }, directory)
    for kind, rows in ordinary.items():
        expected = projected[kind]
        compare_keys(set(rows), expected.keys(), f"ordinary {kind}")
        for key, row in rows.items():
            require(json.dumps(row, sort_keys=True) == json.dumps(expected[key], sort_keys=True),
                    f"ordinary {kind} changes a broader fact: {key}")

    listed = set(ordinary["price_bands"])
    halted = sorted(listed - ordinary["daily"].keys())
    roster_pin = sha256(json.dumps(sorted(listed), separators=(",", ":")).encode("ascii")).hexdigest()
    require(roster_pin == draft["roster_sha256"] == scope["reconstructed_market_code_sha256"]
            and len(listed) == scope["reconstructed_total"]
            and Counter(item[0] for item in listed) == scope["reconstructed_market_counts"],
            "ordinary fact identities differ from the reviewed listing scope")
    totals = {kind: len(rows) for kind, rows in ordinary.items()}
    require(totals == draft["totals"] and [list(item) for item in halted] == draft["unpriced_listed_securities"],
            "ordinary draft summary differs from the verified facts")
    return {
        "format": "markethub-dated-ordinary-ashare-facts-review-v1",
        "target_trade_date": args.trade_date,
        "decision": "ordinary_facts_verified_for_review",
        "reference_sha256": args.reference_sha256,
        "notice_receipt_sha256": args.notices_sha256,
        "fact_rehearsal_sha256": args.facts_sha256,
        "ordinary_facts_sha256": args.ordinary_facts_sha256,
        "ordinary_scope_sha256": draft["scope_verification_sha256"],
        "roster_sha256": roster_pin,
        "excluded_security": exclusion,
        "scope_counts": totals,
        "unpriced_listed_securities": [list(key) for key in halted],
        "catalog_authority_granted": False,
        "production_admission": False,
        "production_writes": 0,
    }


def add_evidence_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--trade-date", required=True)
    for argument in ("reference", "notices", "facts"):
        parser.add_argument("--" + argument, type=Path, required=True)
        parser.add_argument("--" + argument + "-sha256", required=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    add_evidence_arguments(parser)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--applied-receipt", type=Path,
                      help="inspect a pinned historical run (read only)")
    mode.add_argument("--ordinary-facts", type=Path,
                      help="review an ordinary A-share draft alongside the broader files")
    parser.add_argument("--ordinary-facts-sha256", help="expected digest of the ordinary A-share draft manifest")
    args = parser.parse_args()
    try:
        require((args.ordinary_facts is None) == (args.ordinary_facts_sha256 is None),
                "ordinary facts path and SHA-256 must be supplied together")
        if args.applied_receipt is not None:
            result = review_archived_day(args, args.applied_receipt)
        else:
            result = preflight(args) if args.ordinary_facts is None else review_ordinary_facts(args)
        print(json.dumps(result, sort_keys=True))
    except (OSError, TypeError, KeyError, ValueError, OverflowError) as error:
        parser.exit(2, f"{parser.prog}: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
