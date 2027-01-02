"""Version-explicit comparison of two isolated factor series on one quote panel."""
from dataclasses import dataclass
from fractions import Fraction as F
from hashlib import sha256
import json
import re

if __package__:
    from . import rehearsal
    from .history import _key
    from .intervals import Calendar
    from .factor_path import screen_path
else:
    import rehearsal
    from history import _key
    from intervals import Calendar
    from factor_path import screen_path


@dataclass(frozen=True)
class Quote:
    pre_close: F
    close: F


@dataclass(frozen=True)
class Edition:
    snapshot: rehearsal.Snapshot
    quote_digest: str
    half_unit: F
    source_pin: str


def _prices(calendar, quotes):
    """quotes has exactly the independently established positive-volume keys."""
    days = Calendar(calendar).days
    if len(days) < 2 or set(quotes) != set(days):
        raise ValueError("missing or extra session")
    records = []
    for day in days:
        if not quotes[day]:
            raise ValueError("empty quote partition")
        for (market, code), q in sorted(quotes[day].items()):
            _key(market, code)
            if not isinstance(q, Quote) or not all(
                isinstance(x, F) and x > F(1, 200) for x in (q.pre_close, q.close)
            ):
                raise ValueError("invalid traded quote")
            records.append((day, market, code, str(q.pre_close), str(q.close)))
    return days, rehearsal.digest(records)


def prepare(calendar, quotes, factors, *, basis, target, half_unit, source_pin):
    """Bind the entire selection, including precision and input provenance."""
    days, price_digest = _prices(calendar, quotes)
    if (target not in days or not isinstance(basis, str) or not basis.strip()
            or not isinstance(source_pin, str) or not re.fullmatch(r'[0-9a-f]{64}', source_pin)
            or not isinstance(half_unit, F) or half_unit <= 0):
        raise ValueError("invalid edition metadata")
    if set(factors) != set(days):
        raise ValueError("incomplete factor calendar")
    rows = []
    for day in days:
        if set(quotes[day]) != set(factors[day]):
            raise ValueError(f"factor keys differ on {day}")
        for market, code in sorted(quotes[day]):
            value = factors[day][market, code]
            if not isinstance(value, F) or value <= half_unit:
                raise ValueError("invalid factor")
            rows.append((day, market, code, str(value), "traded"))
    rows = tuple(rows)
    descriptor = ["traded-panel-v1", source_pin, basis, target, str(half_unit),
                  price_digest, rehearsal.digest(rows)]
    pin = sha256(json.dumps(descriptor, separators=(',', ':')).encode()).hexdigest()
    return Edition(rehearsal.Snapshot(pin, basis, target, rows), price_digest,
                   half_unit, source_pin)


def replay(db, edition, expected_pin, calendar, quotes):
    """Read only the selected temporary version. Never backfill from another basis.

    Use contiguous positive-volume runs of a single listing identity. The
    caller must validate identity and roster on the complete calendar first.
    """
    snap = edition.snapshot
    if snap.pin != expected_pin:
        raise ValueError("unexpected selected version")
    days = Calendar(calendar).days
    with db.transaction():
        rehearsal.read_version(db, snap)
        values = {day: {} for day in days}
        for day, market, code, value in db.execute(
            "SELECT day,market,code,factor FROM pg_temp.factors WHERE pin=%s", (expected_pin,)
        ):
            if day not in values or (market, code) in values[day]:
                raise ValueError("unexpected factor row")
            values[day][market, code] = F(value)
    rebuilt = prepare(days, quotes, values, basis=snap.basis, target=snap.target,
                      half_unit=edition.half_unit, source_pin=edition.source_pin)
    if rebuilt != edition:
        raise ValueError("version does not bind the requested panel")
    returns = {}
    failures = []
    paths = []
    active = {}
    for day in days:
        for key in active.keys() - quotes[day].keys():
            del active[key]
        for key, quote in sorted(quotes[day].items()):
            if key not in active:
                active[key] = []
                paths.append((key, active[key]))
            run = active[key]
            if run:
                prior = run[-1]
                returns[day, *key] = (quote.close * values[day][key] /
                                      (quotes[prior][key].close * values[prior][key]) - 1)
            run.append(day)
    for key, run in paths:
        if len(run) < 2:
            continue
        factors = {d: values[d][key] for d in run}
        prices = {b: (quotes[a][key].close, quotes[b][key].pre_close)
                  for a, b in zip(run, run[1:])}
        result = screen_path(run, factors, prices, edition.half_unit, F(1, 200))
        if not result['compatible']:
            failures.append((key, run[0], run[-1], result))
    return dict(version=expected_pin, returns=returns, failures=failures,
                runs=len(paths), source_admission=False, publication=False)
