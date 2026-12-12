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


MARKET_PREFIXES = {"SHSE": ("6",), "SZSE": ("0", "3")}
HISTORICAL_BEIJING_MARKETS = ("BJSE", "BSE", "BJ")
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


def scoped_rows(rows: list[dict], label: str) -> list[dict]:
    """Project historical inputs without letting excluded rows affect scope checks."""
    require(isinstance(rows, list), f"{label} is not a row list")
    require(all(isinstance(row, dict) for row in rows), f"invalid {label} row")
    return [row for row in rows if row.get("market") not in HISTORICAL_BEIJING_MARKETS]


def rows_by_key(rows: list[dict], label: str) -> dict[tuple[str, str], dict]:
    require(isinstance(rows, list), f"{label} is not a row list")
    result = {}
    for row in rows:
        require(isinstance(row, dict), f"invalid {label} row")
        market, code = row.get("market"), row.get("code")
        require(isinstance(market, str) and market in MARKET_PREFIXES and isinstance(code, str)
                and re.fullmatch(r"[0-9]{6}", code) is not None and code != "000000",
                f"invalid {label} A-share identity")
        require(code.startswith(MARKET_PREFIXES[market]), f"invalid {label} stock market or code: {market}:{code}")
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


def checked_facts(target: date, manifest: dict, directory: Path, *, project_legacy: bool = False) -> dict:
    artifacts = manifest["facts"]["input_artifacts"]
    require(set(artifacts) == set(ARTIFACTS), "rehearsal must contain all three fact files")
    facts = {}
    for kind in ARTIFACTS:
        item = artifacts[kind]
        require(type(item["bytes"]) is int and type(item["row_count"]) is int,
                f"invalid {kind} file receipt")
        file = child(directory, item["file"])
        data = read_json(file, item["sha256"], size=item["bytes"], parse_float=FactNumberToken)
        require(data["trade_date"] == target.isoformat(), f"wrong trade date for {kind}")
        raw_rows = data["rows"]
        require(isinstance(raw_rows, list) and len(raw_rows) == item["row_count"], f"wrong row count for {kind}")
        selected = scoped_rows(raw_rows, kind) if project_legacy else raw_rows
        rows = rows_by_key(decode_fact_numbers(selected), kind)
        require(rows, f"no scoped {kind} rows")
        require(all(row.get("trade_date", data["trade_date"]) == data["trade_date"] for row in rows.values()),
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


def prepare_recovery(args: argparse.Namespace) -> tuple[dict, dict, dict]:
    target = exact_day(args.trade_date)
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
    snapshot = {**snapshot, **{key: scoped_rows(snapshot[key], key) for key in ("active", "halted", "controls")}}
    receipt = {**receipt, "identity_differences": scoped_rows(receipt["identity_differences"], "notice evidence")}
    listed, halted, changes = reviewed_roster(target, snapshot, receipt, args.notices.parent)
    facts = checked_facts(target, manifest, args.facts.parent, project_legacy=True)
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
        "priced": sorted(listed - halted),
        "suspended": sorted(halted),
        "catalog_authority_granted": False,
        "production_admission": False,
        "production_writes": 0,
    }
    return report, snapshot, facts


def preflight(args: argparse.Namespace) -> dict:
    report, _, _ = prepare_recovery(args)
    return report


def review_ordinary_facts(args: argparse.Namespace, *, broad: dict | None = None) -> dict:
    """Verify the ordinary A-share projection of a checked broader recovery."""
    if broad is None:
        _, _, broad = prepare_recovery(args)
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
    require(all(excluded in rows for rows in broad.values()),
            "depositary receipt is missing from the broader priced facts")

    manifests = draft["artifacts"]
    require(isinstance(manifests, dict) and set(manifests) == set(ARTIFACTS),
            "ordinary draft must contain all three fact files")
    for kind in ARTIFACTS:
        projected, old = manifests[kind], original["facts"]["input_artifacts"][kind]
        require(isinstance(projected, dict)
                and (projected["input_file"], projected["input_sha256"], projected["input_rows"])
                == (old["file"], old["sha256"], old["row_count"]),
                f"ordinary {kind} does not identify its checked broader file")
    ordinary = checked_facts(exact_day(args.trade_date), {
        "facts": {"input_artifacts": manifests}, "source_inputs": draft["fact_sources"],
    }, directory)
    for kind, rows in ordinary.items():
        expected = broad[kind]
        compare_keys(set(rows), expected.keys() - {excluded}, f"ordinary {kind}")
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
    parser.add_argument("--ordinary-facts", type=Path, help="review an ordinary A-share draft alongside the broader files")
    parser.add_argument("--ordinary-facts-sha256", help="expected digest of the ordinary A-share draft manifest")
    args = parser.parse_args()
    try:
        require((args.ordinary_facts is None) == (args.ordinary_facts_sha256 is None),
                "ordinary facts path and SHA-256 must be supplied together")
        result = preflight(args) if args.ordinary_facts is None else review_ordinary_facts(args)
        print(json.dumps(result, sort_keys=True))
    except (OSError, TypeError, KeyError, ValueError, OverflowError) as error:
        parser.exit(2, f"{parser.prog}: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
