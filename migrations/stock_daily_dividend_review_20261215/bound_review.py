"""Bind independently reviewed timing receipts to immutable offline inputs.

Source locators and field meanings must be verified by the source reader.
The caller supplies the trusted receipt set. A hash is not approval.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
import json
from typing import Iterable, Mapping

if __package__:
    from .dividend_review import Payment, Review, _positive, _validate, validate_symbol
    from .evidence_time import Evidence
    from .timed_dividend import review_as_of
else:
    from dividend_review import Payment, Review, _positive, _validate, validate_symbol
    from evidence_time import Evidence
    from timed_dividend import review_as_of


@dataclass(frozen=True, init=False)
class Original:
    sha256: str

    def __init__(self, raw: bytes, expected: str):
        if type(raw) is not bytes or not raw or sha256(raw).hexdigest() != expected:
            raise ValueError("original digest mismatch")
        object.__setattr__(self, "sha256", expected)


@dataclass(frozen=True)
class Receipt:
    binding: str
    timing: Evidence


Sources = Mapping[str, Iterable[tuple[Original, str]]]


def bind(symbol: str, day: date, close: Decimal, shares: int, events: Iterable[Payment],
         *, volume: int | None, sources: Sources) -> dict[str, str]:
    """Fingerprint each role, including all components and the exact ledger membership."""
    validate_symbol(symbol)
    if type(day) is not date or type(shares) is not int or shares <= 0:
        raise ValueError("invalid observation")
    if volume is not None and (type(volume) is not int or volume < 0):
        raise ValueError("invalid volume")
    payload = {"quote": [str(_positive(close)), volume], "shares": shares}
    for e in events:
        _validate(e, symbol)
        key = "payment/" + e.ex.isoformat()
        if key in payload or e.ex > day:
            raise ValueError("duplicate or future ex-date")
        payload[key] = [e.record.isoformat(), [t.isoformat() if t else None for t in e.periods],
                        str(Fraction(e.cash)), [str(Fraction(x)) for x in e.amounts]]
    if set(sources) != set(payload) | {"coverage"}:
        raise ValueError("missing or unexpected source roles")
    bindings = {}

    def fingerprint(role, value):
        refs = []
        for obj, location in sources[role]:
            if type(obj) is not Original or type(location) is not str or not location.strip():
                raise ValueError("invalid source reference")
            refs.append((obj.sha256, location))
        if not refs or len(refs) != len(set(refs)):
            raise ValueError("empty or duplicate source references")
        data = ["mh41-dividend-v1", symbol, day.isoformat(), role, value, sorted(refs)]
        return sha256(json.dumps(data, separators=(",", ":")).encode()).hexdigest()

    for role, value in payload.items():
        bindings[role] = fingerprint(role, value)
    members = sorted(v for k, v in bindings.items() if k.startswith("payment/"))
    bindings["coverage"] = fingerprint("coverage", members)
    return bindings


def review_bound(symbol: str, day: date, close: Decimal, shares: int, events: Iterable[Payment],
                 *, volume: int | None, sources: Sources, receipts: Mapping[str, Receipt],
                 include_period_start: bool | None = None) -> Review:
    payments = tuple(events)
    keys = bind(symbol, day, close, shares, payments, volume=volume, sources=sources)
    times = {}
    missing = []
    for role, key in keys.items():
        if key not in receipts:
            missing.append(role)
            continue
        proof = receipts[key]
        if type(proof) is not Receipt or proof.binding != key or type(proof.timing) is not Evidence:
            raise ValueError("receipt does not match input")
        if role.startswith("payment/") and proof.timing.effective_day != date.fromisoformat(role[8:]):
            raise ValueError("payment receipt must describe the ex-date")
        times[role] = proof.timing
    if missing:
        return Review("unbound:" + ",".join(sorted(missing)))
    return review_as_of(symbol, day, close, shares, payments, volume=volume,
                        quote=times["quote"], shares_source=times["shares"],
                        coverage=times["coverage"],
                        payment_sources={e.ex: [times["payment/" + e.ex.isoformat()]]
                                         for e in payments},
                        include_period_start=include_period_start)
