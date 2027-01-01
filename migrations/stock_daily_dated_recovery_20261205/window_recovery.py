"""Read-only multi-session preflight for a reviewed factor-basis window."""

from __future__ import annotations

import argparse
import json
from argparse import Namespace
from dataclasses import dataclass
from datetime import date
from fractions import Fraction
from hashlib import sha256
from itertools import pairwise
from pathlib import Path

import psycopg
from adjustment_basis import DECIMAL_FACTOR, AdjustmentBasis
from preflight import (
    MARKET_PREFIXES,
    MAX_BYTES,
    SHA256,
    ScopeError,
    _ARCHIVED_RUNS,
    _prepare_recovery,
    child,
    exact_day,
    fact_number,
    ordinary_a_share,
    prepare_recovery,
    read_json,
    read_verified,
    require,
    scoped_rows,
)
from psycopg.rows import dict_row
from quotemux.infra.db import config
from recover import (
    BAND_COLUMNS,
    DAILY_COLUMNS,
    HALF_CENT,
    HALF_FACTOR_UNIT,
    adjusted_interval,
    check_existing,
    check_reference,
    checked_payload,
    factor_continuity,
    read_adjacent_rows,
    read_target,
    real_value,
    stored_coverage_scope,
)

WINDOW_APPROVAL_FORMAT = "markethub-dated-adjustment-window-approval-v1"
AUTOMATED_WINDOW_APPROVAL_FORMAT = "markethub-dated-adjustment-window-approval-v2"
WINDOW_INPUT_FORMAT = "markethub-dated-stock-recovery-window-v1"
WINDOW_SESSION_FORMAT = "markethub-adjustment-window-session-v1"
SIDES = {"previous", "target", "next"}
# Complete stored scope projection checked against the pinned applied archive.
_ADJACENT_EXIT = ("2026-11-12", "2026-11-13", "SZSE", "002731")
_ADJACENT_EXIT_SCOPE_PIN = "b634b24b1af5c40eedb4007a7adbd182335947db0be89d65d059c4a34bd5b6ab"


def _local_evidence_available(cursor, label: str, *, include_bands: bool = False) -> bool:
    relations = cursor.execute("""
        select names.name, relation.relkind,
               pg_catalog.row_security_active(relation.oid) as restricted,
               case relation.relkind
                   when 'r' then not exists (
                       select 1 from pg_catalog.pg_inherits child
                       where child.inhparent = relation.oid
                          or (child.inhrelid = relation.oid and not relation.relispartition)
                   )
                   when 'p' then not exists (
                       select 1 from pg_catalog.pg_partition_tree(relation.oid) partition
                       join pg_catalog.pg_class child on child.oid = partition.relid
                       where child.relkind not in ('r', 'p')
                   )
                   else false
               end as local_tables
        from unnest(%s::text[]) names(name)
        left join pg_catalog.pg_class relation
          on relation.oid = pg_catalog.to_regclass(names.name)
        """, ([
            "audit.stock_daily_recovery_scope", "ref.trade_calendar", "ref.stock",
            "fact.stock_daily_1d", "fact.stock_suspension_history",
        ] + (["fact.stock_price_band_daily"] if include_bands else []),)).fetchall()
    if any(row["name"] == "audit.stock_daily_recovery_scope" and row["relkind"] is None
           for row in relations):
        return False
    require(
        all(row["local_tables"] is True and row["restricted"] is False for row in relations),
        f"incomplete evidence visibility for {label}",
    )
    return True


def _pinned_adjacent_exit(
    cursor, day: str, neighbor_day: str, market: str, code: str, *, factor_missing: bool,
) -> bool:
    if (day, neighbor_day, market, code) != _ADJACENT_EXIT:
        return False
    label = f"reviewed adjacent exit: {market}:{code} {neighbor_day}"
    if not _local_evidence_available(cursor, label):
        return False
    receipts = cursor.execute("""
        select reference_sha256, notice_receipt_sha256, fact_rehearsal_sha256, reviewed_changes,
               baseline_active, baseline_halted, expected_priced, provisional_keys
        from audit.stock_daily_recovery_scope where trade_date = %s
        """, (neighbor_day,)).fetchall()
    if not receipts:
        return False
    require(len(receipts) == 1, f"duplicate coverage receipt for {label}")
    scope = dict(receipts[0])
    for field in ("reviewed_changes", "baseline_active", "baseline_halted", "expected_priced",
                  "provisional_keys"):
        scope[field] = scoped_rows(scope[field], field)
    require(
        _digest(scope) == _ADJACENT_EXIT_SCOPE_PIN,
        f"coverage receipt differs from the archived proof for {label}",
    )
    key = {"market": market, "code": code}
    changes = [row for row in scope["reviewed_changes"]
               if (row["market"], row["code"]) == (market, code)]
    require(
        len(changes) == 1
        and changes[0]["action"] == "delisted"
        and changes[0]["effective_date"] == neighbor_day
        and scope["baseline_active"].count(key) == 1
        and all(key not in scope[field] for field in
                ("baseline_halted", "expected_priced", "provisional_keys")),
        f"coverage receipt contradicts {label}",
    )
    require(factor_missing, f"approved next factor conflicts with {label}")
    live = cursor.execute("""
        select (
            select count(*) = 2 and count(distinct trade_date) = 2 and bool_and(is_open is true)
            from ref.trade_calendar
            where exchange = %(market)s and trade_date between %(day)s and %(next)s
        ) as calendar_matches, (
            select count(*) = 1 and bool_and(
                market = %(market)s and identity_status = 'authoritative'
                and isfinite(listed_date) and listed_date <= %(day)s
                and (delisted_date is null or delisted_date = %(next)s)
            )
            from ref.stock where code = %(code)s
        ) as identity_matches, not exists (
            select 1 from fact.stock_daily_1d
            where market = %(market)s and code = %(code)s and trade_date = %(next)s
        ) as no_daily, not exists (
            select 1 from fact.stock_suspension_history
            where market = %(market)s and code = %(code)s
              and (suspend_start_date is null or suspend_start_date <= %(next)s)
              and (suspend_end_date is null or suspend_end_date >= %(day)s)
        ) as no_suspension
        """, {"market": market, "code": code, "day": day, "next": neighbor_day}).fetchone()
    require(all(value is True for value in live.values()), f"live evidence contradicts {label}")
    return True


def _check_factor_path_edge(reachable, key, left, right) -> None:
    left_day, left_close, left_factor = left
    right_day, right_pre_close, right_factor = right
    last = reachable.get(key)
    if last is not None and last[0] == left_day:
        _, left_low, left_high = last
    else:
        factor = Fraction(str(left_factor))
        left_low = max(0, factor - HALF_FACTOR_UNIT)
        left_high = factor + HALF_FACTOR_UNIT

    left_price = Fraction(str(left_close))
    right_price = Fraction(str(right_pre_close))
    factor = Fraction(str(right_factor))
    # Project the feasible left interval through the overlapping adjusted prices.
    low = max(
        0,
        factor - HALF_FACTOR_UNIT,
        left_low * max(0, left_price - HALF_CENT) / (right_price + HALF_CENT),
    )
    high = factor + HALF_FACTOR_UNIT
    if right_price > HALF_CENT:
        high = min(high, left_high * (left_price + HALF_CENT) / (right_price - HALF_CENT))
    require(
        low <= high,
        f"factor path is infeasible for {key[0]}:{key[1]} on {right_day} (from {left_day})",
    )
    reachable[key] = (right_day, low, high)


def _window_market_continuity(
    cursor,
    day: str,
    market: str,
    daily: dict,
    approved_sessions: dict[str, Session],
    candidates: dict[str, dict[str, list[dict]]],
    reviewed_changes: list[dict],
    path_edges: dict[str, list[tuple]] | None = None,
    edition_boundaries: list | None = None,
) -> dict:
    neighbors = cursor.execute(
        """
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
        """,
        {"day": day, "market": market},
    ).fetchall()
    target_open = neighbors[0]["target_is_open"]
    target_session = approved_sessions["target"]
    require(
        target_open is True and target_session.trade_date == day,
        f"approved factor target has no matching open session: {market}",
    )
    expected_target = {code: row[-1] for (_, code), row in daily.items()}
    require(
        target_session.factors == expected_target,
        f"approved target factors differ from recovery: {market}",
    )
    unpaired = set(daily)
    result = {}
    for neighbor in neighbors:
        side, neighbor_day = neighbor["side"], neighbor["trade_date"]
        previous = side == "previous"
        approved = approved_sessions[side]
        require(
            neighbor_day is not None and approved.trade_date == neighbor_day,
            f"approved factor {side} does not match the adjacent open session: {market}",
        )
        lifecycle_waivers = set()
        for change in reviewed_changes:
            if change["market"] != market:
                continue
            effective = change["effective_date"]
            if previous and change["action"] == "listed" and neighbor_day < effective <= day:
                lifecycle_waivers.add((market, change["code"]))
            if not previous and change["action"] == "delisted" and day < effective <= neighbor_day:
                lifecycle_waivers.add((market, change["code"]))
        lifecycle_query = (
            "select code from ref.stock where market = %s and identity_status = 'authoritative' "
            "and listed_date > %s and listed_date <= %s"
            if previous
            else "select code from ref.stock where market = %s "
            "and identity_status = 'authoritative' "
            "and delisted_date > %s and delisted_date <= %s"
        )
        lifecycle_waivers.update(
            (market, row["code"])
            for row in scoped_rows(
                [{"market": market, **row} for row in cursor.execute(
                    lifecycle_query,
                    (market, neighbor_day, day) if previous else (market, day, neighbor_day),
                ).fetchall()],
                "adjacent lifecycle",
            )
        )
        lifecycle_waivers.intersection_update(daily)
        halted = {
            (market, row["code"])
            for row in scoped_rows([{"market": market, **row} for row in cursor.execute(
                """select code from fact.stock_suspension_history
                   where market = %s and status = 'suspended'
                     and suspend_start_date <= %s and suspend_end_date >= %s""",
                (market, neighbor_day, neighbor_day),
            ).fetchall()], "adjacent suspension")
        }
        waived = (lifecycle_waivers | halted) & set(daily)
        rows = (
            candidates[neighbor_day][market]
            if neighbor_day in candidates
            else read_adjacent_rows(cursor, neighbor_day, market)
        )
        compared_codes, disjoint = set(), []
        target_index = DAILY_COLUMNS.index("pre_close" if previous else "close")
        compared = 0
        for row in rows:
            key = row["market"], row["code"]
            if key not in daily:
                continue
            price, factor = row["close" if previous else "pre_close"], row["adj_factor"]
            if edition_boundaries is not None and neighbor_day not in candidates:
                # Only the quote comes from storage. A missing approved factor
                # must fail even when a legacy multiplier is available.
                factor = approved.factors.get(key[1])
                edition_boundaries.append(
                    (neighbor_day, market, key[1], side, price,
                     row["volume"], row["amount"], factor)
                )
            require(
                all(
                    real_value(value) and value > 0
                    for value in (price, factor, row["amount"], row["volume"])
                ),
                f"unusable adjacent traded quote: {market}:{key[1]} {neighbor_day}",
            )
            require(
                approved.factors.get(key[1]) == factor,
                f"factor differs from adjacent quote: {market}:{key[1]} {neighbor_day}",
            )
            require(
                key not in waived,
                f"a security is both traded and waived: {market}:{key[1]} {neighbor_day}",
            )
            compared_codes.add(key[1])
            compared += 1
            unpaired.discard(key)
            low, high = adjusted_interval(price, factor)
            target_low, target_high = adjusted_interval(daily[key][target_index], daily[key][-1])
            if high < target_low or target_high < low:
                disjoint.append(list(key))
            elif path_edges is not None and (previous or neighbor_day not in candidates):
                target = day, daily[key][target_index], daily[key][-1]
                adjacent = neighbor_day, price, factor
                left, right = (adjacent, target) if previous else (target, adjacent)
                path_edges[side].append((key, left, right))
        missing = {code for _, code in daily} - compared_codes
        exit_day, exit_neighbor, exit_market, exit_code = _ADJACENT_EXIT
        exit_key = exit_market, exit_code
        if (
            not previous
            and (day, neighbor_day, market) == (exit_day, exit_neighbor, exit_market)
            and exit_code in missing and exit_key not in lifecycle_waivers
        ):
            factor_missing = (
                exit_code not in approved.factors if neighbor_day in candidates
                else exit_code in approved.factors and approved.factors[exit_code] is None
            )
            if _pinned_adjacent_exit(cursor, day, neighbor_day, market, exit_code,
                                     factor_missing=factor_missing):
                waived.add(exit_key)
        missing -= {code for _, code in waived}
        require(not missing, f"approved {side} quote gap: {market} {sorted(missing)[:5]}")
        result[side] = {
            "trade_date": neighbor_day,
            "compared": compared,
            "missing": len(missing),
            "waived_missing": len(waived),
            "disjoint_keys": sorted(disjoint),
        }
    status = "incomplete" if target_open is not True or unpaired else "consistent"
    if any(result[side]["disjoint_keys"] for side in ("previous", "next")):
        status = "disjoint"
    return {
        **result,
        "target_is_open": target_open,
        "status": status,
        "unpaired_keys": [list(key) for key in sorted(unpaired)],
    }


def _window_factor_continuity(
    cursor, day, daily, basis, candidates, reviewed_changes, path_edges=None,
    edition_boundaries=None,
) -> dict:
    per_market = {}
    for market in sorted({venue for venue, _ in daily} | set(MARKET_PREFIXES)):
        scoped = {key: row for key, row in daily.items() if key[0] == market}
        per_market[market] = _window_market_continuity(
            cursor,
            day,
            market,
            scoped,
            basis.sessions[market],
            candidates,
            reviewed_changes,
            path_edges,
            edition_boundaries,
        )
    combined = {}
    for side in ("previous", "next"):
        reports = [data[side] for data in per_market.values()]
        dates = {item["trade_date"] for item in reports}
        combined[side] = {
            "trade_date": next(iter(dates)) if len(dates) == 1 else None,
            "compared": sum(item["compared"] for item in reports),
            "missing": sum(item["missing"] for item in reports),
            "disjoint_keys": sorted(key for item in reports for key in item["disjoint_keys"]),
        }
    statuses = {item["status"] for item in per_market.values()}
    status = (
        "disjoint"
        if "disjoint" in statuses
        else "consistent"
        if statuses == {"consistent"}
        else "incomplete"
    )
    return {
        **combined,
        "status": status,
        "unpaired_keys": sorted(
            key for item in per_market.values() for key in item["unpaired_keys"]
        ),
        "markets": per_market,
    }


def _diagnostic_basis(basis: AdjustmentBasis, daily: dict) -> AdjustmentBasis:
    """Project approved sessions to target-day keys for the legacy diagnostic."""
    scope_codes = {
        market: {code for venue, code in daily if venue == market} for market in MARKET_PREFIXES
    }
    return AdjustmentBasis(
        basis.approval_sha256,
        {
            market: {
                side: Session(
                    session.trade_date,
                    {
                        code: value
                        for code, value in session.factors.items()
                        if code in scope_codes[market]
                    },
                )
                for side, session in series.items()
            }
            for market, series in basis.sessions.items()
        },
    )


def _object(value: object, fields: set[str], label: str) -> dict:
    require(isinstance(value, dict) and set(value) == fields, f"invalid {label} fields")
    return value


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


@dataclass(frozen=True)
class Session:
    trade_date: str
    factors: dict[str, float | None]


@dataclass(frozen=True)
class WindowBasis:
    approval_sha256: str
    provider: str
    release: str
    basis_id: str
    sessions: dict[str, dict[str, Session]]


def read_window(path: Path, pin: str) -> tuple[dict, list[tuple[dict, dict, dict]]]:
    manifest = read_json(path, pin)
    _object(
        manifest,
        {"format", "sessions", "window_basis_approval", "window_basis_approval_sha256"},
        "window manifest",
    )
    require(
        manifest["format"] == WINDOW_INPUT_FORMAT
        and isinstance(manifest["sessions"], list)
        and len(manifest["sessions"]) >= 2,
        "expected at least two recovery sessions",
    )
    records, dates = [], []
    for entry in manifest["sessions"]:
        _object(
            entry,
            {
                "trade_date",
                "reference",
                "reference_sha256",
                "notices",
                "notices_sha256",
                "facts",
                "facts_sha256",
            },
            "window session input",
        )
        require(
            isinstance(entry["trade_date"], str) and entry["trade_date"] not in dates,
            "duplicate or invalid window date",
        )
        day = date.fromisoformat(entry["trade_date"]).isoformat()
        require(day == entry["trade_date"], "invalid window date form")
        dates.append(entry["trade_date"])
        folder = path.parent / day
        paths = {}
        for field in ("reference", "notices", "facts"):
            member = entry[field]
            require(
                isinstance(member, str) and member.startswith(day + "/"),
                "window evidence must be stored in its dated subdirectory",
            )
            paths[field] = child(folder, member[len(day) + 1 :])
        args = Namespace(
            **{
                **entry,
                **paths,
            }
        )
        records.append(prepare_recovery(args))
    require(dates == sorted(dates), "window dates are out of order")
    return manifest, records


def _source_factor_pins(manifest_path: Path, manifest: dict) -> dict[str, str]:
    pins = {}
    for entry in manifest["sessions"]:
        day = entry["trade_date"]
        folder = manifest_path.parent / day
        facts_path = child(folder, entry["facts"][len(day) + 1 :])
        facts = read_json(facts_path, entry["facts_sha256"])
        source_inputs = facts.get("source_inputs")
        require(isinstance(source_inputs, dict), "fact rehearsal omits original source pins")
        factor_pin = source_inputs.get("adj_factors_sha256")
        require(
            isinstance(factor_pin, str) and SHA256.fullmatch(factor_pin),
            "fact rehearsal omits the original factor delivery digest",
        )
        pins[day] = factor_pin
    return pins


def verify_window_basis(
    path: Path,
    pin: str,
    dates: list[str],
    daily: dict[str, dict[tuple[str, str], tuple]],
    reports: dict[str, dict],
    source_factor_pins: dict[str, str],
) -> WindowBasis:
    approval = read_json(path, pin)
    automated = isinstance(approval, dict) and approval.get("format") == AUTOMATED_WINDOW_APPROVAL_FORMAT
    approval_fields = {
        "format",
        "start_trade_date",
        "end_trade_date",
        "fact_rehearsal_sha256",
        "basis",
        "raw_objects",
        "sessions",
    }
    approval_fields.add("review_mode" if automated else "independent_basis_review")
    if not automated:
        approval_fields.add("reviewed_by")
    _object(
        approval,
        approval_fields,
        "window basis approval",
    )
    fact_window = sha256(
        json.dumps(
            [
                {"trade_date": day, "fact_rehearsal_sha256": reports[day]["fact_rehearsal_sha256"]}
                for day in dates
            ],
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("ascii")
    ).hexdigest()
    require(
        approval["format"] == (AUTOMATED_WINDOW_APPROVAL_FORMAT if automated else WINDOW_APPROVAL_FORMAT)
        and (approval["review_mode"] == "automated" if automated else
             approval["independent_basis_review"] is True and _text(approval["reviewed_by"]))
        and approval["start_trade_date"] == dates[0]
        and approval["end_trade_date"] == dates[-1]
        and approval["fact_rehearsal_sha256"] == fact_window
        and SHA256.fullmatch(approval["fact_rehearsal_sha256"]),
        "approval does not cover this exact automatically reviewed window",
    )
    archive_pins = {report["native_release_archive_sha256"] for report in reports.values()}
    catalog_releases = {report["baseline_release"] for report in reports.values()}
    require(
        len(archive_pins) == 1
        and all(isinstance(v, str) and SHA256.fullmatch(v) for v in archive_pins)
        and len(catalog_releases) == 1
        and all(_text(v) for v in catalog_releases),
        "window sessions use different native release archives or catalog releases",
    )
    basis = _object(
        approval["basis"],
        {"id", "provider", "release", "orientation", "anchor", "definition_sha256"},
        "basis",
    )
    require(
        all(_text(basis[k]) for k in ("id", "provider", "release", "anchor"))
        and basis["orientation"] == "raw_price_multiplier"
        and SHA256.fullmatch(basis["definition_sha256"]),
        "basis lacks provider release, orientation, anchor, or definition",
    )
    objects = approval["raw_objects"]
    require(
        isinstance(objects, dict) and basis["definition_sha256"] in objects,
        "basis definition is absent from the raw inventory",
    )
    require(
        set(source_factor_pins.values()) <= set(objects),
        "window raw inventory omits an original factor delivery",
    )
    for digest, size in objects.items():
        require(
            isinstance(digest, str) and SHA256.fullmatch(digest) and type(size) is int and size > 0,
            "invalid raw object inventory",
        )
        read_verified(child(path.parent, digest + ".raw"), digest, size=size)
    raw_pins = set()
    source_sessions = approval["sessions"]
    require(
        isinstance(source_sessions, dict) and set(source_sessions) == set(dates),
        "window basis dates differ from fact dates",
    )
    parsed, session_proofs = {}, {}
    for day in dates:
        parsed[day] = {}
        markets = _object(source_sessions[day], set(MARKET_PREFIXES), "market sessions")
        for market in MARKET_PREFIXES:
            expected = {
                code: row[-1] for (venue, code), row in daily[day].items() if venue == market
            }
            require(expected, f"no {market} facts on {day}")
            sides = _object(markets[market], SIDES, f"{market} sides")
            parsed[day][market] = {}
            for side in SIDES:
                item = _object(
                    sides[side], {"trade_date", "file", "sha256", "raw_sha256"}, "session ref"
                )
                pins = item["raw_sha256"]
                require(
                    isinstance(pins, list)
                    and bool(pins)
                    and len(pins) == len(set(pins))
                    and all(
                        isinstance(v, str) and SHA256.fullmatch(v) and v in objects for v in pins
                    ),
                    "session has an unapproved raw reference",
                )
                require(
                    basis["definition_sha256"] not in pins,
                    "basis definition cannot substitute for a session source delivery",
                )
                raw_pins.update(pins)
                source = read_json(child(path.parent, item["file"]), item["sha256"])
                _object(
                    source, {"format", "market", "trade_date", "basis_id", "rows"}, "basis session"
                )
                require(
                    source["format"] == WINDOW_SESSION_FORMAT
                    and source["market"] == market
                    and source["trade_date"] == item["trade_date"]
                    and source["basis_id"] == basis["id"]
                    and isinstance(source["rows"], list),
                    "session identity or basis changed",
                )
                session_day = source["trade_date"]
                require(
                    isinstance(session_day, str)
                    and date.fromisoformat(session_day).isoformat() == session_day,
                    "factor session has an invalid trade date",
                )
                expected_day = session_day if session_day in daily else day
                expected_codes = {code for (venue, code) in daily[expected_day] if venue == market}
                factors: dict[str, float | None] = {}
                for row in source["rows"]:
                    _object(row, {"code", "adj_factor"}, "factor row")
                    code, token = row["code"], row["adj_factor"]
                    require(
                        ordinary_a_share(market, code)
                        and code in expected_codes and code not in factors,
                        "unexpected or duplicate basis factor",
                    )
                    if token is None and side != "target":
                        factors[code] = None
                    else:
                        require(
                            isinstance(token, str)
                            and DECIMAL_FACTOR.fullmatch(token) is not None
                            and len(token.partition(".")[2]) <= 12,
                            "invalid factor value or precision",
                        )
                        factor = fact_number(token)
                        require(factor > 0, "invalid factor value or precision")
                        factors[code] = factor
                require(
                    factors.keys() == expected_codes,
                    "basis factor coverage differs from its session facts",
                )
                if session_day in source_factor_pins:
                    require(
                        source_factor_pins[session_day] in pins,
                        "session approval omits the pinned original factor delivery",
                    )
                session = Session(item["trade_date"], factors)
                proof_key = (session.trade_date, market)
                proof = (item["sha256"], tuple(sorted(pins)))
                if proof_key in session_proofs:
                    require(
                        session_proofs[proof_key] == proof,
                        "references to a shared factor session use different evidence",
                    )
                session_proofs[proof_key] = proof
                if side == "target":
                    require(session.trade_date == day, "target basis session has the wrong date")
                    expected = {
                        code: row[-1]
                        for (venue, code), row in daily[day].items()
                        if venue == market
                    }
                    require(
                        factors == expected, "target basis factors differ from the reviewed facts"
                    )
                else:
                    require(
                        (side == "previous" and session.trade_date < day)
                        or (side == "next" and session.trade_date > day),
                        "neighbor basis session does not bracket target",
                    )
                parsed[day][market][side] = session
    require(
        raw_pins | {basis["definition_sha256"]} == set(objects),
        "window raw inventory has unreferenced material",
    )
    for left, right in pairwise(dates):
        for market in MARKET_PREFIXES:
            require(
                parsed[left][market]["next"] == parsed[right][market]["target"]
                and parsed[right][market]["previous"] == parsed[left][market]["target"],
                "adjacent targets do not share exact basis sessions",
            )
    return WindowBasis(pin, basis["provider"], basis["release"], basis["id"], parsed)


def preview_window(conn, manifest_path: Path, manifest_pin: str, expected_database: str) -> dict:
    """Evaluate a reviewed window in a single database snapshot. This function never writes."""
    return _preview(conn, manifest_path, manifest_pin, expected_database, edition=False)


EDITION_FORMAT = "markethub-isolated-factor-edition-v1"


def _encode(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def _digest(value) -> str:
    return sha256(_encode(value)).hexdigest()


def _legacy_receipt(cursor, report):
    # The stored receipt pins the original fact package. Validate every other
    # field against the new evidence and retain both pins in the sidecar.
    available = cursor.execute(
        "select to_regclass('audit.stock_daily_recovery_scope') is not null as present"
    ).fetchone()["present"]
    if not available:
        return report
    row = cursor.execute(
        "select fact_rehearsal_sha256 from audit.stock_daily_recovery_scope where trade_date=%s",
        (report["target_trade_date"],),
    ).fetchone()
    if row is None:
        return report
    pin = row["fact_rehearsal_sha256"]
    require(isinstance(pin, str) and SHA256.fullmatch(pin), "invalid historical fact receipt")
    return {**report, "fact_rehearsal_sha256": pin}


def _edition_session(daily, bands, stored, stored_bands):
    require(stored.keys() == daily.keys(), "edition requires exact stored daily keys")
    require(stored_bands.keys() == bands.keys(), "edition requires exact stored band keys")
    factors = []
    for key in sorted(daily):
        require(stored[key][:-1] == daily[key][:-1], f"stored quote differs for {key}")
        old, new = stored[key][-1], daily[key][-1]
        require(old is None or (real_value(old) and old > 0), f"invalid legacy factor for {key}")
        factors.append([*key, old, new])
    return {
        "stored_daily_sha256": _digest([(*k, *stored[k]) for k in sorted(stored)]),
        "stored_bands_sha256": _digest([(*k, *stored_bands[k]) for k in sorted(stored_bands)]),
        "changed_nonempty": sum(old is not None and old != new for _, _, old, new in factors),
        "factors": factors,
    }


# Digests of the four historical pins below, independently reconstructed from
# the scoped applied receipts. They also allow offline readback without a DB.
_APPLIED_IDENTITIES = {
    "2026-11-19": "b7a8da8f3e3c2b16558efddda097fe6803fac593fa4e23b297548f16ffb46f88",
    "2026-11-20": "02dae9237420d79663f6ddee15f43e480ab28f0523f3a12d3a01f2c029f40de2",
}
_APPLIED_FIELDS = (
    "applied_coverage_scope_sha256", "applied_reference_sha256",
    "applied_notice_receipt_sha256", "stored_fact_rehearsal_sha256",
)


def _applied_window(root: Path, manifest_path: Path, manifest: dict, prepared: dict) -> dict:
    require(list(prepared) == list(_APPLIED_IDENTITIES), "unexpected applied edition dates")
    archived = {}
    for day in prepared:
        folder = root / day
        path = folder / "apply-result.json"
        run = read_json(path, _ARCHIVED_RUNS[day])
        args = Namespace(
            trade_date=day, reference=folder / "reference.json", notices=folder / "notices.json",
            facts=folder / "facts.json", reference_sha256=run["reference_sha256"],
            notices_sha256=run["notice_receipt_sha256"], facts_sha256=run["fact_rehearsal_sha256"],
        )
        old, baseline, facts = _prepare_recovery(args, applied_receipt=path)
        archived[day] = (old, baseline, *checked_payload(facts))

    # The second applied observation records the complete provisional identity
    # inserted on the first day and the authoritative pre-exit identity.
    controls = {row["code"]: row["reference"] for row in archived["2026-11-20"][1]["controls"]}
    listing = controls["688827"]
    for entry in manifest["sessions"]:
        day = entry["trade_date"]
        report, snapshot, _, _ = prepared[day]
        old, baseline, _, _ = archived[day]
        expected = [x for x in baseline["active"] if x != {"market": "SZSE", "code": "002731"}]
        order = lambda row: (row["market"], row["code"])
        require(
            sorted(snapshot["active"], key=order) == sorted(expected, key=order)
            and sorted(snapshot["halted"], key=order) == sorted(baseline["halted"], key=order)
            and snapshot["controls"] == [{"market": "SHSE", "code": "688827", "reference": listing}]
            and report["priced"] == old["priced"] and report["suspended"] == old["suspended"]
            and report["reviewed_changes"] == old["reviewed_changes"][:1],
            f"unexpected change to applied scope on {day}",
        )
        # Compare the complete citation, including page and URL, as well as
        # the PDF digest checked by the dated roster verifier.
        original = read_json(root / day / "notices.json", old["notice_receipt_sha256"])
        event, = [x for x in original["identity_differences"]
                  if x["market"] == "SHSE" and x["code"] == "688827"]
        notices = read_json(manifest_path.parent / entry["notices"], report["notice_receipt_sha256"])
        facts = read_json(manifest_path.parent / entry["facts"], report["fact_rehearsal_sha256"])
        require(
            notices["identity_differences"] == [{**event, "production_reference": listing}]
            and notices.get("original_sha256", old["notice_receipt_sha256"]) == old["notice_receipt_sha256"]
            and facts.get("historical_manifest", old["fact_rehearsal_sha256"]) == old["fact_rehearsal_sha256"],
            f"edition differs from applied source evidence on {day}",
        )
    return archived


def _check_applied_catalog(cursor, archived: dict) -> None:
    require(_local_evidence_available(cursor, "applied edition", include_bands=True),
            "missing applied coverage schema")
    controls = archived["2026-11-20"][1]["controls"]
    expected = [dict(row["reference"]) for row in controls]
    for row in expected:
        if row["code"] == "002731":
            row["delisted_date"] = "2026-11-13"
    observed = cursor.execute("""
        select market, code, listed_date::text as listed_date, delisted_date::text as delisted_date,
               identity_status, identity_source, authority_provider, authority_input_id
        from ref.stock where code in ('688827', '002731') order by market, code
    """).fetchall()
    require(observed == sorted(expected, key=lambda row: (row["market"], row["code"])),
            "missing, ambiguous or conflicting applied stock identities")
    conflict = cursor.execute("""
        select exists (
            select 1 from fact.stock_suspension_history
            where (market, code) in (('SHSE', '688827'), ('SZSE', '002731'))
              and (suspend_start_date is null or suspend_start_date <= date '2026-11-20')
              and (suspend_end_date is null or suspend_end_date >= date '2026-11-19')
        ) as conflict
    """).fetchone()
    require(conflict["conflict"] is False, "suspension contradicts applied stock identities")


def preview_edition(
    conn, manifest_path: Path, manifest_pin: str, expected_database: str, *,
    applied_root: Path | None = None,
) -> dict:
    """Build an isolated review artifact. No database or publication state is changed."""
    result = _preview(conn, manifest_path, manifest_pin, expected_database,
                      edition=True, applied_root=applied_root)
    result["snapshot_sha256"] = _snapshot_digest(result)
    for session, continuity in zip(
        result["sessions"], result["factor_continuity_joint_window"], strict=True
    ):
        session["session_sha256"] = _session_digest(result, session, continuity)
    _validate_edition(result)
    result["edition_id"] = _digest(result)
    require(len(_encode(result)) + 2 <= MAX_BYTES, "edition exceeds the local evidence limit")
    return result


def _snapshot_digest(doc):
    # Bind each slice to the entire observed window, including other days
    # whose stored values may differ under the same approved source release.
    return _digest([
        [{k: v for k, v in row.items() if k != "session_sha256"} for row in doc["sessions"]],
        doc["factor_continuity_joint_window"],
    ])


def _session_digest(doc, session, continuity):
    # Make a slice from a different release detectable even after repackaging.
    return _digest([
        doc["manifest_sha256"], doc["window_basis_approval_sha256"], doc["basis_id"],
        doc["provider"], doc["release"], doc["database"], doc["boundary_sha256"],
        doc["snapshot_sha256"],
        {k: v for k, v in session.items() if k != "session_sha256"}, continuity,
    ])


def _validate_session(doc, session, continuity):
    require(isinstance(session, dict) and isinstance(continuity, dict), "invalid edition session")
    day = session.get("trade_date")
    require(isinstance(day, str) and exact_day(day), "invalid edition date")
    require(
        continuity.get("trade_date") == day and continuity.get("status") == "consistent"
        and continuity.get("unpaired_keys") == []
        and session.get("session_sha256") == _session_digest(doc, session, continuity),
        "edition session mismatch",
    )
    for field in (
        "reference_sha256", "notice_receipt_sha256", "fact_rehearsal_sha256",
        "native_release_archive_sha256", "coverage_scope_sha256",
        "stored_daily_sha256", "stored_bands_sha256",
    ):
        require(_pin(session.get(field)), f"missing edition evidence: {field}")
    require(
        _text(session.get("baseline_release"))
        and type(session.get("coverage_schema_ready")) is bool
        and type(session.get("missing_reference")) is int and session["missing_reference"] >= 0,
        "invalid edition reference",
    )
    old_pin = session.get("stored_fact_rehearsal_sha256")
    require(
        type(session.get("coverage_receipt_exists")) is bool
        and "stored_fact_rehearsal_sha256" in session
        and (not session["coverage_receipt_exists"] or session["coverage_schema_ready"])
        and (_pin(old_pin) if session["coverage_receipt_exists"] else old_pin is None),
        "invalid stored receipt observation",
    )
    if doc["stored_fact_receipt_verified"]:
        require(
            session["coverage_receipt_exists"] and session["missing_reference"] == 0
            and session.get("empty_factor") == 0 and day in _APPLIED_IDENTITIES
            and session.get("applied_receipt_sha256") == _ARCHIVED_RUNS[day]
            and _digest({k: session.get(k) for k in _APPLIED_FIELDS}) == _APPLIED_IDENTITIES[day],
            "invalid applied edition evidence",
        )
    else:
        require(not any(k.startswith("applied_") for k in session), "unexpected applied evidence")
    rows = session.get("factors")
    require(isinstance(rows, list) and rows, "missing edition factors")
    sizes = dict.fromkeys(MARKET_PREFIXES, 0)
    last = None
    changed = empty = 0
    for row in rows:
        require(isinstance(row, list) and len(row) == 4, "invalid edition factor row")
        market, code, old, new = row
        require(
            ordinary_a_share(market, code) and (last is None or last < (market, code))
            and (old is None or (real_value(old) and old > 0)) and real_value(new) and new > 0,
            "invalid or unordered edition factor",
        )
        sizes[market] += 1
        last = market, code
        empty += old is None
        changed += old is not None and old != new
    for field, expected in (
        ("empty_factor", empty), ("changed_nonempty", changed), ("existing_daily", len(rows)),
        ("missing_daily", 0), ("missing_bands", 0),
    ):
        require(type(session.get(field)) is int and session[field] == expected, f"invalid {field}")
    markets = _object(continuity.get("markets"), set(MARKET_PREFIXES), "edition markets")
    for market, size in sizes.items():
        data = markets[market]
        require(
            size and isinstance(data, dict) and data.get("status") == "consistent"
            and data.get("target_is_open") is True and data.get("unpaired_keys") == [],
            "invalid market continuity",
        )
        for name in ("previous", "next"):
            side = data.get(name)
            require(
                isinstance(side, dict) and side.get("missing") == 0
                and side.get("disjoint_keys") == []
                and all(type(side.get(k)) is int and side[k] >= 0
                        for k in ("compared", "waived_missing"))
                and side["compared"] + side["waived_missing"] == size,
                "incomplete edition boundary",
            )


def _pin(value):
    return isinstance(value, str) and SHA256.fullmatch(value) is not None


def _validate_edition(doc):
    require(
        doc.get("format") == EDITION_FORMAT and doc.get("mode") == "isolated_review"
        and doc.get("read_only") is True and doc.get("production_admission") is False
        and type(doc.get("production_writes")) is int and doc["production_writes"] == 0
        and type(doc.get("stored_fact_receipt_verified")) is bool
        and doc.get("external_capture_or_fetch") is False
        and doc.get("continuity_mode") == "reviewed_edition_with_stored_quotes"
        and doc.get("factor_columns") == ["market", "code", "stored", "reviewed"],
        "invalid isolated edition contract",
    )
    require(
        all(_text(doc.get(k)) for k in ("basis_id", "release", "database", "provider"))
        and all(_pin(doc.get(k)) for k in (
            "window_basis_approval_sha256", "manifest_sha256", "boundary_sha256",
            "window_fact_rehearsal_sha256", "snapshot_sha256",
        )),
        "missing edition identity",
    )
    sessions, joint = doc.get("sessions"), doc.get("factor_continuity_joint_window")
    require(
        isinstance(sessions, list) and isinstance(joint, list) and len(sessions) == len(joint) >= 2,
        "invalid edition window",
    )
    for session, continuity in zip(sessions, joint, strict=True):
        _validate_session(doc, session, continuity)
    require(doc["snapshot_sha256"] == _snapshot_digest(doc), "mixed edition snapshots")
    dates = [s["trade_date"] for s in sessions]
    if doc["stored_fact_receipt_verified"]:
        require(dates == list(_APPLIED_IDENTITIES), "invalid applied edition window")
    for i, joint_day in enumerate(joint):
        for side, step in (("previous", -1), ("next", 1)):
            edges = [row[side] for row in joint_day["markets"].values()]
            for edge in edges:
                neighbor = edge.get("trade_date")
                require(
                    isinstance(neighbor, str) and exact_day(neighbor)
                    and (neighbor < dates[i] if step < 0 else neighbor > dates[i])
                    and (not 0 <= i + step < len(dates) or neighbor == dates[i + step]),
                    "invalid edition neighbor",
                )
            neighbors = {edge["trade_date"] for edge in edges}
            require(
                joint_day.get(side) == {
                    "trade_date": next(iter(neighbors)) if len(neighbors) == 1 else None,
                    "compared": sum(edge["compared"] for edge in edges),
                    "missing": 0,
                    "disjoint_keys": [],
                },
                "edition boundary totals differ",
            )
    require(
        len({s["native_release_archive_sha256"] for s in sessions}) == 1
        and len({s["baseline_release"] for s in sessions}) == 1,
        "mixed edition source releases",
    )
    window = [{k: s[k] for k in ("trade_date", "fact_rehearsal_sha256")} for s in sessions]
    require(
        dates == sorted(set(dates)) and _digest(window) == doc["window_fact_rehearsal_sha256"],
        "edition window identity mismatch",
    )


def read_edition(path: Path, file_sha256: str, edition_id: str) -> dict:
    """Read only an explicitly pinned review artifact, with no current/latest fallback."""
    doc = read_json(path, file_sha256, parse_float=fact_number)
    require(
        isinstance(edition_id, str) and SHA256.fullmatch(edition_id)
        and doc.get("edition_id") == edition_id
        and _digest({k: v for k, v in doc.items() if k != "edition_id"}) == edition_id,
        "factor edition identity mismatch",
    )
    _validate_edition(doc)
    return doc


def _preview(conn, manifest_path, manifest_pin, expected_database, *, edition: bool,
             applied_root: Path | None = None) -> dict:
    require(edition or applied_root is None, "applied evidence requires an isolated edition")
    manifest, records = read_window(manifest_path, manifest_pin)
    dates = [r[0]["target_trade_date"] for r in records]
    require(
        dates == sorted(dates) and len(set(dates)) == len(dates), "duplicate or unordered dates"
    )
    prepared = {}
    for report, snapshot, facts in records:
        daily, bands = checked_payload(facts)
        prepared[report["target_trade_date"]] = (report, snapshot, daily, bands)
    archived = (_applied_window(applied_root, manifest_path, manifest, prepared)
                if applied_root is not None else None)
    basis = verify_window_basis(
        child(manifest_path.parent, manifest["window_basis_approval"]),
        manifest["window_basis_approval_sha256"],
        dates,
        {day: row[2] for day, row in prepared.items()},
        {day: row[0] for day, row in prepared.items()},
        _source_factor_pins(manifest_path, manifest),
    )
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute("set transaction isolation level repeatable read read only")
        if edition:
            # PostgreSQL aborts if a policy would silently hide inventory.
            cursor.execute("set local row_security = off")
        cursor.execute("set local statement_timeout = '60s'")
        cursor.execute("set local lock_timeout = '2s'")
        transaction = cursor.execute("""
            select current_database() as name,
                   current_setting('transaction_read_only') as read_only,
                   current_setting('transaction_isolation') as isolation
        """).fetchone()
        database = transaction["name"]
        require(
            transaction["read_only"] == "on" and transaction["isolation"] == "repeatable read",
            "window preflight transaction is not repeatable-read and read-only",
        )
        require(database == expected_database, "connected to a different database")
        if archived is not None:
            _check_applied_catalog(cursor, archived)
        first, last = date.fromisoformat(dates[0]), date.fromisoformat(dates[-1])
        calendar = cursor.execute(
            """
            select exchange, trade_date::text, is_open from ref.trade_calendar
            where exchange in ('SHSE','SZSE') and trade_date between %s and %s
            order by exchange,trade_date
        """,
            (first, last),
        ).fetchall()
        sessions = {}
        for market in MARKET_PREFIXES:
            rows = [r["trade_date"] for r in calendar if r["exchange"] == market and r["is_open"]]
            require(
                rows == dates, f"{market} calendar is missing or adds a session inside the window"
            )
            sessions[market] = rows
        candidates = {day: {} for day in dates}
        for day, (_, _, daily, _) in prepared.items():
            for market in MARKET_PREFIXES:
                candidates[day][market] = [
                    {
                        "market": k[0],
                        "code": k[1],
                        "close": v[3],
                        "pre_close": v[8],
                        "adj_factor": v[-1],
                        "amount": v[5],
                        "volume": v[4],
                    }
                    for k, v in daily.items()
                    if k[0] == market
                ]
        summaries, continuity_before, continuity_joint = [], [], []
        reachable = {}
        boundaries = [] if edition else None
        for day in dates:
            report, snapshot, daily, bands = prepared[day]
            for market in MARKET_PREFIXES:
                require(
                    cursor.execute(
                        "select exists(select 1 from ref.trade_calendar where exchange=%s "
                        "and trade_date=%s and is_open)",
                        (market, day),
                    ).fetchone()["exists"],
                    f"{market} target is not an open session: {day}",
                )
            missing_references = check_reference(cursor, snapshot, report)
            receipt_snapshot = snapshot
            if archived is not None:
                receipt_report, receipt_snapshot, old_daily, old_bands = archived[day]
                count = cursor.execute(
                    "select count(*) as n from audit.stock_daily_recovery_scope where trade_date=%s",
                    (day,),
                ).fetchone()["n"]
                require(count == 1, f"missing or duplicate applied receipt on {day}")
            else:
                receipt_report = _legacy_receipt(cursor, report) if edition else report
            receipt_exists, coverage_scope, schema_ready = stored_coverage_scope(
                cursor,
                receipt_report,
                receipt_snapshot,
                apply=False,
            )
            current_daily = read_target(cursor, "stock_daily_1d", DAILY_COLUMNS, day)
            current_bands = read_target(cursor, "stock_price_band_daily", BAND_COLUMNS, day)
            if archived is not None:
                require(receipt_exists and current_daily == old_daily and current_bands == old_bands,
                        f"stored facts differ from applied evidence on {day}")
                applied_digest = _digest(coverage_scope)
                # Only the listing control and exit have changed. The priced
                # and halted projections were checked against both archives.
                coverage_scope = {
                    **coverage_scope,
                    **{k: report[k] for k in ("reference_sha256", "notice_receipt_sha256",
                                              "fact_rehearsal_sha256", "reviewed_changes")},
                    "baseline_active": sorted(snapshot["active"], key=lambda row: (row["market"], row["code"])),
                    "provisional_keys": [],
                }
            if edition:
                check_existing(current_bands, bands, "price bands")
                edition_data = _edition_session(daily, bands, current_daily, current_bands)
            else:
                check_existing(current_daily, daily, "daily", allow_null_factor=True)
                check_existing(current_bands, bands, "price bands")
                require(
                    all(
                        row[-1] is None or row[-1] == daily[key][-1]
                        for key, row in current_daily.items()
                    ),
                    "a nonempty target factor conflicts with candidate edition",
                )
            summary = {
                "trade_date": day,
                "reference_sha256": report["reference_sha256"],
                "notice_receipt_sha256": report["notice_receipt_sha256"],
                "fact_rehearsal_sha256": report["fact_rehearsal_sha256"],
                "native_release_archive_sha256": report["native_release_archive_sha256"],
                "baseline_release": report["baseline_release"],
                "existing_daily": len(current_daily),
                "missing_daily": len(daily) - len(current_daily),
                "empty_factor": sum(row[-1] is None for row in current_daily.values()),
                "missing_bands": len(bands) - len(current_bands),
                "missing_reference": len(missing_references),
                "coverage_schema_ready": schema_ready,
                "coverage_receipt_exists": receipt_exists,
                "coverage_scope_sha256": sha256(
                    json.dumps(
                        coverage_scope,
                        sort_keys=True,
                        separators=(",", ":"),
                        ensure_ascii=True,
                    ).encode("ascii")
                ).hexdigest(),
            }
            basis_view = _for_target(basis, day)
            if edition:
                summary.update(edition_data)
                summary["stored_fact_rehearsal_sha256"] = (
                    receipt_report["fact_rehearsal_sha256"] if receipt_exists else None
                )
                if archived is not None:
                    summary.update(
                        applied_receipt_sha256=receipt_report["applied_receipt_sha256"],
                        applied_reference_sha256=receipt_report["reference_sha256"],
                        applied_notice_receipt_sha256=receipt_report["notice_receipt_sha256"],
                        applied_coverage_scope_sha256=applied_digest,
                    )
            else:
                diagnostic_basis = _diagnostic_basis(basis_view, daily)
                try:
                    before = factor_continuity(
                        cursor,
                        day,
                        daily,
                        markets=set(MARKET_PREFIXES),
                        basis=diagnostic_basis,
                    )
                except ScopeError as error:
                    before = {"status": "rejected", "reason": str(error)}
                continuity_before.append({"trade_date": day, **before})
            path_edges = {"previous": [], "next": []}
            result = _window_factor_continuity(
                cursor,
                day,
                daily,
                basis_view,
                candidates,
                report["reviewed_changes"],
                path_edges,
                boundaries,
            )
            market_details = {
                market: {
                    side: {
                        "date": result["markets"][market][side]["trade_date"],
                        "compared": result["markets"][market][side]["compared"],
                        "missing": result["markets"][market][side]["missing"],
                        "waived_missing": result["markets"][market][side]["waived_missing"],
                        "disjoint_count": len(result["markets"][market][side]["disjoint_keys"]),
                        "disjoint_keys": result["markets"][market][side]["disjoint_keys"][:5],
                    }
                    for side in ("previous", "next")
                }
                for market in result["markets"]
            }
            require(
                result["status"] == "consistent",
                f"window continuity failed on {day}: {result['status']} {market_details}; "
                f"unpaired_count={len(result['unpaired_keys'])} "
                f"unpaired_examples={result['unpaired_keys'][:5]}",
            )
            # Dates are ordered, and each internal edge is collected only as a previous edge.
            for side in ("previous", "next"):
                for key, left, right in path_edges[side]:
                    _check_factor_path_edge(reachable, key, left, right)
            summaries.append(summary)
            continuity_joint.append({"trade_date": day, **result})
        result = {
            "format": "markethub-dated-stock-window-preflight-v1",
            "database": database,
            "mode": "checked",
            "read_only": True,
            "production_admission": False,
            "production_writes": 0,
            "provider": basis.provider,
            "release": basis.release,
            "window_basis_approval_sha256": basis.approval_sha256,
            "window_fact_rehearsal_sha256": sha256(
                json.dumps(
                    [
                        {
                            "trade_date": day,
                            "fact_rehearsal_sha256": prepared[day][0]["fact_rehearsal_sha256"],
                        }
                        for day in dates
                    ],
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=True,
                ).encode("ascii")
            ).hexdigest(),
            "continuity_mode": "joint_window_candidates_with_stored_external_neighbors",
            "sessions": summaries,
            "factor_continuity_before_window": continuity_before,
            "factor_continuity_joint_window": continuity_joint,
            "external_capture_or_fetch": False,
        }
        if edition:
            del result["factor_continuity_before_window"]
            result.update(
                format=EDITION_FORMAT,
                mode="isolated_review",
                stored_fact_receipt_verified=archived is not None,
                continuity_mode="reviewed_edition_with_stored_quotes",
                manifest_sha256=manifest_pin,
                basis_id=basis.basis_id,
                boundary_sha256=_digest(sorted(boundaries)),
                factor_columns=["market", "code", "stored", "reviewed"],
            )
        return result


def _for_target(window: WindowBasis, day: str):
    return AdjustmentBasis(
        window.approval_sha256, {market: window.sessions[day][market] for market in MARKET_PREFIXES}
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--expect-database", required=True)
    parser.add_argument(
        "--isolated-edition", action="store_true",
        help="Emit a separately pinned review artifact only. Never applies or publishes facts.",
    )
    parser.add_argument(
        "--applied-root", type=Path,
        help="Verify the original applied archives for November 19 and 20, 2026 in YYYY-MM-DD subdirectories.",
    )
    args = parser.parse_args()
    if args.applied_root is not None and not args.isolated_edition:
        parser.error("--applied-root requires --isolated-edition")
    try:
        with psycopg.connect(
            host=config.DB_HOST,
            port=config.DB_PORT,
            dbname=config.DB_NAME,
            user=config.DB_USER,
            password=config.DB_PASSWORD,
            connect_timeout=config.DB_CONNECT_TIMEOUT,
            row_factory=dict_row,
        ) as conn:
            preview = preview_edition if args.isolated_edition else preview_window
            options = {"applied_root": args.applied_root} if args.applied_root is not None else {}
            result = preview(conn, args.manifest, args.manifest_sha256, args.expect_database, **options)
        if args.isolated_edition:
            print(_encode(result).decode("ascii"))
        else:
            print(json.dumps(result, sort_keys=True))
    except (
        ScopeError,
        OSError,
        KeyError,
        TypeError,
        ValueError,
        OverflowError,
        psycopg.Error,
    ) as error:
        parser.exit(2, f"{parser.prog}: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
