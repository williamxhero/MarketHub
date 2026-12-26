"""Verify a pinned factor basis and same-version inputs for the dated recovery."""

from dataclasses import dataclass
from pathlib import Path
import re

from preflight import (
    MARKET_PREFIXES, SHA256, child, exact_day, fact_number, ordinary_a_share, read_json, read_verified, require,
)


FORMAL_FACTOR_DAY = "2026-11-19"
APPROVAL_FORMAT = "markethub-dated-adjustment-basis-approval-v1"
AUTOMATED_APPROVAL_FORMAT = "markethub-dated-adjustment-basis-approval-v2"
SESSION_FORMAT = "markethub-adjustment-basis-session-v1"
SIDES = {"previous", "target", "next"}
DECIMAL_FACTOR = re.compile(r"[0-9]+(?:\.[0-9]+)?")


@dataclass(frozen=True)
class BasisSession:
    trade_date: str
    factors: dict[str, float | None]


@dataclass(frozen=True)
class AdjustmentBasis:
    approval_sha256: str
    sessions: dict[str, dict[str, BasisSession]]


def _has_fields(value: object, fields: set[str]) -> bool:
    return isinstance(value, dict) and set(value) == fields


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _verify_session(
    path: Path, member: dict, market: str, side: str, basis_id: str, target: dict[str, float],
) -> BasisSession:
    label = f"{market} {side}"
    document = read_json(child(path, member["file"]), member["sha256"])
    day = exact_day(member["trade_date"]).isoformat()
    require(
        _has_fields(document, {"format", "market", "trade_date", "basis_id", "rows"})
        and document["format"] == SESSION_FORMAT and document["market"] == market
        and document["trade_date"] == day and document["basis_id"] == basis_id
        and isinstance(document["rows"], list),
        f"factor session has a different market, date or basis: {label}",
    )
    factors: dict[str, float | None] = {}
    for row in document["rows"]:
        require(_has_fields(row, {"code", "adj_factor"}), f"invalid approved factor row: {label}")
        code, token = row["code"], row["adj_factor"]
        require(
            ordinary_a_share(market, code) and code in target and code not in factors,
            f"unexpected or repeated approved factor security: {label}",
        )
        if token is None and side != "target":
            factors[code] = None
        else:
            require(isinstance(token, str) and DECIMAL_FACTOR.fullmatch(token) is not None,
                    f"approved factor must be an exact positive decimal: {label} {code}")
            factor = fact_number(token)
            require(factor > 0, f"approved factor must be positive: {label} {code}")
            factors[code] = factor
    require(factors.keys() == target.keys(), f"approved factor keys differ from the write scope: {label}")
    if side == "target":
        require(day == FORMAL_FACTOR_DAY and factors == target,
                f"approved target factors differ from the reviewed recovery facts: {market}")
    return BasisSession(day, factors)


def verify_adjustment_basis(
    path: Path, pin: str, report: dict, facts: dict, manifest_path: Path,
) -> AdjustmentBasis:
    approval = read_json(path, pin)
    automated = isinstance(approval, dict) and approval.get("format") == AUTOMATED_APPROVAL_FORMAT
    fields = {"format", "target_trade_date", "fact_rehearsal_sha256", "basis", "raw_objects", "sessions"}
    fields.add("review_mode" if automated else "independent_basis_review")
    if not automated:
        fields.add("reviewed_by")
    require(
        _has_fields(approval, fields)
        and approval["format"] == (AUTOMATED_APPROVAL_FORMAT if automated else APPROVAL_FORMAT)
        and (approval["review_mode"] == "automated" if automated else
             approval["independent_basis_review"] is True and _text(approval["reviewed_by"]))
        and approval["target_trade_date"] == report["target_trade_date"] == FORMAL_FACTOR_DAY
        and approval["fact_rehearsal_sha256"] == report["fact_rehearsal_sha256"],
        "approval does not cover the exact dated adjustment facts",
    )
    basis = approval["basis"]
    require(
        _has_fields(basis, {"id", "provider", "release", "orientation", "anchor", "definition_sha256"})
        and all(_text(basis[key]) for key in ("id", "provider", "release", "anchor"))
        and basis["orientation"] == "raw_price_multiplier",
        "expected a fixed factor edition, absolute anchor and orientation",
    )
    manifest = read_json(manifest_path, report["fact_rehearsal_sha256"])
    source_pin = manifest["source_inputs"]["adj_factors_sha256"]
    objects = approval["raw_objects"]
    definition = basis["definition_sha256"]
    require(isinstance(objects, dict) and _text(definition) and definition in objects
            and isinstance(source_pin, str) and source_pin in objects and source_pin != definition,
            "approval must identify the basis definition and original recovery factor delivery")
    series = approval["sessions"]
    require(_has_fields(series, set(MARKET_PREFIXES)), "factor approval must cover both recovery markets")
    sessions: dict[str, dict[str, BasisSession]] = {}
    referenced = {definition}
    for market in MARKET_PREFIXES:
        target = {code: row["adj_factor"] for (venue, code), row in facts["adjustment_factors"].items()
                  if venue == market}
        require(target and _has_fields(series[market], SIDES),
                f"missing target or adjacent factor data for {market}")
        coverage = {}
        for side, member in series[market].items():
            require(_has_fields(member, {"trade_date", "file", "sha256", "raw_sha256"}),
                    f"invalid approved factor session: {market} {side}")
            pins = member["raw_sha256"]
            require(
                isinstance(pins, list) and bool(pins)
                and all(isinstance(item, str) and SHA256.fullmatch(item) is not None and item in objects
                        for item in pins)
                and len(pins) == len(set(pins)) and definition not in pins,
                f"missing or invalid original factor delivery: {market} {side}",
            )
            require(side != "target" or source_pin in pins,
                    f"target factor delivery differs from the recovery manifest: {market}")
            referenced.update(pins)
            coverage[side] = _verify_session(path.parent, member, market, side, basis["id"], target)
        require(coverage["previous"].trade_date < FORMAL_FACTOR_DAY < coverage["next"].trade_date,
                f"factor sessions do not bracket the target date: {market}")
        sessions[market] = coverage
    require(referenced == objects.keys(), "factor approval raw inventory differs from its referenced originals")
    for raw_pin, size in objects.items():
        require(type(size) is int and size > 0 and SHA256.fullmatch(raw_pin) is not None,
                "invalid original factor receipt")
        read_verified(child(path.parent, f"{raw_pin}.raw"), raw_pin, size=size)
    return AdjustmentBasis(pin, sessions)
