"""Verify the independent source review for the formal dated stock backfill."""

from datetime import date, datetime
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
import stat

from backfill_contracts import (
    MARKET_SCOPE,
    MONEY_FLOW_FIELDS,
    active_stock_universe,
    require_non_tushare_source_package,
    stock_universe_digest,
    unique_json_keys,
)


APPROVED_DAY = "20261119"
TARGET_TRADE_DATE = "2026-11-19"
# MarketHub #41 records the ordinary SH/SZ traded roster for this exact recovery.
TARGET_STOCK_UNIVERSE_SHA256 = "f46a35f56e840f2855a544fe9bd02db28215c5d7de6f4d190dbacf351f865cf3"
APPROVAL_FORMAT = "markethub-stock-backfill-source-approval-v1"
APPROVAL_PATH_ENV = "MARKETHUB_BACKFILL_SOURCE_APPROVAL"
APPROVAL_PIN_ENV = "MARKETHUB_BACKFILL_SOURCE_APPROVAL_SHA256"
APPROVAL_RAW_ENV = "MARKETHUB_BACKFILL_SOURCE_RAW_DIRECTORY"
MAX_APPROVAL_BYTES = 1024 * 1024
SHA256 = re.compile(r"[0-9a-f]{64}")
STAGE_UNITS = {
    "money_flow": dict.fromkeys(MONEY_FLOW_FIELDS, "yuan"),
    "market_indicators": {
        "turnover_rate": "percent",
        "total_mv": "ten_thousand_yuan",
        "float_mv": "ten_thousand_yuan",
        "total_share": "ten_thousand_shares",
        "float_share": "ten_thousand_shares",
        "free_share": "ten_thousand_shares",
        "dv_ratio": "percent",
        "dv_ttm": "percent",
    },
}


def includes_approved_day(start_date: str, end_date: str) -> bool:
    target = date.fromisoformat(TARGET_TRADE_DATE)
    return date.fromisoformat(start_date) <= target and (
        not end_date or target <= date.fromisoformat(end_date)
    )


def _digest(value: object) -> bool:
    return isinstance(value, str) and SHA256.fullmatch(value) is not None


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _has_fields(value: object, fields: set[str]) -> bool:
    return isinstance(value, dict) and set(value) == fields


def _reject_constant(constant: str) -> None:
    raise ValueError(f"invalid JSON constant in source approval: {constant}")


def _read_approval(path: Path, pin: str) -> dict:
    if not path.is_absolute() or not _digest(pin):
        raise ValueError("stock backfill source approval requires an absolute path and SHA-256")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("stock backfill source approval is not a regular file")
        data = stream.read(MAX_APPROVAL_BYTES + 1)
    if len(data) > MAX_APPROVAL_BYTES or sha256(data).hexdigest() != pin:
        raise ValueError("stock backfill source approval size or SHA-256 disagrees")
    return json.loads(data, object_pairs_hook=unique_json_keys, parse_constant=_reject_constant)


def _require_stage(stage: str, review: object, entry: dict, universe_pin: str) -> dict[str, int]:
    expected = {"provider", "raw_sha256", "raw_objects", "effective_trade_date", "source_published_at",
                "license_or_entitlement", "normalization", "fields"}
    if not _has_fields(review, expected):
        raise ValueError(f"invalid source approval stage: {stage}")
    if (review["effective_trade_date"] != TARGET_TRADE_DATE or review["provider"] != entry["provider"]
            or review["raw_sha256"] != entry["raw_sha256"]
            or not all(_text(review[key]) for key in ("license_or_entitlement", "normalization"))):
        raise ValueError(f"source approval does not match the dated input provenance: {stage}")
    require_non_tushare_source_package(review["provider"])
    published = review["source_published_at"]
    if published is not None and (
        not _text(published) or datetime.fromisoformat(published).utcoffset() is None
    ):
        raise ValueError(f"source publication time needs an explicit timezone: {stage}")
    fields = review["fields"]
    units = STAGE_UNITS[stage]
    if not _has_fields(fields, set(units)):
        raise ValueError(f"source approval does not cover every required field: {stage}")
    for field, unit in units.items():
        definition = fields[field]
        if (not _has_fields(definition, {"definition", "unit"}) or definition["unit"] != unit
                or not _text(definition["definition"])):
            raise ValueError(f"missing definition or incorrect normalized unit: {stage}.{field}")
    rows = entry["rows"]
    markets = {row["code"]: row["market"] for row in rows}
    if (len(markets) != len(rows) or stock_universe_digest(markets) != universe_pin
            or set(markets.values()) != set(MARKET_SCOPE.split(","))):
        raise ValueError(f"source approval stock universe disagrees with dated input: {stage}")
    objects = review["raw_objects"]
    if not isinstance(objects, list):
        raise ValueError(f"source approval raw objects must be a list: {stage}")
    result = {}
    for item in objects:
        if (not _has_fields(item, {"sha256", "size"})
                or not _digest(item["sha256"]) or type(item["size"]) is not int or item["size"] <= 0
                or item["sha256"] in result):
            raise ValueError(f"invalid or duplicated approved raw object: {stage}")
        result[item["sha256"]] = item["size"]
    if review["raw_sha256"] not in result:
        raise ValueError(f"dated input raw digest is not among the approved originals: {stage}")
    return result


def _require_raw_objects(directory: Path, objects: dict[str, int]) -> None:
    if not directory.is_absolute():
        raise ValueError("stock backfill raw evidence directory must be absolute")
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for pin, size in objects.items():
            raw = os.open(f"{pin}.raw", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            with os.fdopen(raw, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size != size or file_digest(stream, "sha256").hexdigest() != pin:
                    raise ValueError(f"approved stock backfill raw evidence size or SHA-256 disagrees: {pin}")
    finally:
        os.close(fd)


def review_source_approval(
    approval_path: Path, approval_sha256: str, raw_directory: Path, input_sha256: str, days: dict,
) -> str:
    """Return the roster digest accepted for this exact dated input and raw delivery."""
    review = _read_approval(approval_path, approval_sha256)
    fields = {"format", "target_trade_date", "market_scope", "stock_universe_sha256", "input_sha256",
              "independent_source_review", "reviewed_by", "stages"}
    if (not _has_fields(review, fields) or review["format"] != APPROVAL_FORMAT
            or review["target_trade_date"] != TARGET_TRADE_DATE or review["market_scope"] != MARKET_SCOPE
            or not _digest(input_sha256) or review["input_sha256"] != input_sha256
            or review["independent_source_review"] is not True or not _text(review["reviewed_by"])
            or review["stock_universe_sha256"] != TARGET_STOCK_UNIVERSE_SHA256 or set(days) != {APPROVED_DAY}
            or not _has_fields(review["stages"], set(STAGE_UNITS))):
        raise ValueError("source approval does not match the formal dated stock backfill")
    universe_pin = review["stock_universe_sha256"]
    objects: dict[str, int] = {}
    for stage, entry in days[APPROVED_DAY].items():
        for pin, size in _require_stage(stage, review["stages"][stage], entry, universe_pin).items():
            if objects.setdefault(pin, size) != size:
                raise ValueError(f"inconsistent approved raw evidence size: {pin}")
    _require_raw_objects(raw_directory, objects)
    return universe_pin


def require_approved_stock_quote(cursor) -> dict[str, str]:
    quote = cursor.execute(
        """
        select approval_sha256, fact_rehearsal_sha256, daily_values_sha256 as quote_values_sha256,
               catalog_release_review_sha256, catalog_recovery_identity_sha256
        from audit.stock_daily_formal_publication_review(%s::date)
        """,
        (TARGET_TRADE_DATE,),
    ).fetchone()
    if not quote or not all(_digest(value) for value in quote.values()):
        raise ValueError("formal stock finance backfill needs an approved dated quote publication review")
    return quote


def require_approved_stock_scope(cursor, stock_universe_sha256: str) -> None:
    require_approved_stock_quote(cursor)
    markets = active_stock_universe(APPROVED_DAY, cursor=cursor)
    if stock_universe_digest(markets) != stock_universe_sha256:
        raise ValueError("approved stock universe differs from committed dated quote coverage")
