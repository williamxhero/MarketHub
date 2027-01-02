"""Automatically reconcile dated A-share evidence and verify release bindings."""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
from ipaddress import ip_address
import io
import json
import os
from pathlib import Path
import re
import stat
import tarfile
import unicodedata


MARKETS = ("SHSE", "SZSE")
STATUSES = ("L", "P", "D")
SCOPE = "cn-a-share-listing-status"
APPROVAL_FORMAT = "markethub-catalog-authority-approval-v2"
RELEASE_APPROVAL_FORMAT = "markethub-catalog-release-approval-v3"
SNAPSHOT_FORMAT = "markethub-catalog-authority-snapshot-v2"
EVENT_FORMAT = "markethub-catalog-authority-events-v2"
TRANSFER_FORMAT = "markethub-catalog-authority-transfer-v2"
ORIGINALS_INDEX_FORMAT = "markethub-catalog-originals-index-v1"
ORIGINALS_REVIEW_FORMAT = "markethub-catalog-originals-review-v1"
CUTOFF_ID = "asia-shanghai-1530"
EQUITY_CODE_RANGES = {
    "SHSE": (
        ("600000", "600999"), ("601000", "601999"), ("603000", "603999"),
        ("605000", "605999"), ("688000", "688999"),
    ),
    "SZSE": (("000001", "000999"), ("001200", "004999"), ("300000", "309799")),
    # Include the ordinary equity ranges in use before the 92-series migration.
    "BJSE": (("430000", "439999"), ("830000", "839999"), ("870000", "888999"), ("920000", "929999")),
}
SHANGHAI = timezone(timedelta(hours=8))
SELECTED_TIER_OPENING = date(2020, 7, 27)
BEIJING_OPENING = date(2021, 11, 15)
REVIEW_FIELDS = {"source_and_normalization", "a_share_eligibility", "formal_listing_suspension", "cutoff_coverage"}
NO_GO = 20

# Transition rules keep legal suspension of listing separate from a trading halt.
TRANSITIONS = {
    "list": (None, "L"),
    "bse_selected_tier_migration": (None, "L"),
    "relist": ("D", "L"),
    "replace_issuer": ("D", "L"),
    "suspend_listing": ("L", "P"),
    "resume_listing": ("P", "L"),
    "enter_delisting_period": ("P", "L"),
}
_CODE = re.compile(r"[0-9]{6}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_GIT_COMMIT = re.compile(r"[0-9a-f]{40}")
RELEASE_INPUTS = {"market_hub_commit", "quote_mux_commit", "quote_mux_packages_commit"}
REVIEWER_MEMBER = "MarketHub/migrations/stock_catalog_authority_v2/lifecycle_review.py"
ARCHIVE_VERIFIER_MEMBER = "MarketHub/scripts/local/verify_release_archive.py"
REHEARSAL_SCHEMA_MEMBER = "MarketHub/migrations/stock_catalog_authority_v2/rehearsal.sql"
DATED_REHEARSAL_SCHEMA_MEMBER = "MarketHub/migrations/stock_catalog_authority_v2/dated_rehearsal.sql"
CATALOG_PUBLISHER_MEMBER = "MarketHub/services/markethub_api/src/services/stock_catalog_publication.py"
ORDINARY_PREFLIGHT_MEMBER = "MarketHub/migrations/stock_daily_dated_recovery_20261205/preflight.py"
ORDINARY_RECOVERY_MEMBER = "MarketHub/migrations/stock_daily_dated_recovery_20261205/recover.py"
ORDINARY_ADJUSTMENT_BASIS_MEMBER = "MarketHub/migrations/stock_daily_dated_recovery_20261205/adjustment_basis.py"
ORDINARY_EXPORT_MEMBER = "MarketHub/migrations/stock_daily_dated_recovery_20261205/publish_impl.py"
ORDINARY_EXPORT_BOOTSTRAP_MEMBER = "MarketHub/migrations/stock_daily_dated_recovery_20261205/publish.py"
FORMAL_DATED_RECOVERY_DAY = date(2026, 11, 19)
ORDINARY_REVIEW_FORMAT = "markethub-dated-ordinary-ashare-facts-review-v1"
REHEARSAL_DSN_ENV = "MARKETHUB_CATALOG_V2_REHEARSAL_DSN"
PROVIDER_ROOT = "QuoteMux_Packages/packages/exchange_official/"
RELEASE_MEMBERS = {
    REVIEWER_MEMBER,
    ARCHIVE_VERIFIER_MEMBER,
    REHEARSAL_SCHEMA_MEMBER,
    "MarketHub/install_markethub.py",
    "MarketHub/scripts/local/deploy_yosef_server.ps1",
    ORDINARY_EXPORT_BOOTSTRAP_MEMBER,
    PROVIDER_ROOT + "quotemux_package.json",
}


class EvidenceError(ValueError):
    """An approved source receipt is absent, inconsistent or out of scope."""


@dataclass(frozen=True)
class Security:
    code: str
    name: str
    status: str
    listed_date: str
    delisted_date: str | None = None
    venue_entry_date: str | None = None
    current_issuer_listed_date: str | None = None
    in_delisting_period: bool = False  # Replay only, never part of a membership row.


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise EvidenceError(f"duplicate JSON member {key}")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise EvidenceError(f"invalid JSON constant {value}")


def _members(value: object, keys: set[str], context: str) -> dict:
    if not isinstance(value, dict) or set(value) != keys:
        raise EvidenceError(f"{context} requires exactly these fields: {', '.join(sorted(keys))}")
    return value


def _list(value: object, context: str) -> list:
    if not isinstance(value, list):
        raise EvidenceError(f"{context} must be an array")
    return value


def _text(value: object, context: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise EvidenceError(f"{context} must be nonempty text")
    return value.strip()


def _security_name(value: object, code: str) -> str:
    if not isinstance(value, str) or value.strip() in ("", "-"):
        raise EvidenceError(f"{code} security name is missing or a placeholder")
    # Check the original text before strip() can hide boundary controls or line breaks.
    if "\ufffd" in value or any(unicodedata.category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for char in value):
        raise EvidenceError(f"{code} security name contains invalid characters")
    return value.strip()


def _day(value: object, context: str) -> date:
    text = _text(value, context)
    try:
        day = date.fromisoformat(text)
    except ValueError as exc:
        raise EvidenceError(f"{context} must be an ISO calendar date") from exc
    if day.isoformat() != value:
        raise EvidenceError(f"{context} must be an ISO calendar date")
    return day


def _utc(value: object, context: str) -> datetime:
    text = _text(value, context)
    # fromisoformat truncates sub-microsecond digits and can silently treat
    # fractional offsets under one second as UTC. Check precision first.
    if not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
        r"(?:\.[0-9]{1,6}0*)?(?:Z|\+00:00)",
        text,
    ):
        raise EvidenceError(f"{context} must be an ISO UTC timestamp")
    try:
        return datetime.fromisoformat(text)
    except ValueError as exc:
        raise EvidenceError(f"{context} must be an ISO UTC timestamp") from exc


def _cutoff(day: date) -> datetime:
    return datetime.combine(day, time(15, 30), tzinfo=SHANGHAI)


def _digest(value: object, context: str) -> str:
    if not isinstance(value, str) or _SHA256.fullmatch(value) is None:
        raise EvidenceError(f"{context} must be a lowercase SHA-256 digest")
    return value


def _code(value: object, market: str) -> str:
    if not isinstance(value, str) or _CODE.fullmatch(value) is None or value == "000000":
        raise EvidenceError(f"invalid A-share code {value!r}")
    if not any(first <= value <= last for first, last in EQUITY_CODE_RANGES[market]):
        raise EvidenceError(f"{market} code {value} is outside the market's A-share equity ranges")
    return value


def _check_instrument(value: object) -> None:
    if value != "a_share_equity":
        raise EvidenceError("instrument type must be a_share_equity")


def _pinned_bytes(path: Path, pin: str, *, expected_size: int | None = None) -> bytes:
    max_bytes = 32 * 1024 * 1024
    try:
        info = path.lstat()
    except OSError as exc:
        raise EvidenceError(f"missing or unreadable pinned evidence: {path.name}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise EvidenceError(f"missing or non-regular pinned evidence: {path.name}")
    try:
        with path.open("rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise EvidenceError(f"pinned evidence changed while opening: {path.name}")
            if expected_size is not None and os.fstat(handle.fileno()).st_size != expected_size:
                raise EvidenceError(f"evidence size differs: {path.name}")
            payload = handle.read((max_bytes if expected_size is None else expected_size) + 1)
    except OSError as exc:
        raise EvidenceError(f"cannot read pinned evidence: {path.name}") from exc
    size_matches = len(payload) <= max_bytes if expected_size is None else len(payload) == expected_size
    if not size_matches or sha256(payload).hexdigest() != pin:
        raise EvidenceError(f"evidence digest or size differs: {path.name}")
    return payload


def _read_pinned(path: Path, pin: str, *, direct_local: bool = False) -> object:
    if direct_local:
        path = _local_evidence(path.parent, path.name)
    try:
        return json.loads(_pinned_bytes(path, pin), object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except EvidenceError:
        raise
    except (ValueError, RecursionError) as exc:
        raise EvidenceError(f"invalid JSON in {path.name}") from exc


def _check_receipt(
    doc: dict, market: str, format_id: str, directory: Path, *, verify_opaque_source: bool,
) -> None:
    if doc["format"] != format_id or doc["scope"] != SCOPE or doc["market"] != market:
        raise EvidenceError(f"{market} evidence format or scope differs")
    if doc["complete"] is not True:
        raise EvidenceError(f"{market} source has no explicit completeness declaration")
    _text(doc["source"], "evidence source")
    pin = _digest(doc["source_evidence_sha256"], "underlying source evidence")
    if verify_opaque_source:
        _pinned_bytes(directory / f"{pin}.evidence", pin)


def _local_evidence(directory: Path, name: str) -> Path:
    path = directory / name
    try:
        info = path.lstat()
    except OSError as exc:
        raise EvidenceError(f"cannot resolve dated source evidence: {name}") from exc
    if (not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise EvidenceError(f"dated source evidence must be a direct local file: {name}")
    return path


def _reject_live_original(payload: bytes, pin: str) -> None:
    def check_markers(pairs: list[tuple[str, object]]) -> None:
        for key, value in pairs:
            if ((key == "historical_coverage_verified" and value is False)
                    or (key == "format" and value == "qr791-listing-suspension-observation-v1")):
                raise EvidenceError(f"unverified observation cannot serve as dated source original: {pin}")
            if ((key == "format_version" and value == "exchange-official-stock-authority-capture-v1")
                    or (key == "observation_kind" and value == "bounded_paged_observation_not_atomic_source_snapshot")):
                raise EvidenceError(f"live directory manifest cannot serve as dated source original: {pin}")
        fields = dict(pairs)
        live_sse = fields.get("sqlId") == "COMMON_SSE_CP_GPJCTPZ_GPLB_GP_L" and "pageHelp" in fields
        live_szse = (
            fields.get("catalogid") in ("1110", "1793_ssgs")
            and fields.get("tabkey") in ("tab1", "tab2")
            and {"pageno", "pagecount", "recordcount"} <= fields.keys()
        )
        if live_sse or live_szse:
            raise EvidenceError(f"live directory response page cannot serve as dated source original: {pin}")

    try:
        json.loads(payload, object_pairs_hook=check_markers)
    except EvidenceError:
        raise
    except RecursionError as exc:
        raise EvidenceError(f"dated source original is too deeply nested to inspect: {pin}") from exc
    except ValueError:
        # Original documents can use other formats, including PDF.
        pass


def _receipt_payload(doc: dict) -> dict:
    return {key: value for key, value in doc.items() if key != "source_evidence_sha256"}


def _verify_source_originals(
    doc: dict, receipt_pin: str, directory: Path, expected_rows: dict[str, list[dict]], source_indexes: dict[str, str],
) -> None:
    index_pin = _digest(doc["source_evidence_sha256"], "underlying source evidence")
    index = _members(_read_pinned(directory / f"{index_pin}.evidence", index_pin, direct_local=True), {
        "format", "receipt_payload_sha256", "originals", "bindings",
    }, "dated source evidence index")
    if index["format"] != ORIGINALS_INDEX_FORMAT:
        raise EvidenceError("invalid dated source evidence index format")
    if _digest(index["receipt_payload_sha256"], "indexed receipt payload") != _canonical_sha256(_receipt_payload(doc)):
        raise EvidenceError("dated source evidence index belongs to a different receipt payload")

    originals = index["originals"]
    if not isinstance(originals, dict):
        raise EvidenceError("dated source originals must map digests to byte sizes")
    for pin, size in originals.items():
        _digest(pin, "source original")
        if type(size) is not int or size < 1:
            raise EvidenceError("source original size must be a positive integer")

    bindings = _members(index["bindings"], set(expected_rows), "dated source evidence bindings")
    used_originals = set()
    for partition, rows in expected_rows.items():
        binding = _members(bindings[partition], {"coverage", "rows"}, f"{partition} source binding")
        coverage = [
            _digest(pin, f"{partition} coverage original")
            for pin in _list(binding["coverage"], f"{partition} coverage originals")
        ]
        if not coverage or len(coverage) != len(set(coverage)) or not set(coverage) <= originals.keys():
            raise EvidenceError(f"{partition} coverage requires unique indexed source originals")
        used_originals.update(coverage)

        row_digests = []
        for entry in _list(binding["rows"], f"{partition} source row bindings"):
            item = _members(entry, {"row_sha256", "refs"}, f"{partition} source row binding")
            row_pin = _digest(item["row_sha256"], f"{partition} normalized row")
            row_digests.append(row_pin)
            refs = _list(item["refs"], f"{partition} source row references")
            if not refs:
                raise EvidenceError(f"{partition} source row requires an original and a locator")
            seen_refs = set()
            for ref in refs:
                pointer = _members(ref, {"sha256", "locator"}, f"{partition} source row reference")
                pin = _digest(pointer["sha256"], f"{partition} row original")
                locator = _text(pointer["locator"], f"{partition} original locator")
                if pin not in originals or (pin, locator) in seen_refs:
                    raise EvidenceError(f"{partition} source row requires unique references to indexed originals")
                seen_refs.add((pin, locator))
                used_originals.add(pin)
        if row_digests != [_canonical_sha256(row) for row in rows]:
            raise EvidenceError(f"{partition} source evidence does not bind exactly the normalized rows")

    if used_originals != originals.keys():
        raise EvidenceError("dated source evidence index declares unused originals")
    for pin, size in originals.items():
        path = _local_evidence(directory, f"{pin}.raw")
        _reject_live_original(_pinned_bytes(path, pin, expected_size=size), pin)
    if receipt_pin in source_indexes:
        raise EvidenceError("dated catalog repeats a source receipt")
    source_indexes[receipt_pin] = index_pin


def _check_cutoff(doc: dict, day: date) -> None:
    cutoff = _utc(doc["complete_through_utc"], "approved receipt cutoff")
    observation = _utc(doc["observed_at_utc"], "receipt observation time")
    if cutoff != _cutoff(day) or observation < cutoff:
        raise EvidenceError("receipt coverage must reach the approved exchange-local cutoff before observation")


def _first_venue_date(market: str, recorded: date) -> date:
    return max(recorded, BEIJING_OPENING) if market == "BJSE" else recorded


def _check_beijing_opening_migration(market: str, listed: date, entry: date) -> None:
    if market != "BJSE" or entry != BEIJING_OPENING or not SELECTED_TIER_OPENING <= listed < entry:
        raise EvidenceError("invalid Beijing opening migration dates or market")


def _snapshot(
    path: Path, pin: str, market: str, target: date, *, source_indexes: dict[str, str] | None = None,
) -> tuple[date, dict[str, Security]]:
    doc = _members(_read_pinned(path, pin, direct_local=source_indexes is not None), {
        "format", "scope", "market", "source", "source_evidence_sha256", "as_of",
        "complete", "partitions", "complete_through_utc", "observed_at_utc",
    }, f"{market} snapshot")
    _check_receipt(doc, market, SNAPSHOT_FORMAT, path.parent, verify_opaque_source=source_indexes is None)
    as_of = _day(doc["as_of"], "snapshot as_of")
    _check_cutoff(doc, as_of)
    if as_of > target:
        raise EvidenceError(f"snapshot {as_of} was effective after target {target}")

    partitions = _members(doc["partitions"], set(STATUSES), "snapshot L/P/D partitions")
    securities = {}
    for status in STATUSES:
        partition = _members(partitions[status], {"count", "rows"}, f"{status} partition")
        rows = _list(partition["rows"], f"{status} rows")
        if type(partition["count"]) is not int or partition["count"] != len(rows):
            raise EvidenceError(f"{status} partition count differs from its rows")
        for row in rows:
            fields = {"code", "name", "listed_date", "delisted_date", "instrument_type"}
            if isinstance(row, dict):
                fields.update(row.keys() & {"venue_entry_date", "current_issuer_listed_date"})
            item = _members(row, fields, f"{status} stock")
            _check_instrument(item["instrument_type"])
            code = _code(item["code"], market)
            if code in securities:
                raise EvidenceError(f"duplicate or conflicting snapshot status for {code}")
            listed = _day(item["listed_date"], "listed_date")
            entry = None
            if "venue_entry_date" in item:
                entry = _day(item["venue_entry_date"], "venue_entry_date")
            if entry is not None or (market == "BJSE" and listed < BEIJING_OPENING):
                _check_beijing_opening_migration(market, listed, entry or BEIJING_OPENING)
            if market == "BJSE" and as_of < BEIJING_OPENING:
                raise EvidenceError(f"{code} occurs before the Beijing exchange opened")
            venue_start = _first_venue_date(market, entry or listed)
            if venue_start > as_of:
                raise EvidenceError(f"{code} listed after the snapshot date")
            issuer_listed = None
            if "current_issuer_listed_date" in item:
                issuer_listed = _day(item["current_issuer_listed_date"], "current issuer listed date")
                if not venue_start < issuer_listed <= as_of:
                    raise EvidenceError(f"{code} current issuer listed date contradicts the snapshot")
            delisted = None
            if status == "D":
                delisted = _day(item["delisted_date"], "delisted_date")
                if not (issuer_listed or venue_start) <= delisted <= as_of:
                    raise EvidenceError(f"{code} delisting date contradicts the snapshot")
            elif item["delisted_date"] is not None:
                raise EvidenceError(f"{code} has a delisting date in the {status} partition")
            securities[code] = Security(
                code, _security_name(item["name"], code), status, listed.isoformat(),
                delisted.isoformat() if delisted is not None else None,
                entry.isoformat() if entry is not None else None,
                issuer_listed.isoformat() if issuer_listed is not None else None,
            )
    if source_indexes is not None:
        _verify_source_originals(
            doc, pin, path.parent, {status: partitions[status]["rows"] for status in STATUSES}, source_indexes,
        )
    return as_of, securities


def _apply_event(securities: dict[str, Security], item: dict, effective_on: date, market: str) -> None:
    code = _code(item["code"], market)
    stock = securities.get(code)
    status = stock.status if stock is not None else None
    action = item["action"]
    if action in TRANSITIONS:
        required, next_status = TRANSITIONS[action]
        if status != required:
            raise EvidenceError(f"{action} is incompatible with status {status} for {code}")
        if action == "suspend_listing" and stock is not None and stock.in_delisting_period:
            raise EvidenceError(f"cannot suspend listing during the delisting period for {code}")
        if action in ("list", "relist", "bse_selected_tier_migration"):
            _check_instrument(item["instrument_type"])
            name = _security_name(item["name"], code)
            if action == "bse_selected_tier_migration":
                listed = _day(item["selected_tier_listed_date"], "selected_tier_listed_date")
                _check_beijing_opening_migration(market, listed, effective_on)
                securities[code] = Security(code, name, next_status, listed.isoformat(),
                                            venue_entry_date=effective_on.isoformat())
            else:
                if market == "BJSE" and effective_on < BEIJING_OPENING:
                    raise EvidenceError(f"{code} occurs before the Beijing exchange opened")
                securities[code] = Security(code, name, next_status, effective_on.isoformat())
        elif action == "replace_issuer" and stock is not None:
            _check_instrument(item["instrument_type"])
            name = _security_name(item["name"], code)
            previous_exit = _day(item["previous_issuer_delisted_date"], "predecessor delisting date")
            if stock.delisted_date != previous_exit.isoformat():
                raise EvidenceError(f"predecessor delisting date does not match the history for {code}")
            venue_start = _first_venue_date(market, date.fromisoformat(stock.venue_entry_date or stock.listed_date))
            if effective_on <= venue_start or effective_on < previous_exit:
                raise EvidenceError(f"successor issuer listing precedes the confirmed code history for {code}")
            securities[code] = replace(stock, name=name, status=next_status, delisted_date=None,
                                        current_issuer_listed_date=effective_on.isoformat())
        elif stock is not None:
            securities[code] = replace(stock, status=next_status, in_delisting_period=action == "enter_delisting_period")
    elif stock is not None and status in ("L", "P"):
        if action == "terminate":
            securities[code] = replace(stock, status="D", delisted_date=effective_on.isoformat(),
                                       in_delisting_period=False)
        elif action == "rename":
            new_name = _security_name(item["name"], code)
            if stock.name == new_name:
                raise EvidenceError(f"rename does not change the name for {code}")
            securities[code] = replace(stock, name=new_name)
        elif action == "change_code":
            new_code = _code(item["new_code"], market)
            if new_code in securities:
                raise EvidenceError(f"code change for {code} conflicts with {new_code}")
            securities[new_code] = replace(stock, code=new_code)
            del securities[code]
    else:
        raise EvidenceError(f"{action} is incompatible with status {status} for {code}")


def _replay_segment(
    path: Path, pin: str, market: str, start: date, target: date,
    securities: dict[str, Security], event_ids: set[str], *, source_indexes: dict[str, str] | None = None,
) -> date:
    doc = _members(_read_pinned(path, pin, direct_local=source_indexes is not None), {
        "format", "scope", "market", "source", "source_evidence_sha256", "from_exclusive",
        "through", "complete", "count", "events", "complete_through_utc", "observed_at_utc",
    }, f"{market} lifecycle segment")
    _check_receipt(doc, market, EVENT_FORMAT, path.parent, verify_opaque_source=source_indexes is None)
    begins = _day(doc["from_exclusive"], "event coverage start")
    through = _day(doc["through"], "event coverage end")
    _check_cutoff(doc, through)
    if begins != start or not start < through <= target:
        raise EvidenceError(f"event coverage gap, overlap or target overrun: ({begins}, {through}]")
    events = _list(doc["events"], "lifecycle events")
    if type(doc["count"]) is not int or doc["count"] != len(events):
        raise EvidenceError("event segment count differs from its rows")
    order = (_cutoff(start), 0)
    fields = {
        "list": {"name", "instrument_type"}, "relist": {"name", "instrument_type"},
        "replace_issuer": {"name", "instrument_type", "previous_issuer_delisted_date"},
        "bse_selected_tier_migration": {"name", "instrument_type", "selected_tier_listed_date"},
        "suspend_listing": set(), "resume_listing": set(), "enter_delisting_period": set(),
        "terminate": set(), "rename": {"name"}, "change_code": {"new_code"},
    }
    for event in events:
        action = event.get("action") if isinstance(event, dict) else None
        if not isinstance(action, str) or action not in fields:
            raise EvidenceError(f"unsupported listing lifecycle event {action!r}")
        required = {"code", "effective_at_utc", "sequence", "source_event_id", "action"}
        item = _members(event, required | fields[action], "lifecycle event")
        instant = _utc(item["effective_at_utc"], "event effective time")
        sequence = item["sequence"]
        if type(sequence) is not int or sequence < 1 or not _cutoff(start) < instant <= _cutoff(through):
            raise EvidenceError("event time or sequence is outside its coverage contract")
        if (instant, sequence) <= order:
            raise EvidenceError("event time and sequence must be strictly increasing")
        event_id = _text(item["source_event_id"], "source event ID")
        if event_id in event_ids:
            raise EvidenceError(f"duplicate source event {event_id}")
        event_ids.add(event_id)
        order = instant, sequence
        if action == "bse_selected_tier_migration" and instant > _cutoff(BEIJING_OPENING):
            raise EvidenceError("Beijing opening migration occurs after the opening-day cutoff")
        _apply_event(securities, item, instant.astimezone(SHANGHAI).date(), market)
    if source_indexes is not None:
        _verify_source_originals(doc, pin, path.parent, {"events": events}, source_indexes)
    return through


def _reconcile_market(
    approval: object, directory: Path, market: str, target: date, *, source_indexes: dict[str, str] | None = None,
) -> tuple[dict, list[dict]]:
    selected = _members(approval, {"snapshot_sha256", "event_sha256"}, f"{market} approval")
    snapshot = _digest(selected["snapshot_sha256"], "approved snapshot")
    events = [_digest(pin, "approved event segment") for pin in _list(selected["event_sha256"], "event segments")]
    if len(set(events)) != len(events):
        raise EvidenceError("approval repeats an event segment")
    baseline, securities = _snapshot(
        directory / f"{snapshot}.json", snapshot, market, target, source_indexes=source_indexes,
    )
    covered = baseline
    event_ids = set()
    for pin in events:
        covered = _replay_segment(
            directory / f"{pin}.json", pin, market, covered, target, securities, event_ids, source_indexes=source_indexes,
        )
    if covered != target:
        raise EvidenceError(f"receipt coverage stops at {covered} before target {target}")
    counts = Counter(stock.status for stock in securities.values())
    if not counts["L"]:
        raise EvidenceError(f"{market} has an empty listed population")
    rows = []
    for _, stock in sorted(securities.items()):
        row = {"market": market, **asdict(stock)}
        del row["in_delisting_period"]
        if stock.venue_entry_date is None:
            del row["venue_entry_date"]
        if stock.current_issuer_listed_date is None:
            del row["current_issuer_listed_date"]
        rows.append(row)
    receipt = {
        "baseline_date": baseline.isoformat(),
        "covered_through": covered.isoformat(),
        "snapshot_sha256": snapshot,
        "event_sha256": events,
        "counts": {status: counts[status] for status in STATUSES},
    }
    return receipt, rows


def _verify_transfers(
    rows: list[dict], pins: list[str], directory: Path, *, source_indexes: dict[str, str] | None = None,
) -> list[dict]:
    by_identity = {(row["market"], row["code"]): row for row in rows}
    departures = {}
    arrivals = set()
    audit = []
    for pin in pins:
        doc = _members(_read_pinned(directory / f"{pin}.json", pin, direct_local=source_indexes is not None), {
            "format", "scope", "source", "source_evidence_sha256", "from_market", "from_code",
            "to_market", "to_code", "termination_date", "listing_date", "issuer_continuity",
        }, "transfer evidence")
        origin, destination = doc["from_market"], doc["to_market"]
        if (doc["format"] != TRANSFER_FORMAT or doc["scope"] != SCOPE or doc["issuer_continuity"] is not True
                or origin not in MARKETS or destination not in MARKETS or origin == destination):
            raise EvidenceError("invalid transfer scope or issuer continuity")
        _text(doc["source"], "transfer source")
        source_pin = _digest(doc["source_evidence_sha256"], "transfer source evidence")
        if source_indexes is None:
            _pinned_bytes(directory / f"{source_pin}.evidence", source_pin)
        old_key = (origin, _code(doc["from_code"], origin))
        new_key = (destination, _code(doc["to_code"], destination))
        old, new = by_identity.get(old_key), by_identity.get(new_key)
        termination = _day(doc["termination_date"], "transfer termination date")
        listing = _day(doc["listing_date"], "transfer listing date")
        if (old is None or new is None or old["status"] != "D" or termination > listing
                or old["delisted_date"] != termination.isoformat()
                or _first_venue_date(destination, _day(
                    new.get("current_issuer_listed_date", new.get("venue_entry_date", new["listed_date"])),
                    "transfer destination entry date",
                )) != listing):
            raise EvidenceError(f"transfer {old_key} to {new_key} does not match approved endpoint rows")
        if old_key in departures or new_key in arrivals:
            raise EvidenceError(f"transfer {old_key} to {new_key} repeats an origin or destination")
        if source_indexes is not None:
            _verify_source_originals(doc, pin, directory, {"transfer": [_receipt_payload(doc)]}, source_indexes)
        departures[old_key] = new_key
        arrivals.add(new_key)
        audit.append({"transfer_sha256": pin, "termination": old, "destination": new})
    for origin in departures:
        seen = {origin}
        current = departures[origin]
        while current in departures:
            if current in seen:
                raise EvidenceError(f"transfer chain for {origin} is cyclic")
            seen.add(current)
            current = departures[current]
    return audit


def _report(target: date, pin: str, approved: object, directory: Path) -> dict:
    approval = _members(approved, {
        "format", "scope", "target_trade_date", "cutoff", "review", "markets", "transfers_sha256",
    }, "approval")
    if approval["format"] != APPROVAL_FORMAT or approval["scope"] != SCOPE or approval["cutoff"] != CUTOFF_ID:
        raise EvidenceError("approval format, scope or cutoff differs")
    review = _members(approval["review"], REVIEW_FIELDS, "legacy review attestations")
    if not all(value is True for value in review.values()):
        raise EvidenceError("legacy review attestations must all be affirmative")
    transfer_pins = [_digest(value, "approved transfer") for value in _list(
        approval["transfers_sha256"], "approved transfers",
    )]
    if _day(approval["target_trade_date"], "approval target") != target:
        raise EvidenceError("approval applies to a different target date")
    markets = approval["markets"]
    if not isinstance(markets, dict) or markets.keys() - set(MARKETS):
        raise EvidenceError("approval contains an unsupported market")
    market_reports = {}
    blockers = []
    output = []
    source_indexes = {} if target == FORMAL_DATED_RECOVERY_DAY else None
    for market in MARKETS:
        if market not in markets:
            blockers.append({"market": market, "reason": "approved evidence is missing"})
            continue
        try:
            receipt, rows = _reconcile_market(markets[market], directory, market, target, source_indexes=source_indexes)
        except EvidenceError as exc:
            blockers.append({"market": market, "reason": str(exc)})
        else:
            market_reports[market] = receipt
            output.extend(rows)
    transfers = []
    if not blockers:
        try:
            transfers = _verify_transfers(output, transfer_pins, directory, source_indexes=source_indexes)
        except EvidenceError as exc:
            blockers.append({"reason": str(exc)})
        else:
            code_counts = Counter(row["code"] for row in output)
            duplicate_codes = sorted(code for code, count in code_counts.items() if count > 1)
            if duplicate_codes:
                blockers.append({"reason": "catalog codes conflict between markets", "codes": duplicate_codes})
    result = {
        "decision": "no-go" if blockers else "evidence-verified",
        "target_trade_date": target.isoformat(),
        "approval_sha256": pin,
        "cutoff": CUTOFF_ID,
        "markets": market_reports,
        "blockers": blockers,
        "production_admission": False,
    }
    if not blockers:
        result["membership"] = output
        result["verified_market_transfers"] = transfers
        result["membership_sha256"] = _canonical_sha256(output)
        if source_indexes is not None:
            proof = {"format": ORIGINALS_REVIEW_FORMAT, "evidence": [
                {"receipt_sha256": receipt_pin, "source_index_sha256": source_indexes[receipt_pin]}
                for receipt_pin in sorted(source_indexes)
            ]}
            result["source_provenance"] = {**proof, "sha256": _originals_proof_sha256(result, proof)}
    return result


def _source_row(original: object, partition: str, locator: str) -> object:
    """Resolve only partition-local, zero-based JSON paths without coercion."""
    if not isinstance(original, dict):
        return None
    if partition == "transfer":
        return original.get("transfer") if locator == "/transfer" else None
    match = re.fullmatch(rf"/{re.escape(partition)}/(0|[1-9][0-9]{{0,8}})", locator)
    rows = original.get(partition)
    if not match or not isinstance(rows, list) or int(match[1]) >= len(rows):
        return None
    return rows[int(match[1])]


def _replay_source_index(directory: Path, receipt_pin: str, index_pin: str) -> list[dict]:
    """Report source-row equality separately from acquisition and cutoff evidence."""
    index = _read_pinned(directory / f"{index_pin}.evidence", index_pin, direct_local=True)
    checks = []
    for partition, binding in index["bindings"].items():
        by_pin = {}
        for number, item in enumerate(binding["rows"]):
            for ref in item["refs"]:
                by_pin.setdefault(ref["sha256"], []).append((number, item["row_sha256"], ref["locator"]))
        matched = set()
        unresolved = []
        for pin, pointers in by_pin.items():
            parse_error = None
            try:
                raw = _read_pinned(directory / f"{pin}.raw", pin, direct_local=True)
            except EvidenceError as exc:
                # The structural pass has already verified the raw bytes. Binary
                # originals have no JSON paths and require a source-specific reader.
                raw = None
                parse_error = str(exc)
            for number, expected, locator in pointers:
                row = _source_row(raw, partition, locator)
                if isinstance(row, dict) and _canonical_sha256(row) == expected:
                    matched.add(number)
                else:
                    if parse_error is not None:
                        reason = "original is not valid JSON or uses an unsupported binary format"
                    elif row is None:
                        reason = "JSON partition locator did not resolve to an object"
                    else:
                        reason = "located JSON row digest differs from the normalized row"
                    unresolved.append({
                        "row": number, "sha256": pin, "locator": locator, "reason": reason,
                    })
        checks.append({
            "receipt_sha256": receipt_pin, "partition": partition,
            "rows": len(binding["rows"]), "matched_rows": len(matched),
            "unresolved_references": unresolved, "coverage_originals": binding["coverage"],
        })
    return checks


def _capture_inventory(directory: Path, target: date) -> dict:
    """The acquisition job pins its inventory outside the candidate manifest."""
    value = os.environ.get("MARKETHUB_CATALOG_CAPTURE_INVENTORY_SHA256")
    if not value:
        return {}
    pin = _digest(value, "acquisition inventory")
    inventory = _members(_read_pinned(directory / f"{pin}.inventory", pin, direct_local=True), {
        "format", "scope", "target_trade_date", "captures",
    }, "acquisition inventory")
    if (inventory["format"] != "markethub-dated-catalog-captures-v1"
            or inventory["scope"] != SCOPE or inventory["target_trade_date"] != target.isoformat()):
        raise EvidenceError("acquisition inventory scope or date differs")
    captures = inventory["captures"]
    if not isinstance(captures, dict):
        raise EvidenceError("invalid acquisition inventory")
    for raw_pin, source in captures.items():
        _digest(raw_pin, "acquisition original")
        if _text(source, "acquisition source").casefold() == "fixture":
            raise EvidenceError("test fixture cannot supply acquisition evidence")
    return captures


def _coverage_gap(directory: Path, check: dict, captures: dict) -> str | None:
    """Require one complete dated source export, including explicit empty arrays."""
    partition = check["partition"]
    originals = check["coverage_originals"]
    if len(originals) != 1 or originals[0] not in captures:
        return "missing pinned acquisition export"
    pin = originals[0]
    receipt_pin = check["receipt_sha256"]
    receipt = _read_pinned(directory / f"{receipt_pin}.json", receipt_pin, direct_local=True)
    if captures[pin] != receipt["source"]:
        return "acquisition source differs"
    raw = _read_pinned(directory / f"{pin}.raw", pin, direct_local=True)
    payload = _receipt_payload(receipt)
    if partition in STATUSES:
        parts = payload.pop("partitions")
        if not parts["L"]["rows"]:
            return "empty listed population"
        expected = {key: parts[key]["rows"] for key in STATUSES}
    elif partition == "events":
        expected = {"events": payload.pop("events")}
    else:
        expected = {"transfer": payload}
    if partition != "transfer":
        expected["metadata"] = payload
    expected["format"] = "markethub-dated-source-export-v1"
    if _canonical_sha256(raw) != _canonical_sha256(expected):
        return "source export metadata, cutoff or complete population differs"
    index_pin = receipt["source_evidence_sha256"]
    index = _read_pinned(directory / f"{index_pin}.evidence", index_pin, direct_local=True)
    for number, item in enumerate(index["bindings"][partition]["rows"]):
        locator = "/transfer" if partition == "transfer" else f"/{partition}/{number}"
        if {"sha256": pin, "locator": locator} not in item["refs"]:
            return "row is not bound to its position in the acquisition export"
    return None


def _automated_report(target: date, manifest_pin: str, manifest: dict, directory: Path) -> dict:
    """Reconcile the catalog and replay indexed source rows without human attestations."""
    market_inputs = manifest["markets"]
    if not isinstance(market_inputs, dict) or market_inputs.keys() - set(MARKETS):
        raise EvidenceError("automated manifest contains an unsupported market")
    transfer_pins = [_digest(value, "transfer") for value in _list(
        manifest["transfers_sha256"], "transfers_sha256",
    )]
    blockers: list[dict] = []
    market_reports: dict = {}
    members: list[dict] = []
    # Automated admission candidates must prove every normalized row against a
    # pinned original, for every target date. Opaque source blobs are not enough.
    source_indexes: dict[str, str] = {}
    for market in MARKETS:
        if market not in market_inputs:
            blockers.append({"market": market, "reason": "market evidence is missing"})
            continue
        try:
            receipt, rows = _reconcile_market(
                market_inputs[market], directory, market, target, source_indexes=source_indexes,
            )
        except EvidenceError as exc:
            blockers.append({"market": market, "reason": str(exc)})
        else:
            market_reports[market] = receipt
            members.extend(rows)
    transfers: list = []
    if not blockers:
        try:
            transfers = _verify_transfers(members, transfer_pins, directory, source_indexes=source_indexes)
        except EvidenceError as exc:
            blockers.append({"reason": str(exc)})
        else:
            counts = Counter(row["code"] for row in members)
            duplicates = sorted(code for code, count in counts.items() if count > 1)
            if duplicates:
                blockers.append({"reason": "catalog codes conflict between markets", "codes": duplicates})
    structural_decision = "no-go" if blockers else "automated-evidence-verified"
    admission_blockers = [*blockers]
    captures = _capture_inventory(directory, target)
    checks = []
    for receipt_pin, index_pin in sorted(source_indexes.items()):
        for check in _replay_source_index(directory, receipt_pin, index_pin):
            checks.append(check)
            scope = {"receipt_sha256": receipt_pin, "partition": check["partition"]}
            if check["unresolved_references"]:
                reasons = sorted({item["reason"] for item in check["unresolved_references"]})
                admission_blockers.append({
                    **scope, "stage": "locator",
                    "reason": f"{check['partition']} has {len(check['unresolved_references'])} unresolved source references",
                    "details": reasons,
                })
            gap = _coverage_gap(directory, check, captures)
            check["coverage_verified"] = gap is None
            if gap:
                admission_blockers.append({
                    **scope, "stage": "coverage", "reason": f"{check['partition']}: {gap}",
                })
    used = {pin for check in checks for pin in check["coverage_originals"]}
    if captures.keys() - used:
        admission_blockers.append({
            "stage": "coverage", "reason": "acquisition inventory contains unreviewed exports",
            "unused": sorted(captures.keys() - used),
        })
    decision = "no-go" if admission_blockers else "evidence-verified"
    result = {
        "decision": decision,
        "capture_inventory_sha256": os.environ.get("MARKETHUB_CATALOG_CAPTURE_INVENTORY_SHA256"),
        "structural_decision": structural_decision,
        "review_mode": "automated-structural" if admission_blockers else "automated",
        "source_row_checks": checks,
        "target_trade_date": target.isoformat(),
        "evidence_manifest_sha256": manifest_pin,
        "approval_sha256": manifest_pin,
        "cutoff": CUTOFF_ID,
        "markets": market_reports,
        "blockers": blockers,
        "production_admission": False,
        "source_authority_semantics_verified": not admission_blockers,
        "admission_decision": decision,
        "admission_blockers": admission_blockers,
    }
    if not blockers:
        result["membership"] = members
        result["verified_market_transfers"] = transfers
        result["membership_sha256"] = _canonical_sha256(members)
        if source_indexes is not None:
            proof = {"format": ORIGINALS_REVIEW_FORMAT, "evidence": [
                {"receipt_sha256": pin, "source_index_sha256": source_indexes[pin]}
                for pin in sorted(source_indexes)
            ]}
            result["source_provenance"] = {**proof, "sha256": _originals_proof_sha256(result, proof)}
    return result


def _canonical_sha256(value: object) -> str:
    canonical = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return sha256(canonical.encode("ascii")).hexdigest()


def _originals_proof_sha256(document: dict, proof: dict) -> str:
    return _canonical_sha256({
        "format": proof["format"], "evidence": proof["evidence"],
        "target_trade_date": document["target_trade_date"], "approval_sha256": document["approval_sha256"],
    })


def validate_catalog_originals_proof(document: object) -> str:
    """Validate the dated catalog report's original-evidence provenance and return its digest."""
    if not isinstance(document, dict):
        raise EvidenceError("dated catalog review must be an object")
    if _day(document.get("target_trade_date"), "dated catalog review target") != FORMAL_DATED_RECOVERY_DAY:
        raise EvidenceError(f"dated source originals proof requires target {FORMAL_DATED_RECOVERY_DAY}")
    _digest(document.get("approval_sha256"), "dated catalog review approval")
    proof = _members(document.get("source_provenance"), {"format", "evidence", "sha256"}, "dated source originals proof")
    if proof["format"] != ORIGINALS_REVIEW_FORMAT:
        raise EvidenceError("invalid dated source originals proof format")

    required_receipts = []
    markets = _members(document.get("markets"), set(MARKETS), "dated catalog review markets")
    for market, report in markets.items():
        if not isinstance(report, dict):
            raise EvidenceError(f"{market} dated catalog review must be an object")
        required_receipts.append(_digest(report.get("snapshot_sha256"), f"{market} reviewed snapshot"))
        for pin in _list(report.get("event_sha256"), f"{market} reviewed event segments"):
            required_receipts.append(_digest(pin, f"{market} reviewed event segment"))
    for transfer in _list(document.get("verified_market_transfers"), "reviewed market transfers"):
        if not isinstance(transfer, dict):
            raise EvidenceError("reviewed market transfer must be an object")
        required_receipts.append(_digest(transfer.get("transfer_sha256"), "reviewed market transfer"))

    receipts = []
    for entry in _list(proof["evidence"], "dated source originals proof evidence"):
        item = _members(entry, {"receipt_sha256", "source_index_sha256"}, "dated source originals proof entry")
        receipts.append(_digest(item["receipt_sha256"], "dated source originals proof receipt"))
        _digest(item["source_index_sha256"], "dated source originals proof index")
    if len(receipts) != len(set(receipts)) or receipts != sorted(required_receipts):
        raise EvidenceError("dated source originals proof does not bind exactly the reviewed receipts in digest order")
    pin = _digest(proof["sha256"], "dated source originals proof digest")
    if pin != _originals_proof_sha256(document, proof):
        raise EvidenceError("dated source originals proof digest differs")
    return pin


def _stream_sha256(stream) -> str:
    digest = sha256()
    for data in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(data)
    return digest.hexdigest()


def _review_archive(path: Path, archive_pin: str, member_pins: dict[str, str]) -> None:
    reviewer_path = Path(__file__).resolve()
    verifier_path = reviewer_path.parents[2] / ARCHIVE_VERIFIER_MEMBER.removeprefix("MarketHub/")
    try:
        if not path.is_file():
            raise EvidenceError("release archive must be a regular file")
        archive_bytes = path.read_bytes()
        if sha256(archive_bytes).hexdigest() != archive_pin:
            raise EvidenceError("candidate release archive digest differs")
        # Inventory the exact immutable byte string that passed the archive digest check.
        verifier = _pinned_bytes(verifier_path, member_pins[ARCHIVE_VERIFIER_MEMBER])
        native = {"__name__": "_catalog_release_archive_verifier"}
        exec(compile(verifier, str(verifier_path), "exec", dont_inherit=True), native)
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as archive:
            entries = native["inventory_members"](archive)
            if not member_pins.keys() <= entries.keys():
                raise EvidenceError("candidate release members are missing")
            for name, pin in member_pins.items():
                kind, _, digest = entries[name]
                if kind != tarfile.REGTYPE or digest != pin:
                    raise EvidenceError(f"candidate release member digest or type differs: {name}")
            native["check_stock_backfill_dependencies"](archive)
        with reviewer_path.open("rb") as reviewer:
            if _stream_sha256(reviewer) != member_pins[REVIEWER_MEMBER]:
                raise EvidenceError("running lifecycle reviewer differs from the candidate archive")
    except EvidenceError:
        raise
    except (ValueError, SyntaxError, KeyError) as exc:
        raise EvidenceError(f"candidate archive structure rejected: {exc}") from exc
    except (OSError, EOFError, tarfile.TarError) as exc:
        raise EvidenceError("cannot read candidate release archive or reviewer") from exc


def _review_release(
    args: argparse.Namespace, target: date, catalog_pin: str, *, additional_members: frozenset[str] = frozenset(),
) -> dict | None:
    formal_review = getattr(args, "review_formal_dated_recovery", False)
    ordinary_review = args.ordinary_facts_review is not None
    dated_review = args.review_dated_rehearsal or args.stage_dated_rehearsal or formal_review
    if formal_review and not ordinary_review:
        raise EvidenceError("formal dated recovery review requires an ordinary facts review")
    supplied = (args.release_archive, args.release_receipt, args.runtime_replay, args.release_approval,
                args.release_approval_sha256)
    if not any(value is not None for value in supplied):
        if formal_review:
            raise EvidenceError("formal dated recovery review requires a verified release approval")
        if dated_review:
            raise EvidenceError("dated rehearsal review requires a verified release approval")
        if additional_members:
            raise EvidenceError("live publication requires a verified release approval")
        if ordinary_review:
            raise EvidenceError("ordinary facts review requires a verified release approval")
        return None
    if any(value is None for value in supplied):
        raise EvidenceError("release review requires the archive, release receipt, runtime replay and pinned release approval")

    pin = _digest(args.release_approval_sha256, "release approval")
    approval_doc = _read_pinned(args.release_approval, pin)
    fields = {
        "format", "target_trade_date", "archive_sha256", "release_inputs", "release_receipt_sha256",
        "runtime_replay_sha256", "catalog_approval_sha256", "member_sha256", "review_mode",
    }
    if isinstance(approval_doc, dict) and ordinary_review != ("ordinary_facts_review_sha256" in approval_doc):
        raise EvidenceError("ordinary facts review and its release approval digest must be supplied together")
    if ordinary_review:
        fields.add("ordinary_facts_review_sha256")
    approval = _members(approval_doc, fields, "release approval")
    if approval["format"] != RELEASE_APPROVAL_FORMAT or approval["review_mode"] != "automated":
        raise EvidenceError("candidate release must use the automated review format")
    if _day(approval["target_trade_date"], "release approval target") != target:
        raise EvidenceError("candidate release approval applies to a different target date")
    if _digest(approval["catalog_approval_sha256"], "release catalog approval") != catalog_pin:
        raise EvidenceError("candidate release approval is bound to a different catalog approval")

    archive_pin = _digest(approval["archive_sha256"], "approved archive")
    release_inputs = _members(approval["release_inputs"], RELEASE_INPUTS, "candidate release inputs")
    if not all(isinstance(value, str) and _GIT_COMMIT.fullmatch(value) for value in release_inputs.values()):
        raise EvidenceError("candidate release inputs must be three full Git commit IDs")
    receipt_pin = _digest(approval["release_receipt_sha256"], "archive preparation receipt")
    receipt = _members(_read_pinned(args.release_receipt, receipt_pin), {
        "archive_path", "archive_sha256", "release_inputs",
    }, "archive preparation receipt")
    if receipt["archive_sha256"] != archive_pin or receipt["release_inputs"] != release_inputs:
        raise EvidenceError("archive preparation receipt belongs to a different release")

    runtime_pin = _digest(approval["runtime_replay_sha256"], "installed capture replay receipt")
    runtime = _read_pinned(args.runtime_replay, runtime_pin)
    if (not isinstance(runtime, dict) or runtime.get("archive_sha256") != archive_pin
            or runtime.get("release_inputs") != release_inputs or runtime.get("capture_replayed_with_new_wheels") is not True):
        raise EvidenceError("installed capture replay is missing or belongs to a different release")
    modules = {"__init__", "source", "contracts", "http", "replay"}
    installed = _members(runtime.get("provider_module_sha256"), modules, "installed capture modules")
    provider_members = {f"{PROVIDER_ROOT}{name}.py": _digest(value, "installed capture module")
                        for name, value in installed.items()}
    required_members = RELEASE_MEMBERS | provider_members.keys() | additional_members
    if ordinary_review:
        required_members.add(ORDINARY_PREFLIGHT_MEMBER)
    if dated_review:
        required_members.update({DATED_REHEARSAL_SCHEMA_MEMBER, CATALOG_PUBLISHER_MEMBER})
        if ordinary_review:
            required_members.update({ORDINARY_RECOVERY_MEMBER, ORDINARY_EXPORT_MEMBER,
                                     ORDINARY_EXPORT_BOOTSTRAP_MEMBER})
    if formal_review:
        required_members.add(ORDINARY_ADJUSTMENT_BASIS_MEMBER)
    member_pins = _members(approval["member_sha256"], required_members, "release members")
    for value in member_pins.values():
        _digest(value, "approved release member")
    if any(member_pins[name] != value for name, value in provider_members.items()):
        raise EvidenceError("installed capture modules differ from the approved release")
    _review_archive(args.release_archive, archive_pin, member_pins)
    result = {"release_approval_sha256": pin, "archive_sha256": archive_pin, "release_inputs": release_inputs,
              "release_receipt_sha256": receipt_pin, "runtime_replay_sha256": runtime_pin,
              "rehearsal_schema_sha256": member_pins[REHEARSAL_SCHEMA_MEMBER],
              "archive_stock_backfill_dependencies_verified": True}
    if ordinary_review:
        result["ordinary_facts_review_sha256"] = _digest(approval["ordinary_facts_review_sha256"],
                                                        "approved ordinary facts review")
        result["ordinary_preflight_sha256"] = member_pins[ORDINARY_PREFLIGHT_MEMBER]
    if dated_review:
        result["lifecycle_reviewer_sha256"] = member_pins[REVIEWER_MEMBER]
    if formal_review:
        result["ordinary_recovery_sha256"] = member_pins[ORDINARY_RECOVERY_MEMBER]
        result["ordinary_adjustment_basis_sha256"] = member_pins[ORDINARY_ADJUSTMENT_BASIS_MEMBER]
    if args.stage_dated_rehearsal:
        result["dated_rehearsal_schema_sha256"] = member_pins[DATED_REHEARSAL_SCHEMA_MEMBER]
        result["catalog_publisher_sha256"] = member_pins[CATALOG_PUBLISHER_MEMBER]
        if ordinary_review:
            result["ordinary_recovery_sha256"] = member_pins[ORDINARY_RECOVERY_MEMBER]
            result["ordinary_export_sha256"] = member_pins[ORDINARY_EXPORT_MEMBER]
    if additional_members:
        result["publication_member_sha256"] = {name: member_pins[name] for name in sorted(additional_members)}
    return result


def _review_ordinary_facts(path: Path, pin: str, target: date, membership: list[dict]) -> dict:
    return validate_ordinary_facts(_read_pinned(path, pin), target, membership)


def validate_ordinary_facts(review: object, target: date, membership: list[dict]) -> dict:
    """Return the verified fact fields retained in a catalog rehearsal receipt."""
    input_digests = {
        "reference_sha256", "notice_receipt_sha256", "fact_rehearsal_sha256", "ordinary_facts_sha256",
        "ordinary_scope_sha256", "roster_sha256",
    }
    document = _members(review, input_digests | {
        "format", "target_trade_date", "decision", "excluded_security", "scope_counts", "unpriced_listed_securities",
        "catalog_authority_granted", "production_admission", "production_writes",
    }, "ordinary facts review")
    if (document["format"] != ORDINARY_REVIEW_FORMAT or document["decision"] != "ordinary_facts_verified_for_review"
            or document["catalog_authority_granted"] is not False or document["production_admission"] is not False
            or type(document["production_writes"]) is not int or document["production_writes"] != 0):
        raise EvidenceError("ordinary facts receipt must be a successful read-only review")
    if _day(document["target_trade_date"], "ordinary facts review date") != target:
        raise EvidenceError("ordinary facts review applies to a different target date")
    pins = {key: _digest(document[key], key) for key in sorted(input_digests)}
    exclusion = _members(document["excluded_security"], {"market", "code", "sha256", "source"},
                         "ordinary depositary receipt exclusion")
    code = exclusion["code"]
    if exclusion["market"] != "SHSE" or not isinstance(code, str) or re.fullmatch(r"689[0-9]{3}", code) is None:
        raise EvidenceError("ordinary facts receipt has an invalid depositary receipt exclusion")
    _digest(exclusion["sha256"], "depositary receipt notice")
    _text(exclusion["source"], "depositary receipt notice source")
    # Dated exports also call this with a stored membership. Its L digest
    # alone cannot rule out an older approval containing another market in P/D.
    listed = set()
    for item in membership:
        if not isinstance(item, dict) or item.get("market") not in MARKETS:
            raise EvidenceError("ordinary facts catalog contains an unsupported market")
        market = item["market"]
        code = _code(item.get("code"), market)
        if item["status"] == "L":
            listed.add((market, code))
    if {market for market, _ in listed} != set(MARKETS):
        raise EvidenceError("ordinary facts require listed securities in both SHSE and SZSE")
    if pins["roster_sha256"] != _canonical_sha256(sorted(listed)):
        raise EvidenceError("ordinary facts roster differs from the reviewed catalog L partition")

    halted = set()
    for row in _list(document["unpriced_listed_securities"], "ordinary unpriced listings"):
        if not isinstance(row, list) or len(row) != 2 or row[0] not in MARKETS:
            raise EvidenceError("ordinary facts receipt contains an invalid unpriced listing")
        market, code = row[0], _code(row[1], row[0])
        key = market, code
        if key in halted or key not in listed:
            raise EvidenceError("ordinary unpriced listings must be distinct catalog L members")
        halted.add(key)
    priced = len(listed) - len(halted)
    expected = {"daily": priced, "adjustment_factors": priced, "price_bands": len(listed)}
    counts = _members(document["scope_counts"], set(expected), "ordinary facts counts")
    if any(type(count) is not int for count in counts.values()) or counts != expected:
        raise EvidenceError("ordinary facts counts do not reconcile with the reviewed catalog")
    return {**pins, "excluded_security": exclusion, "scope_counts": counts,
            "unpriced_listed_securities": [list(key) for key in sorted(halted)]}


def _catalog_schema_checks(cursor, constraints: dict[tuple[str, str], str], *, validated: bool = True) -> bool:
    actual = cursor.execute(
        """
        select relation.relname, rule.conname, pg_catalog.pg_get_constraintdef(rule.oid)
        from pg_catalog.pg_constraint rule
        join pg_catalog.pg_class relation on relation.oid = rule.conrelid
        join pg_catalog.pg_namespace namespace on namespace.oid = relation.relnamespace
        where namespace.nspname = 'readmodel' and relation.relkind = 'r' and relation.relpersistence = 'p'
          and rule.contype = 'c' and rule.convalidated = %s and not rule.connoinherit
          and coalesce((pg_catalog.to_jsonb(rule)->>'conenforced')::boolean, true)
          and rule.conname = any(%s)
        """, (validated, [name for _, name in constraints]),
    ).fetchall()
    return {(table, name): definition for table, name, definition in actual} == constraints


def _lock_standalone_catalog_relations(cursor, *relations: str) -> None:
    from psycopg import sql

    targets = sql.SQL(", ").join(
        sql.SQL("only {}").format(sql.Identifier(*relation.split("."))) for relation in relations
    )
    cursor.execute(sql.SQL("lock table {} in share update exclusive mode").format(targets))
    unexpected = cursor.execute(
        """
        select expected.name
        from pg_catalog.unnest(%s::text[]) as expected(name)
        left join pg_catalog.pg_class relation on relation.oid = pg_catalog.to_regclass(expected.name)
        where relation.oid is null or relation.relkind <> 'r' or relation.relpersistence <> 'p'
          or exists (
              select 1 from pg_catalog.pg_inherits inheritance
              where relation.oid in (inheritance.inhparent, inheritance.inhrelid)
          )
        limit 1
        """, (list(relations),),
    ).fetchone()
    if unexpected:
        raise EvidenceError(f"catalog schema requires a standalone permanent table: {unexpected[0]}")


def _verify_dated_catalog_schema(cursor, ddl: str) -> None:
    _lock_standalone_catalog_relations(
        cursor, "readmodel.stock_catalog_version", "readmodel.stock_catalog_item", "readmodel.stock_catalog_current",
        "readmodel.stock_catalog_data_version", "readmodel.stock_catalog_dated_rehearsal",
        "audit.stock_catalog_v2_rehearsal",
    )
    live_installed = cursor.execute(
        "select pg_catalog.to_regclass('readmodel.stock_catalog_live_admission') is not null"
    ).fetchone()[0]
    live_format = "(catalog_version ~ '^mhc-live-v2-[0-9a-f]{64}$'::text)"
    live_provenance = f" OR ((authority_provider = 'exchange_catalog_live_v2'::text) AND {live_format})"
    live_branch = f" OR {live_format}" if live_installed else ""
    current_check = "(catalog_version ~ '^mhc-v1-[0-9a-f]{64}$'::text)"
    constraints = {
        ("stock_catalog_version", "stock_catalog_version_provenance_check"):
            "CHECK ((((authority_provider = 'tushare'::text) AND (catalog_version ~ '^mhc-v1-[0-9a-f]{64}$'::text)) OR "
            "((authority_provider = 'exchange_catalog_v2'::text) AND (catalog_version ~ '^mhc-v2-[0-9a-f]{64}$'::text))"
            + (live_provenance if live_installed else "") + "))",
        ("stock_catalog_current", "stock_catalog_current_live_version_check"):
            f"CHECK (({current_check}{live_branch}))" if live_installed else f"CHECK ({current_check})",
        ("stock_catalog_data_version", "stock_catalog_data_version_live_catalog_check"):
            f"CHECK (((catalog_version IS NULL) OR {current_check}{live_branch}))",
    }
    if not _catalog_schema_checks(cursor, constraints):
        raise EvidenceError("dated catalog schema does not enforce the approved live catalog constraints")

    # The mask encodes BEFORE and the exact event set, including ROW where specified.
    guards = {
        ("stock_catalog_version", "stock_catalog_version_dated_immutable", 27, "guard_dated_stock_catalog"),
        ("stock_catalog_item", "stock_catalog_item_dated_immutable", 31, "guard_dated_stock_catalog"),
        ("stock_catalog_item", "stock_catalog_item_dated_truncate_guard", 34, "guard_dated_stock_catalog"),
        ("stock_catalog_dated_rehearsal", "stock_catalog_dated_link_immutable", 58, "reject_stock_catalog_v2_rehearsal_mutation"),
    }
    _, guard_body, _ = ddl.split("$$", 2)
    actual = cursor.execute(
        """
        select relation.relname, guard.tgname, guard.tgtype, routine.proname
        from pg_catalog.pg_trigger guard
        join pg_catalog.pg_class relation on relation.oid = guard.tgrelid
        join pg_catalog.pg_namespace namespace on namespace.oid = relation.relnamespace
        join pg_catalog.pg_proc routine on routine.oid = guard.tgfoid
        join pg_catalog.pg_language language on language.oid = routine.prolang
        where namespace.nspname = 'readmodel' and relation.relkind = 'r' and relation.relpersistence = 'p'
          and guard.tgname = any(%s) and not guard.tgisinternal and guard.tgconstraint = 0
          and guard.tgqual is null and guard.tgnargs = 0 and guard.tgattr = ''::pg_catalog.int2vector
          and (guard.tgenabled = 'A' or (
              guard.tgenabled = 'O' and pg_catalog.current_setting('session_replication_role') <> 'replica'
          ))
          and language.lanname = 'plpgsql' and not routine.prosecdef
          and (routine.oid = pg_catalog.to_regprocedure('audit.reject_stock_catalog_v2_rehearsal_mutation()') or (
              routine.oid = pg_catalog.to_regprocedure('readmodel.guard_dated_stock_catalog()')
              and pg_catalog.convert_to(routine.prosrc, 'UTF8') = %s
          ))
        """, ([name for _, name, _, _ in sorted(guards)], guard_body.encode("utf-8")),
    ).fetchall()
    if set(actual) != guards:
        raise EvidenceError("dated catalog schema does not enforce the approved immutability guards")


def _live_admission_checks() -> tuple[dict, dict]:
    approval_format = (
        "(((approval ->> 'format'::text) = ANY (ARRAY['markethub-live-stock-catalog-approval-v1'::text, "
        "'markethub-live-stock-catalog-approval-v2'::text, 'markethub-live-stock-catalog-approval-v3'::text])) IS TRUE)"
    )
    expected = {
        ("stock_catalog_version", "stock_catalog_version_live_admitted_check"):
            "CHECK (((NOT live_admitted) OR (catalog_version ~ '^mhc-live-v2-[0-9a-f]{64}$'::text)))",
        ("stock_catalog_item", "stock_catalog_item_live_exchange_check"):
            "CHECK (((catalog_version !~ '^mhc-live-v2-[0-9a-f]{64}$'::text) OR (exchange = ANY (ARRAY['SHSE'::text, 'SZSE'::text]))))",
        ("stock_catalog_live_admission", "stock_catalog_live_admission_catalog_version_check"):
            "CHECK ((catalog_version ~ '^mhc-live-v2-[0-9a-f]{64}$'::text))",
        ("stock_catalog_live_admission", "stock_catalog_live_admission_approval_sha256_check"):
            "CHECK ((approval_sha256 ~ '^[0-9a-f]{64}$'::text))",
        ("stock_catalog_live_admission", "stock_catalog_live_admission_data_version_check"):
            "CHECK ((data_version ~ '^mhf-v1-[0-9a-f]{64}$'::text))",
        ("stock_catalog_live_admission", "stock_catalog_live_admission_check"):
            f"CHECK (((jsonb_typeof(approval) = 'object'::text) AND {approval_format} AND "
            "(NOT ((approval ->> 'target_trade_date'::text) IS DISTINCT FROM "
            "to_char((target_trade_date)::timestamp without time zone, 'YYYY-MM-DD'::text))) AND "
            "(((approval ->> 'mode'::text) = ANY (ARRAY['rehearsal'::text, 'production'::text])) IS TRUE) AND "
            "((((approval ->> 'format'::text) = 'markethub-live-stock-catalog-approval-v3'::text) AND "
            "(((approval ->> 'review_mode'::text) = 'automated'::text) IS TRUE)) OR "
            "(((approval ->> 'format'::text) = ANY (ARRAY['markethub-live-stock-catalog-approval-v1'::text, "
            "'markethub-live-stock-catalog-approval-v2'::text])) AND "
            "(NOT ((approval -> 'independent_live_publication_review'::text) IS DISTINCT FROM 'true'::jsonb))))))",
    }
    calendar = {
        ("stock_catalog_live_admission", "stock_catalog_live_admission_calendar_check"):
            "CHECK (((((approval ->> 'format'::text) = ANY (ARRAY['markethub-live-stock-catalog-approval-v2'::text, "
            "'markethub-live-stock-catalog-approval-v3'::text])) IS TRUE) AND "
            "((jsonb_typeof(((approval -> 'calendar_approval_sha256'::text) -> 'SHSE'::text)) = 'array'::text) IS TRUE) AND "
            "((jsonb_typeof(((approval -> 'calendar_approval_sha256'::text) -> 'SZSE'::text)) = 'array'::text) IS TRUE) AND "
            "(((approval #>> '{calendar_approval_sha256,SHSE,0}'::text[]) ~ '^[0-9a-f]{64}$'::text) IS TRUE) AND "
            "(((approval #>> '{calendar_approval_sha256,SZSE,0}'::text[]) ~ '^[0-9a-f]{64}$'::text) IS TRUE) AND "
            "((approval #>> '{calendar_approval_sha256,SHSE,0}'::text[]) IS DISTINCT FROM "
            "(approval #>> '{calendar_approval_sha256,SZSE,0}'::text[])))) NOT VALID",
    }
    return expected, calendar


def _verify_live_catalog_schema(
    cursor, dated_ddl: str, live_ddl: str, audit_ddl: str, *, calendar_approval: bool = False,
) -> None:
    """Verify the existing schema before publishing another live catalog."""
    _verify_dated_catalog_schema(cursor, dated_ddl)
    _lock_standalone_catalog_relations(cursor, "readmodel.stock_catalog_live_admission")
    expected, calendar = _live_admission_checks()
    if not _catalog_schema_checks(cursor, expected):
        raise EvidenceError("live catalog schema does not enforce the approved data constraints")
    if calendar_approval and not _catalog_schema_checks(cursor, calendar, validated=False):
        raise EvidenceError("live catalog schema does not enforce calendar evidence for new admissions")

    admission_fields = cursor.execute(
        """
        select attname, pg_catalog.format_type(atttypid, atttypmod)
        from pg_catalog.pg_attribute
        where attrelid = pg_catalog.to_regclass('readmodel.stock_catalog_live_admission')
          and attnum > 0 and not attisdropped and attnotnull and attgenerated = ''
        """
    ).fetchall()
    admission_keys = cursor.execute(
        """
        select conname, pg_catalog.pg_get_constraintdef(rule.oid)
        from pg_catalog.pg_constraint rule
        join pg_catalog.pg_index index on index.indexrelid = rule.conindid
        where rule.conrelid = pg_catalog.to_regclass('readmodel.stock_catalog_live_admission')
          and rule.contype in ('p','u') and rule.convalidated and not rule.condeferrable
          and index.indisvalid and index.indisunique
        """
    ).fetchall()
    if set(admission_fields) != {
        ("catalog_version", "text"), ("approval_sha256", "text"), ("target_trade_date", "date"),
        ("approval", "jsonb"), ("data_version", "text"),
    } or set(admission_keys) != {
        ("stock_catalog_live_admission_pkey", "PRIMARY KEY (catalog_version)"),
        ("stock_catalog_live_admission_approval_sha256_key", "UNIQUE (approval_sha256)"),
        ("stock_catalog_live_admission_data_version_key", "UNIQUE (data_version)"),
    }:
        raise EvidenceError("live catalog schema does not retain exact admission identifiers")

    relation_names = ["stock_catalog_current", "stock_catalog_data_version", "stock_catalog_live_admission"]
    bindings = cursor.execute(
        """
        select relation.relname, rule.conname, source.attname, target_relation.relname, target.attname,
               source.attgenerated, pg_catalog.pg_get_expr(default_value.adbin, default_value.adrelid)
        from pg_catalog.pg_constraint rule
        join pg_catalog.pg_class relation on relation.oid = rule.conrelid
        join pg_catalog.pg_class target_relation on target_relation.oid = rule.confrelid
        join pg_catalog.pg_attribute source on source.attrelid = rule.conrelid and source.attnum = rule.conkey[1]
        join pg_catalog.pg_attribute target on target.attrelid = rule.confrelid and target.attnum = rule.confkey[1]
        left join pg_catalog.pg_attrdef default_value on default_value.adrelid = source.attrelid
            and default_value.adnum = source.attnum
        where relation.relnamespace = 'readmodel'::regnamespace and relation.relname = any(%s)
          and target_relation.relnamespace = 'readmodel'::regnamespace
          and relation.relkind = 'r' and relation.relpersistence = 'p'
          and target_relation.relkind = 'r' and target_relation.relpersistence = 'p'
          and rule.contype = 'f' and rule.convalidated and not rule.condeferrable
          and rule.confupdtype = 'a' and rule.confdeltype = 'a' and rule.confmatchtype = 's'
          and pg_catalog.array_length(rule.conkey, 1) = 1 and pg_catalog.array_length(rule.confkey, 1) = 1
          and coalesce((pg_catalog.to_jsonb(rule)->>'conenforced')::boolean, true)
          and pg_catalog.current_setting('session_replication_role') <> 'replica'
          and not exists (select 1 from pg_catalog.pg_trigger trigger
              where trigger.tgconstraint = rule.oid and trigger.tgenabled not in ('O','A'))
        """, (relation_names,),
    ).fetchall()
    generated = "CASE WHEN (catalog_version ~ '^mhc-live-v2-[0-9a-f]{64}$'::text) THEN catalog_version ELSE NULL::text END"
    required_bindings = {
        ("stock_catalog_current", "stock_catalog_current_live_admission_fk", "live_admission_version",
         "stock_catalog_live_admission", "catalog_version", "s", generated),
        ("stock_catalog_data_version", "stock_catalog_mapping_live_admission_fk", "live_admission_version",
         "stock_catalog_live_admission", "catalog_version", "s", generated),
        ("stock_catalog_live_admission", "stock_catalog_live_admission_catalog_version_fkey", "catalog_version",
         "stock_catalog_version", "catalog_version", "", None),
    }
    seen_bindings = {(*row[:-1], " ".join(row[-1].split()) if row[-1] is not None else None) for row in bindings}
    if not required_bindings <= seen_bindings:
        raise EvidenceError("live catalog schema does not bind current and public versions to admissions")

    routine_names = (
        "guard_live_stock_catalog", "seal_live_stock_catalog", "require_live_stock_catalog_admission"
    )
    routine_bodies = {
        f"readmodel.{routine}()": live_ddl.split(f"create function readmodel.{routine}()", 1)[1].split("$$", 2)[1].encode()
        for routine in routine_names
    }
    audit_routine = "audit.reject_stock_catalog_v2_rehearsal_mutation()"
    routine_bodies[audit_routine] = audit_ddl.split("$$", 2)[1].encode()
    guards = {
        ("stock_catalog_version", "stock_catalog_version_live_immutable", 31, routine_names[0], False),
        ("stock_catalog_item", "stock_catalog_item_live_immutable", 31, routine_names[0], False),
        ("stock_catalog_item", "stock_catalog_item_live_truncate_guard", 34, routine_names[0], False),
        ("stock_catalog_live_admission", "stock_catalog_live_admission_seal", 5, routine_names[1], False),
        ("stock_catalog_live_admission", "stock_catalog_live_admission_immutable", 58,
         "reject_stock_catalog_v2_rehearsal_mutation", False),
        ("stock_catalog_version", "stock_catalog_live_version_requires_admission", 21, routine_names[2], True),
    }
    actual = cursor.execute(
        """
        select relation.relname, guard.tgname, guard.tgtype, routine.proname, guard.tgdeferrable
        from pg_catalog.pg_trigger guard
        join pg_catalog.pg_class relation on relation.oid = guard.tgrelid
        join pg_catalog.pg_proc routine on routine.oid = guard.tgfoid
        join pg_catalog.pg_language language on language.oid = routine.prolang
        join unnest(%s::text[], %s::bytea[]) proof(name, body)
            on routine.oid = pg_catalog.to_regprocedure(proof.name)
           and pg_catalog.convert_to(routine.prosrc, 'UTF8') = proof.body
        where relation.relnamespace = 'readmodel'::regnamespace and relation.relkind = 'r'
          and relation.relpersistence = 'p' and guard.tgname = any(%s) and not guard.tgisinternal
          and guard.tgnargs = 0 and guard.tgattr = ''::pg_catalog.int2vector
          and (guard.tgenabled = 'A' or (
              guard.tgenabled = 'O' and pg_catalog.current_setting('session_replication_role') <> 'replica'
          ))
          and language.lanname = 'plpgsql' and not routine.prosecdef
          and (case when proof.name = %s then routine.proconfig is null
               else routine.proconfig = array['search_path=pg_catalog'] end)
          and ((guard.tgconstraint = 0 and guard.tgqual is null and not guard.tgdeferrable and not guard.tginitdeferred)
              or (guard.tgconstraint <> 0 and guard.tgdeferrable and guard.tginitdeferred
                  and pg_catalog.strpos(pg_catalog.pg_get_triggerdef(guard.oid), %s) > 0))
        """, (list(routine_bodies), list(routine_bodies.values()), [name for _, name, _, _, _ in guards], audit_routine,
              " WHEN ((new.catalog_version ~ '^mhc-live-v2-[0-9a-f]{64}$'::text)) EXECUTE FUNCTION "),
    ).fetchall()
    if set(actual) != guards:
        raise EvidenceError("live catalog schema does not enforce the approved immutability guards")


def dated_catalog_identity(receipt_pin: str, target: date, membership: list[dict]) -> tuple[str, list[tuple]]:
    records = sorted((item["code"], item["name"], item["market"], item["status"], item["listed_date"],
                      item["delisted_date"]) for item in membership)
    content = _canonical_sha256({"receipt_sha256": receipt_pin, "trade_date": target.isoformat(), "rows": records})
    rows = [(code, name, market, status, date.fromisoformat(listed),
             date.fromisoformat(delisted) if delisted is not None else None, "", "", "", "")
            for code, name, market, status, listed, delisted in records]
    return content, rows


def _stage_dated_catalog(cursor, ddl: str, result: dict, receipt_pin: str, observed_at: datetime) -> dict:
    cursor.execute("select pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtext('markethub:stock-catalog-publication'))")
    if cursor.execute("select pg_catalog.to_regclass('readmodel.stock_catalog_dated_rehearsal')").fetchone()[0] is None:
        if cursor.execute("select pg_catalog.to_regclass('readmodel.stock_catalog_version')").fetchone()[0] is None:
            raise EvidenceError("dated staging requires the installed stock catalog schema in the rehearsal database")
        cursor.execute(ddl)
    _verify_dated_catalog_schema(cursor, ddl)

    target = date.fromisoformat(result["target_trade_date"])
    content, rows = dated_catalog_identity(receipt_pin, target, result["membership"])
    version = f"mhc-v2-{content}"
    expected = (content, receipt_pin, result["membership_sha256"], "exchange_catalog_v2", observed_at,
                target, 0, 0, len(rows), "healthy")
    created = cursor.execute(
        """
        insert into readmodel.stock_catalog_version
            (catalog_version, content_sha256, authority_input_id, authority_content_sha256, authority_provider,
             source_refreshed_at_utc, fresh_through, provisional_count, conflict_count, row_count, status)
        values (%s, %s, %s, %s, %s, %s, %s::date, %s, %s, %s, %s)
        on conflict (catalog_version) do nothing
        """, (version, *expected),
    ).rowcount == 1
    if created:
        cursor.execute(
            """
            insert into readmodel.stock_catalog_item
                (catalog_version, code, name, exchange, market, list_status, list_date, delist_date)
            select %s, incoming.code, incoming.name, incoming.exchange, '', incoming.status,
                   incoming.listed_date, incoming.delisted_date
            from unnest(%s::text[], %s::text[], %s::text[], %s::text[], %s::date[], %s::date[])
                as incoming(code, name, exchange, status, listed_date, delisted_date)
            """, (version, *(list(column) for column in zip(*(row[:6] for row in rows), strict=True))),
        )
        cursor.execute(
            "insert into readmodel.stock_catalog_dated_rehearsal (receipt_sha256, catalog_version) values (%s, %s)",
            (receipt_pin, version),
        )
    metadata = cursor.execute(
        """
        select version.content_sha256, version.authority_input_id, version.authority_content_sha256,
               version.authority_provider, version.source_refreshed_at_utc, version.fresh_through,
               version.provisional_count, version.conflict_count, version.row_count, version.status
        from readmodel.stock_catalog_version version
        join readmodel.stock_catalog_dated_rehearsal dated using (catalog_version)
        where version.catalog_version = %s and dated.receipt_sha256 = %s
        """, (version, receipt_pin),
    ).fetchone()
    stored = cursor.execute(
        """
        select code, name, exchange, list_status, list_date, delist_date,
               market, industry, listing_board, area
        from readmodel.stock_catalog_item where catalog_version = %s order by code
        """, (version,),
    ).fetchall()
    if metadata != expected or stored != rows:
        raise EvidenceError("stored dated catalog differs from the verified candidate")
    return {"catalog_version": version, "target_trade_date": target.isoformat(), "item_count": len(rows),
            "created": created}


def _record_catalog_rehearsal(result: dict, *, dated_observed_at: datetime | None = None) -> dict:
    dsn = os.getenv(REHEARSAL_DSN_ENV, "").strip()
    if not dsn:
        raise EvidenceError(f"rehearsal requires an explicit {REHEARSAL_DSN_ENV}")
    _require_local_rehearsal_dsn(dsn)
    schema = Path(__file__).with_name("rehearsal.sql")
    ddl = _pinned_bytes(schema, result["release"]["rehearsal_schema_sha256"]).decode("utf-8")
    if dated_observed_at is not None:
        dated_schema = schema.with_name("dated_rehearsal.sql")
        dated_ddl = _pinned_bytes(dated_schema, result["release"]["dated_rehearsal_schema_sha256"]).decode("utf-8")
    # The pinned schema defines the guard in its dollar-quoted function body.
    _, _, guard_definition = ddl.partition("$$")
    guard_body, _, _ = guard_definition.partition("$$")
    try:
        import psycopg
        from psycopg.types.json import Jsonb
    except ImportError as exc:
        raise EvidenceError("catalog rehearsal requires psycopg") from exc

    membership = result["membership"]
    receipt = {key: value for key, value in result.items() if key != "membership"}
    receipt_pin = _canonical_sha256(receipt)
    expected = (_day(result["target_trade_date"], "rehearsal target"), result["membership_sha256"],
                len(membership), membership, receipt)
    try:
        with psycopg.connect(dsn, connect_timeout=10) as connection, connection.cursor() as cursor:
            database, address = cursor.execute(
                "select pg_catalog.current_database(), pg_catalog.host(pg_catalog.inet_server_addr())"
            ).fetchone()
            if not database.endswith("_rehearsal") or (address and not ip_address(address).is_loopback):
                raise EvidenceError("catalog rehearsal requires a local database named *_rehearsal")
            cursor.execute("select pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtext('markethub:stock-catalog-v2-rehearsal'))")
            if cursor.execute("select pg_catalog.to_regclass('audit.stock_catalog_v2_rehearsal')").fetchone()[0] is None:
                cursor.execute(ddl)
            # A parent-targeted statement skips statement-level triggers on inherited tables.
            # 58 is the PostgreSQL mask for BEFORE DELETE OR UPDATE OR TRUNCATE, FOR EACH STATEMENT.
            guarded = cursor.execute(
                """
                select exists (
                    select 1
                    from pg_catalog.pg_class relation
                    join pg_catalog.pg_trigger guard on guard.tgrelid = relation.oid
                    join pg_catalog.pg_proc routine on routine.oid = guard.tgfoid
                    join pg_catalog.pg_language language on language.oid = routine.prolang
                    where relation.oid = pg_catalog.to_regclass('audit.stock_catalog_v2_rehearsal')
                      and relation.relkind = 'r' and relation.relpersistence = 'p'
                      and not exists (
                          select 1 from pg_catalog.pg_inherits inheritance
                          where relation.oid in (inheritance.inhrelid, inheritance.inhparent)
                      )
                      and guard.tgname = 'stock_catalog_v2_rehearsal_immutable'
                      and guard.tgtype = 58 and not guard.tgisinternal
                      and guard.tgqual is null and guard.tgattr = ''::pg_catalog.int2vector
                      and guard.tgnargs = 0 and guard.tgconstraint = 0
                      and (guard.tgenabled = 'A' or (
                          guard.tgenabled = 'O' and pg_catalog.current_setting('session_replication_role') <> 'replica'
                      ))
                      and routine.oid = pg_catalog.to_regprocedure('audit.reject_stock_catalog_v2_rehearsal_mutation()')
                      and language.lanname = 'plpgsql' and not routine.prosecdef
                      and pg_catalog.convert_to(routine.prosrc, 'UTF8') = %s
                )
                """, (guard_body.encode("utf-8"),),
            ).fetchone()[0]
            if not guarded:
                raise EvidenceError("catalog rehearsal table is missing its approved immutability guard")
            created = cursor.execute(
                """
                insert into audit.stock_catalog_v2_rehearsal
                    (receipt_sha256, target_trade_date, membership_sha256, item_count, membership, receipt)
                values (%s, %s, %s, %s, %s, %s)
                on conflict (receipt_sha256) do nothing
                """,
                (receipt_pin, *expected[:3], Jsonb(membership), Jsonb(receipt)),
            ).rowcount == 1
            saved = cursor.execute(
                """
                select target_trade_date, membership_sha256, item_count, membership, receipt
                from audit.stock_catalog_v2_rehearsal where receipt_sha256 = %s
                """, (receipt_pin,),
            ).fetchone()
            if saved != expected:
                raise EvidenceError("stored catalog rehearsal differs from the verified candidate")
            staged = (_stage_dated_catalog(cursor, dated_ddl, result, receipt_pin, dated_observed_at)
                      if dated_observed_at is not None else None)
    except psycopg.Error as exc:
        state = f" ({exc.sqlstate})" if exc.sqlstate else ""
        raise EvidenceError(f"could not record catalog rehearsal{state}") from exc
    rehearsal = {"receipt_sha256": receipt_pin, "item_count": len(membership), "created": created}
    if staged is not None:
        rehearsal["dated_catalog"] = staged
    return rehearsal


def _require_local_rehearsal_dsn(dsn: str) -> None:
    _require_local_catalog_dsn(dsn)


def _require_local_catalog_dsn(dsn: str, *, approved_database: str | None = None, rehearsal: bool = True) -> None:
    try:
        import psycopg
        from psycopg.conninfo import conninfo_to_dict
    except ImportError as exc:
        raise EvidenceError("rehearsal DSN is invalid or cannot be checked locally") from exc
    try:
        parameters = conninfo_to_dict(dsn)
    except (psycopg.Error, ValueError) as exc:
        raise EvidenceError("rehearsal DSN is invalid or cannot be checked locally") from exc

    if (parameters.get("service") or os.getenv("PGSERVICE")
            or parameters.get("servicefile") or os.getenv("PGSERVICEFILE")):
        raise EvidenceError("rehearsal cannot use libpq service configuration")

    host = parameters.get("host")
    if host is None:
        host = os.getenv("PGHOST", "")
    hostaddr = parameters.get("hostaddr")
    if hostaddr is None:
        hostaddr = os.getenv("PGHOSTADDR", "")
    database = parameters.get("dbname")
    if database is None:
        database = os.getenv("PGDATABASE", "")
    if rehearsal and not database.endswith("_rehearsal"):
        raise EvidenceError("catalog rehearsal requires a local database named *_rehearsal")
    if approved_database is not None and database != approved_database:
        raise EvidenceError("catalog database name differs from live publication approval")
    if not rehearsal and (approved_database is None or database.endswith("_rehearsal")):
        raise EvidenceError("production publication requires a manifest-named database outside rehearsal")

    def local_host(value: str, *, address: bool = False) -> bool:
        if not value or "," in value or "[" in value or "]" in value:
            return False
        if not address and value.startswith("/"):
            return os.path.isabs(value)
        try:
            return ip_address(value).is_loopback
        except ValueError:
            return False

    if not host and not hostaddr:
        raise EvidenceError("rehearsal requires an explicit loopback host or local socket")
    if host and not local_host(host):
        raise EvidenceError("catalog rehearsal requires an explicit loopback host or local socket")
    if hostaddr and not local_host(hostaddr, address=True):
        raise EvidenceError("catalog rehearsal hostaddr must be a loopback IP address")
    if host.startswith("/") and hostaddr:
        raise EvidenceError("catalog rehearsal cannot combine a local socket with hostaddr")


def _source_observed_at(result: dict, directory: Path) -> datetime:
    # Segments are ordered by business dates, not by when their evidence was obtained.
    return max(
        _utc(_read_pinned(directory / f"{pin}.json", pin)["observed_at_utc"], "catalog source observation")
        for market in result["markets"].values()
        for pin in (market["snapshot_sha256"], *market["event_sha256"])
    )


def _review_bound_release(args: argparse.Namespace, target: date, pin: str, result: dict) -> None:
    """Report archive and roster checks even when the catalog cannot be staged."""
    try:
        release = _review_release(args, target, pin)
        if release is None:
            if args.record_rehearsal:
                raise EvidenceError("catalog rehearsal requires a verified release")
            return
        if args.automated_evidence_manifest:
            result["release_checks"] = {"archive_verified": True, "archive_sha256": release["archive_sha256"]}
        ordinary = None
        if args.ordinary_facts_review is not None:
            if "membership" not in result:
                raise EvidenceError("ordinary facts require a structurally verified catalog membership")
            ordinary = _review_ordinary_facts(
                args.ordinary_facts_review, release["ordinary_facts_review_sha256"], target, result["membership"],
            )
            if args.automated_evidence_manifest:
                result["release_checks"]["ordinary_facts_verified"] = True
        if result["decision"] != "evidence-verified":
            return
        if args.automated_evidence_manifest and result.get("source_authority_semantics_verified") is not True:
            raise EvidenceError("catalog source replay is incomplete")
        result["release"] = release
        if ordinary is not None:
            result["ordinary_facts_review"] = ordinary
        if args.review_formal_dated_recovery:
            result["formal_dated_recovery_reviewed"] = True
        if args.record_rehearsal:
            observed_at = _source_observed_at(result, args.evidence_root) if args.stage_dated_rehearsal else None
            result["rehearsal"] = _record_catalog_rehearsal(result, dated_observed_at=observed_at)
    except (EvidenceError, OSError) as exc:
        if not args.automated_evidence_manifest:
            raise
        result["decision"] = result["admission_decision"] = "no-go"
        result.pop("formal_dated_recovery_reviewed", None)
        result["admission_blockers"].append({"stage": "release", "reason": str(exc)})
        result.setdefault("release_checks", {"archive_verified": False})["error"] = str(exc)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target-trade-date", required=True)
    parser.add_argument("--approval", type=Path)
    parser.add_argument("--approval-sha256")
    parser.add_argument(
        "--automated-evidence-manifest", type=Path,
        help="run automated structural and provenance checks; never grants production admission",
    )
    parser.add_argument("--evidence-root", required=True, type=Path)
    release = parser.add_argument_group("optional release review", "Supply all five arguments to bind the catalog to a release.")
    release.add_argument("--release-archive", type=Path)
    release.add_argument("--release-receipt", type=Path)
    release.add_argument("--runtime-replay", type=Path)
    release.add_argument("--release-approval", type=Path)
    release.add_argument("--release-approval-sha256")
    release.add_argument("--ordinary-facts-review", type=Path, help="ordinary facts review pinned by the release approval")
    release.add_argument("--review-dated-rehearsal", action="store_true",
                         help="verify dated rehearsal members offline without connecting to a database")
    release.add_argument("--review-formal-dated-recovery", action="store_true",
                         help="verify formal dated recovery members and ordinary facts offline")
    parser.add_argument("--record-rehearsal", action="store_true", help="record verified evidence in the local rehearsal database")
    parser.add_argument("--stage-dated-rehearsal", action="store_true", help="stage a dated catalog alongside its rehearsal receipt")
    args = parser.parse_args()
    try:
        target = _day(args.target_trade_date, "target trade date")
        if bool(args.automated_evidence_manifest) == bool(args.approval or args.approval_sha256):
            raise EvidenceError("supply either an automated evidence manifest or both legacy approval arguments")
        if args.automated_evidence_manifest:
            manifest_path = args.automated_evidence_manifest
            try:
                manifest_info = manifest_path.lstat()
            except OSError as exc:
                raise EvidenceError("cannot read automated evidence manifest") from exc
            if not stat.S_ISREG(manifest_info.st_mode):
                raise EvidenceError("automated evidence manifest must be a regular non-link file")
            if manifest_info.st_size > 32 * 1024 * 1024:
                raise EvidenceError("automated evidence manifest exceeds the 32 MiB limit")
            try:
                with manifest_path.open("rb") as handle:
                    if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                        raise EvidenceError("automated evidence manifest must be a regular file")
                    manifest_bytes = handle.read(32 * 1024 * 1024 + 1)
            except OSError as exc:
                raise EvidenceError("cannot read automated evidence manifest") from exc
            if len(manifest_bytes) > 32 * 1024 * 1024:
                raise EvidenceError("automated evidence manifest exceeds the 32 MiB limit")
            try:
                manifest = json.loads(
                    manifest_bytes, object_pairs_hook=_unique_object, parse_constant=_reject_constant,
                )
            except EvidenceError:
                raise
            except (ValueError, RecursionError) as exc:
                raise EvidenceError("automated evidence manifest is not valid JSON") from exc
            manifest = _members(manifest, {
                "format", "scope", "target_trade_date", "cutoff", "markets", "transfers_sha256",
            }, "automated evidence manifest")
            if manifest["format"] != "markethub-catalog-automated-evidence-v1":
                raise EvidenceError("automated evidence manifest format differs")
            if _day(manifest["target_trade_date"], "manifest target") != target:
                raise EvidenceError("automated evidence manifest applies to a different target date")
            if manifest["scope"] != SCOPE or manifest["cutoff"] != CUTOFF_ID:
                raise EvidenceError("automated evidence manifest scope or cutoff differs")
            pin = sha256(manifest_bytes).hexdigest()
        else:
            if args.approval is None or args.approval_sha256 is None:
                raise EvidenceError("legacy approval path and SHA-256 are both required")
            approval = _read_pinned(args.approval, _digest(args.approval_sha256, "approval"))
            pin = args.approval_sha256
        if args.stage_dated_rehearsal and not args.record_rehearsal:
            raise EvidenceError("dated staging requires --record-rehearsal")
        if (args.review_dated_rehearsal or args.review_formal_dated_recovery) and (
            args.record_rehearsal or args.stage_dated_rehearsal
        ):
            raise EvidenceError("offline dated review cannot be combined with rehearsal recording")
        if args.review_formal_dated_recovery and target != FORMAL_DATED_RECOVERY_DAY:
            raise EvidenceError(f"formal dated recovery review requires target {FORMAL_DATED_RECOVERY_DAY}")
        result = (
            _automated_report(target, pin, manifest, args.evidence_root)
            if args.automated_evidence_manifest
            else _report(target, pin, approval, args.evidence_root)
        )
        _review_bound_release(args, target, pin, result)
    except (EvidenceError, OSError) as exc:
        result = {
            "decision": "no-go", "target_trade_date": args.target_trade_date,
            "blockers": [{"reason": str(exc)}], "production_admission": False,
        }
    print(json.dumps(result, ensure_ascii=True, sort_keys=True))
    return 0 if result["decision"] in {"evidence-verified", "automated-evidence-verified"} else NO_GO


if __name__ == "__main__":
    raise SystemExit(main())
