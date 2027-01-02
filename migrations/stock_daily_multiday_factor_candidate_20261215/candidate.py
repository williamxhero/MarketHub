"""Build an offline report for a pinned, multi-session SH/SZ factor candidate.

This module is deliberately independent of the dated recovery writer. It reads
only local, hash-pinned JSON inputs and never connects to a database or publishes
facts. The check tests whether the factor step and raw-price multiplier overlap
at the declared decimal precision. It does not establish source approval.
"""

from __future__ import annotations

import argparse
from datetime import date
from fractions import Fraction
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat


FORMAT = "markethub-multiday-factor-candidate-v1"
EDGE_FORMAT = "markethub-multiday-factor-edge-v1"
# Ordinary listed A-share code families only. In particular, Shanghai 689xxx
# CDRs share the exchange's A-share market but are not A-share securities.
MARKETS = {"SHSE": ("600", "601", "603", "605", "688"),
           "SZSE": ("000", "001", "002", "003", "300", "301", "302")}
SHA = re.compile(r"[a-f0-9]{64}")
NAME = re.compile(r"[A-Za-z0-9_.-]+")


class CandidateError(ValueError):
    """Pinned input is malformed or its declared scope is not closed."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise CandidateError(message)


def _safe_name(name) -> bool:
    return (isinstance(name, str) and "\\" not in name and not name.startswith("/")
            and all(NAME.fullmatch(part) is not None and part not in {".", ".."}
                    for part in name.split("/")))


def _checked_path(directory: Path, name: str) -> Path:
    _require(_safe_name(name), "invalid evidence filename")
    root = directory.absolute()
    path = (root / Path(name)).absolute()
    _require(path.is_relative_to(root), "evidence path escapes its candidate directory")
    if os.name == "nt":
        _require(not str(path).startswith("\\\\"), "network paths are not supported")
    for component in (*reversed(path.parents), path):
        attributes = component.lstat()
        _require(not stat.S_ISLNK(attributes.st_mode)
                 and not (getattr(attributes, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)),
                 f"linked evidence paths are not supported: {name}")
    _require(path.is_file(), f"expected a regular evidence file: {name}")
    return path


def _unique(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, f"duplicate JSON member: {key}")
        result[key] = value
    return result


def _read_pinned(directory: Path, name: str, pin: str) -> tuple[dict, int]:
    _require(_safe_name(name),
             "invalid pinned input filename")
    _require(isinstance(pin, str) and SHA.fullmatch(pin) is not None, "invalid SHA-256 pin")
    path = _checked_path(directory, name)
    raw = path.read_bytes()
    _require(len(raw) <= 128 * 1024 * 1024, f"input too large: {name}")
    _require(sha256(raw).hexdigest() == pin, f"input SHA-256 mismatch: {name}")
    value = json.loads(raw, object_pairs_hook=_unique, parse_float=Fraction, parse_int=Fraction)
    _require(isinstance(value, dict), f"expected JSON object: {name}")
    return value, len(raw)


def _verify_receipt(directory: Path, receipt: dict) -> None:
    _require(isinstance(receipt, dict) and set(receipt) == {"file", "sha256", "bytes"}
             and _safe_name(receipt["file"])
             and isinstance(receipt["sha256"], str) and SHA.fullmatch(receipt["sha256"])
             and type(receipt["bytes"]) is int and receipt["bytes"] > 0,
             "invalid source raw receipt")
    path = _checked_path(directory, receipt["file"])
    raw = path.read_bytes()
    _require(len(raw) == receipt["bytes"] and sha256(raw).hexdigest() == receipt["sha256"],
             f"source receipt size or SHA-256 mismatch: {receipt['file']}")


def _decimal(value, label: str) -> Fraction:
    _require(isinstance(value, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value) is not None,
             f"{label} must be an exact positive decimal string")
    result = Fraction(value)
    _require(result > 0, f"{label} must be positive")
    return result


def _rational(value, label: str) -> Fraction:
    _require(isinstance(value, str), f"{label} must be an exact number string")
    if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        return _decimal(value, label)
    _require(re.fullmatch(r"[1-9][0-9]*/[1-9][0-9]*", value) is not None,
             f"{label} must be an exact positive decimal or fraction")
    result = Fraction(value)
    _require(str(result) == value and result > 0, f"{label} fraction must be positive and reduced")
    return result


def _key(market, code):
    _require(market in MARKETS and isinstance(code, str) and re.fullmatch(r"[0-9]{6}", code),
             "invalid security key")
    _require(code.startswith(MARKETS[market]), f"security outside SH/SZ A-share scope: {market}/{code}")
    return market, code


def _interval(value: Fraction, half_unit: Fraction) -> tuple[Fraction, Fraction]:
    return max(Fraction(0), value - half_unit), value + half_unit


def _overlap(left: tuple[Fraction, Fraction], right: tuple[Fraction, Fraction]) -> bool:
    return max(left[0], right[0]) <= min(left[1], right[1])


def evaluate(manifest_path: Path) -> dict:
    """Evaluate every pinned edge and return a reproducible screening report."""
    manifest_path = manifest_path.absolute()
    manifest_path = _checked_path(manifest_path.parent, manifest_path.name)
    raw_manifest = manifest_path.read_bytes()
    manifest_pin = sha256(raw_manifest).hexdigest()
    manifest = json.loads(raw_manifest, object_pairs_hook=_unique)
    _require(isinstance(manifest, dict) and manifest.get("format") == FORMAT,
             "unsupported candidate manifest")
    required = {
        "format", "scope", "candidate_id", "target_date", "basis_id", "sessions", "source", "definition",
        "anchor", "roster", "listing_anchors", "builder", "validator", "keys", "edges",
    }
    _require(set(manifest) == required, "candidate manifest fields differ from contract")
    _require(manifest["scope"] == ["SHSE", "SZSE"], "candidate scope must be exactly SHSE/SZSE")
    _require(isinstance(manifest["candidate_id"], str) and manifest["candidate_id"].strip(),
             "candidate_id is required")
    _require(isinstance(manifest["target_date"], str), "target_date is required")
    try:
        target_date = date.fromisoformat(manifest["target_date"])
    except ValueError as error:
        raise CandidateError("target_date must be an ISO date") from error
    _require(isinstance(manifest["basis_id"], str) and manifest["basis_id"].strip(),
             "basis_id is required")
    sessions = manifest["sessions"]
    _require(isinstance(sessions, list) and len(sessions) >= 2
             and all(isinstance(item, str) for item in sessions), "at least two explicit sessions are required")
    try:
        parsed_sessions = [date.fromisoformat(item) for item in sessions]
    except ValueError as error:
        raise CandidateError("session dates must be ISO dates") from error
    _require(all(parsed.isoformat() == token for parsed, token in zip(parsed_sessions, sessions))
             and parsed_sessions == sorted(set(parsed_sessions)), "session dates must be unique and ordered")
    _require(target_date.isoformat() == manifest["target_date"] and manifest["target_date"] in sessions,
             "target_date must be one of the declared sessions")
    source, definition, anchor = manifest["source"], manifest["definition"], manifest["anchor"]
    _require(isinstance(source, dict) and set(source) == {"provider", "release", "revision_policy", "raw_receipts"},
             "source must state provider, release, revision policy and raw receipt pins")
    _require(all(isinstance(source[k], str) and source[k].strip()
                 for k in ("provider", "release", "revision_policy")), "source identity is incomplete")
    _require(isinstance(definition, dict) and set(definition) == {"file", "sha256"}
             and SHA.fullmatch(str(definition["sha256"])) is not None, "invalid factor definition pin")
    _require(isinstance(anchor, dict) and set(anchor) == {"file", "sha256"}, "invalid factor anchor inventory")
    keys = manifest["keys"]
    _require(isinstance(keys, list) and bool(keys), "candidate security roster is empty")
    normalized_keys = [_key(item["market"], item["code"]) for item in keys
                       if isinstance(item, dict) and set(item) == {"market", "code"}]
    _require(len(normalized_keys) == len(keys) and len(set(normalized_keys)) == len(keys),
             "candidate security roster contains invalid or duplicate keys")
    key_set = set(normalized_keys)
    roster = manifest["roster"]
    _require(isinstance(roster, dict) and set(roster) == {
        "file", "sha256", "source_file", "source_sha256",
    }, "invalid roster pin")
    roster_document, _ = _read_pinned(manifest_path.parent, roster["file"], roster["sha256"])
    target_daily, _ = _read_pinned(manifest_path.parent, roster["source_file"], roster["source_sha256"])
    _require(set(target_daily) == {"trade_date", "rows"}
             and target_daily["trade_date"] == manifest["target_date"]
             and isinstance(target_daily["rows"], list), "invalid pinned target daily roster source")
    target_keys = []
    for item in target_daily["rows"]:
        _require(isinstance(item, dict) and {"market", "code"} <= item.keys(),
                 "invalid target daily roster row")
        market, code = item["market"], item["code"]
        if isinstance(market, str) and isinstance(code, str) and code.startswith(MARKETS.get(market, ())):
            target_keys.append(_key(market, code))
    _require(len(set(target_keys)) == len(target_keys) and set(target_keys) == key_set,
             "candidate keys differ from the pinned target daily roster source")
    _require(set(roster_document) == {"format", "scope", "keys"}
             and roster_document["format"] == "markethub-multiday-factor-roster-v1"
             and roster_document["scope"] == ["SHSE", "SZSE"]
             and isinstance(roster_document["keys"], list), "invalid pinned candidate roster")
    roster_keys = [_key(item["market"], item["code"]) for item in roster_document["keys"]
                   if isinstance(item, dict) and set(item) == {"market", "code"}]
    _require(len(roster_keys) == len(roster_document["keys"])
             and len(set(roster_keys)) == len(roster_keys)
             and set(roster_keys) == key_set, "candidate keys differ from the pinned roster")
    builder = manifest["builder"]
    _require(isinstance(builder, dict) and set(builder) == {"format", "file", "sha256", "bytes"}
             and builder["format"] == "markethub-multiday-factor-builder-v1", "invalid builder pin")
    _verify_receipt(manifest_path.parent, {"file": builder["file"], "sha256": builder["sha256"],
                                           "bytes": builder["bytes"]})
    validator = manifest["validator"]
    _require(isinstance(validator, dict) and set(validator) == {"file", "sha256", "bytes"},
             "invalid validator pin")
    _verify_receipt(manifest_path.parent, validator)
    edges = manifest["edges"]
    _require(isinstance(edges, list) and len(edges) == len(sessions) - 1,
             "one edge is required for every adjacent declared session pair")
    receipts = source["raw_receipts"]
    _require(isinstance(receipts, list) and len(receipts) >= 2, "source raw receipt inventory is incomplete")
    receipt_pins = set()
    for receipt in receipts:
        _verify_receipt(manifest_path.parent, receipt)
        _require(receipt["sha256"] not in receipt_pins, "duplicate source raw receipt")
        receipt_pins.add(receipt["sha256"])
    listing_inventory = manifest["listing_anchors"]
    _require(isinstance(listing_inventory, dict) and set(listing_inventory) == {"file", "sha256"},
             "invalid listing anchor inventory pin")
    listing_document, _ = _read_pinned(manifest_path.parent, listing_inventory["file"], listing_inventory["sha256"])
    _require(set(listing_document) == {"format", "rows"}
             and listing_document["format"] == "markethub-multiday-factor-listing-anchors-v1"
             and isinstance(listing_document["rows"], list), "invalid listing anchor inventory")
    listing_anchors = {}
    for row in listing_document["rows"]:
        _require(isinstance(row, dict) and set(row) == {
            "market", "code", "listing_date", "factor", "evidence_sha256",
        }, "invalid listing anchor record")
        key = _key(row["market"], row["code"])
        try:
            listing_day = date.fromisoformat(row["listing_date"])
        except (TypeError, ValueError) as error:
            raise CandidateError("listing anchor dates must be ISO dates") from error
        _require(listing_day.isoformat() == row["listing_date"] and listing_day in parsed_sessions
                 and listing_day <= target_date
                 and key in key_set and key not in listing_anchors
                 and row["evidence_sha256"] in receipt_pins,
                 "invalid listing anchor identity, date or receipt")
        _rational(row["factor"], "listing anchor factor")
        listing_anchors[key] = row
    anchor_inventory, _ = _read_pinned(manifest_path.parent, anchor["file"], anchor["sha256"])
    _require(set(anchor_inventory) == {"format", "rows"}
             and anchor_inventory["format"] == "markethub-multiday-factor-anchor-v1"
             and isinstance(anchor_inventory["rows"], list), "invalid factor anchor inventory file")
    anchor_rows = {}
    for row in anchor_inventory["rows"]:
        _require(isinstance(row, dict) and set(row) == {"market", "code", "trade_date", "factor", "raw_sha256"},
                 "invalid per-security factor anchor")
        key = _key(row["market"], row["code"])
        try:
            anchor_day = date.fromisoformat(row["trade_date"])
        except (TypeError, ValueError) as error:
            raise CandidateError("anchor dates must be ISO dates") from error
        _require(anchor_day.isoformat() == row["trade_date"] and anchor_day <= parsed_sessions[-1]
                 and key in key_set and key not in anchor_rows
                 and row["raw_sha256"] in receipt_pins, "unexpected, duplicate or unpinned factor anchor")
        listing = listing_anchors.get(key)
        _require(not listing or row["trade_date"] >= listing["listing_date"],
                 f"factor anchor precedes listing for {key}")
        _rational(row["factor"], "anchor.factor")
        anchor_rows[key] = row
    _require(set(anchor_rows) == key_set, "factor anchors do not cover the candidate roster")
    definition_document, _ = _read_pinned(manifest_path.parent, definition["file"], definition["sha256"])
    _require(set(definition_document) == {"format", "orientation", "formula", "factor_half_unit", "quote_half_unit"}
             and definition_document["format"] == "markethub-multiday-factor-definition-v1"
             and definition_document["orientation"] == "raw_price_multiplier"
             and definition_document["formula"] == "current_factor_over_previous_factor_equals_previous_close_over_current_pre_close",
             "invalid factor definition or rounding policy")
    factor_half_unit = _decimal(definition_document["factor_half_unit"], "definition.factor_half_unit")
    quote_half_unit = _decimal(definition_document["quote_half_unit"], "definition.quote_half_unit")

    previous_to = None
    checked = compatible = traded = reference_only = not_listed = listing_anchor_count = 0
    failures = []
    unresolved = []
    used_receipts = {row["raw_sha256"] for row in anchor_rows.values()}
    # The same observation appears at the end of one edge and start of the next.
    # Compare exact values, not rounded intervals: these are one security-day.
    shared_factor_checks = 0
    last_observation = {}
    matched_anchors = set()
    outside_window = sum(row["trade_date"] < sessions[0] for row in anchor_rows.values())

    def observe(key, day, value):
        nonlocal shared_factor_checks
        prior = last_observation.get(key)
        if prior is not None and prior[0] == day:
            shared_factor_checks += 1
            _require(prior[1] == value, f"inconsistent factor for {key} on {day}")
        listing = listing_anchors.get(key)
        if listing and day == listing["listing_date"]:
            _require(value == _rational(listing["factor"], "listing factor"),
                     f"factor differs from listing anchor for {key} on {day}")
        anchor_row = anchor_rows[key]
        if day == anchor_row["trade_date"]:
            _require(value == _rational(anchor_row["factor"], "anchor.factor"),
                     f"factor anchor mismatch for {key} on {day}")
            matched_anchors.add(key)
        last_observation[key] = (day, value)

    for index, member in enumerate(edges):
        _require(isinstance(member, dict) and set(member) == {"from", "to", "file", "sha256", "raw_sha256"},
                 "invalid adjacent-session edge descriptor")
        start, end = member["from"], member["to"]
        _require((start, end) == (sessions[index], sessions[index + 1]),
                 "edge does not correspond to adjacent declared sessions")
        _require(previous_to is None or start == previous_to, "candidate edges have a date gap or overlap")
        previous_to = end
        raw_refs = member["raw_sha256"]
        _require(isinstance(raw_refs, list) and len(raw_refs) >= 2 and len(set(raw_refs)) == len(raw_refs)
                 and set(raw_refs) <= receipt_pins, "edge references unpinned raw source material")
        used_receipts.update(raw_refs)
        document, _ = _read_pinned(manifest_path.parent, member["file"], member["sha256"])
        _require(set(document) == {"format", "from", "to", "basis_id", "rows"}
                 and document["format"] == EDGE_FORMAT and document["from"] == start and document["to"] == end
                 and document["basis_id"] == manifest["basis_id"]
                 and isinstance(document["rows"], list), f"invalid edge input: {member['file']}")
        observed = {}
        for row in document["rows"]:
            _require(isinstance(row, dict) and {"market", "code", "status"} <= row.keys()
                     and isinstance(row.get("status"), str),
                     f"invalid edge row in {member['file']}")
            key = _key(row["market"], row["code"])
            _require(key in key_set and key not in observed, "edge has an unexpected or duplicate security")
            listing = listing_anchors.get(key)
            if listing is not None and end < listing["listing_date"]:
                _require(row["status"] == "not_listed" and set(row) == {
                    "market", "code", "status", "listing_date", "evidence_sha256",
                } and row["listing_date"] == listing["listing_date"]
                         and row["evidence_sha256"] == listing["evidence_sha256"],
                         "pre-listing edge must be explicitly classified with its listing evidence")
                not_listed += 1
                used_receipts.add(row["evidence_sha256"])
                observed[key] = True
                continue
            if listing is not None and start < listing["listing_date"] == end:
                _require(row["status"] == "listing_anchor" and set(row) == {
                    "market", "code", "status", "listing_date", "evidence_sha256",
                    "current_pre_close", "current_factor",
                } and row["listing_date"] == listing["listing_date"]
                         and row["evidence_sha256"] == listing["evidence_sha256"],
                         "first listed session must bind its original listing anchor")
                factor = _rational(row["current_factor"], "listing current_factor")
                observe(key, end, factor)
                _decimal(row["current_pre_close"], "listing current_pre_close")
                listing_anchor_count += 1
                used_receipts.add(row["evidence_sha256"])
                observed[key] = True
                continue
            if listing is not None:
                _require(not (start < listing["listing_date"] <= end),
                         "listing boundary is not represented by an adjacent declared session")
                _require(start >= listing["listing_date"], "listed-session edge precedes its listing anchor")
            if row["status"] == "unverified_gap":
                _require(set(row) == {"market", "code", "status", "reason", "evidence_sha256"}
                         and isinstance(row["reason"], str) and row["reason"].strip()
                         and row["evidence_sha256"] in receipt_pins,
                         "unverified gap must state a reason and reference pinned evidence")
                unresolved.append({"edge": index, "from": start, "to": end, "market": key[0],
                                   "code": key[1], "reason": row["reason"],
                                   "evidence_sha256": row["evidence_sha256"]})
                observed[key] = True
                continue
            _require(row["status"] in {"traded", "reference_only"} and set(row) == {
                "market", "code", "status", "previous_close", "current_pre_close",
                "previous_factor", "current_factor",
            }, f"invalid traded edge row in {member['file']}")
            traded += int(row["status"] == "traded")
            reference_only += int(row["status"] == "reference_only")
            q_prev = _decimal(row["previous_close"], "previous_close")
            q_pre = _decimal(row["current_pre_close"], "current_pre_close")
            f_prev = _rational(row["previous_factor"], "previous_factor")
            f_current = _rational(row["current_factor"], "current_factor")
            _require(q_prev > quote_half_unit and q_pre > quote_half_unit,
                     "quote precision half-unit must be smaller than both quote values")
            _require(f_prev > factor_half_unit and f_current > factor_half_unit,
                     "factor precision half-unit must be smaller than both factor values")
            observe(key, start, f_prev)
            observe(key, end, f_current)
            price_multiplier = q_prev / q_pre
            factor_multiplier = f_current / f_prev
            price_bounds = (max(Fraction(0), q_prev - quote_half_unit) / (q_pre + quote_half_unit),
                            (q_prev + quote_half_unit) / max(Fraction(1, 10**12), q_pre - quote_half_unit))
            factor_bounds = (_interval(f_current, factor_half_unit)[0]
                             / _interval(f_prev, factor_half_unit)[1],
                             _interval(f_current, factor_half_unit)[1]
                             / _interval(f_prev, factor_half_unit)[0])
            ok = _overlap(price_bounds, factor_bounds)
            checked += 1
            compatible += int(ok)
            if not ok:
                failures.append({"edge": index, "from": start, "to": end,
                                 "market": key[0], "code": key[1],
                                 "raw_price_multiplier": str(price_multiplier),
                                 "factor_multiplier": str(factor_multiplier)})
            observed[key] = True
        missing = sorted(key_set - observed.keys())
        extra = sorted(observed.keys() - key_set)
        _require(not missing and not extra,
                 f"edge roster is incomplete: {start}->{end}, missing={len(missing)}, extra={len(extra)}")

    _require(used_receipts == receipt_pins, "source raw receipt inventory has unused or unreferenced items")
    return {
        "format": "markethub-multiday-factor-candidate-report-v1",
        "manifest_sha256": manifest_pin,
        "candidate_id": manifest["candidate_id"],
        "target_date": manifest["target_date"],
        "builder_sha256": builder["sha256"],
        "validator_sha256": validator["sha256"],
        "executed_validator_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
        "roster_sha256": roster["sha256"],
        "roster_source_sha256": roster["source_sha256"],
        "roster_matches_target_daily": True,
        "roster_authority_attested": False,
        "scope": ["SHSE", "SZSE"],
        "security_count": len(normalized_keys),
        "edge_count": len(edges),
        "shared_factor_checks": shared_factor_checks,
        "checked_security_edges": checked,
        "traded_security_edges": traded,
        "reference_only_security_edges": reference_only,
        "not_listed_security_edges": not_listed,
        "listing_anchor_edges": listing_anchor_count,
        "compatible_security_edges": compatible,
        "incompatible_security_edges": len(failures),
        "unverified_gap_security_edges": len(unresolved),
        "failures": failures,
        "unverified_gaps": unresolved,
        "definition_sha256": definition["sha256"],
        "formula_id": definition_document["formula"],
        "rounding": {"factor_half_unit": str(factor_half_unit), "quote_half_unit": str(quote_half_unit)},
        "anchor": {
            "file_sha256": anchor["sha256"],
            "anchored_securities": len(anchor_rows),
            "matched_in_window": len(matched_anchors),
            "outside_window": outside_window,
            "unobserved_in_window": len(anchor_rows) - outside_window - len(matched_anchors),
        },
        "source_admission": False,
        "production_write": False,
        "database_access": False,
        "publication": False,
        "edge_screen_result": "has_incompatible_edges" if failures else
                              "has_unverified_gaps" if unresolved else "all_observed_edges_compatible",
        "source_release_attested": False,
        "point_in_time_attested": False,
        "limitations": [
            "overlapping rounded-value intervals do not establish source authority or complete action coverage",
            "the declared anchor is recorded but must be independently evidenced and reviewed",
            "source edition, revision policy, use rights and point-in-time availability require independent review",
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = evaluate(args.manifest)
    payload = (json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    args.output.write_bytes(payload)
    print(json.dumps({key: report[key] for key in (
        "candidate_id", "security_count", "edge_count", "checked_security_edges",
        "compatible_security_edges", "incompatible_security_edges", "source_admission", "production_write",
    )}, ensure_ascii=False, sort_keys=True))
    print(f"report_sha256={sha256(payload).hexdigest()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
