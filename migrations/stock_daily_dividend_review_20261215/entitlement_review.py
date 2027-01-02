"""Offline #41 reconciliation of a single-period, A-share CNY distribution.

The reader supplies only the A-share class, its record date, issued shares
before any bonus issue, and explicit exclusions. B/H securities and class data
are out of scope. A missing exclusion is not zero. No FX conversion, inference
of class membership or authorization is performed. Only aggregate rounding to
the nearest fen, half up, is supported. Other payout conventions require
separate evidence.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
import json
from typing import Iterable, Mapping

if __package__:
    from .bound_review import Original, Receipt, Sources, bind
    from .dividend_review import Payment, Review, _positive, _validate, validate_symbol
    from .evidence_time import Evidence, assess
    from .timed_dividend import review_as_of
else:
    from bound_review import Original, Receipt, Sources, bind
    from dividend_review import Payment, Review, _positive, _validate, validate_symbol
    from evidence_time import Evidence, assess
    from timed_dividend import review_as_of


@dataclass(frozen=True)
class ClassTerms:
    kind: str
    record: date
    issued: int
    excluded: int
    rate: Decimal
    currency: str


@dataclass(frozen=True)
class Allocation:
    payment: Payment
    classes: tuple[ClassTerms, ...]
    # Read from the distribution scope independently of the line items.
    expected_classes: frozenset[str]


def reconcile(plan: Allocation) -> dict[str, int]:
    """Compare an A-class cash amount to the A-share register only."""
    event = plan.payment
    validate_symbol(event.symbol)
    _validate(event, event.symbol)
    if len(event.periods) != 1 or type(plan.classes) is not tuple:
        raise ValueError("expected one report period and immutable class inventory")
    counts = {}
    total = Fraction()
    for row in plan.classes:
        if (type(row) is not ClassTerms or row.kind != "A"
                or row.kind in counts or row.currency != "CNY"):
            raise ValueError("only unique A-share terms in CNY are in scope")
        if (type(row.record) is not date or (row.kind == "A" and row.record != event.record)
                or (event.periods[0] is not None and row.record < event.periods[0])):
            raise ValueError("class record date mismatch")
        if (type(row.issued) is not int or type(row.excluded) is not int
                or not 0 <= row.excluded < row.issued):
            raise ValueError("invalid issued or excluded share count")
        counts[row.kind] = row.issued - row.excluded
        total += counts[row.kind] * _positive(row.rate)
    if type(plan.expected_classes) is not frozenset or plan.expected_classes != frozenset({"A"}):
        raise ValueError("the declared distribution scope must be A shares only")
    if counts.keys() != plan.expected_classes or (total * 100 + Fraction(1, 2)) // 1 != Fraction(event.cash) * 100:
        raise ValueError("A-share cash does not reconcile to participating A shares")
    return counts


def _digest(*fields) -> str:
    return sha256(json.dumps(["mh41-class-v1", *fields], separators=(",", ":")).encode()).hexdigest()


def bind_classes(symbol: str, day: date, close: Decimal, shares: int,
                 allocations: Iterable[Allocation], *, volume: int | None,
                 sources: Sources) -> dict[str, str]:
    """Bind class receipts to their event and bind inventory to ledger coverage."""
    validate_symbol(symbol)
    plans = tuple(allocations)
    base = {k: v for k, v in sources.items() if not k.startswith("class/")}
    keys = bind(symbol, day, close, shares, [p.payment for p in plans],
                volume=volume, sources=base)
    events = []
    for plan in plans:
        reconcile(plan)
        ex = plan.payment.ex.isoformat()
        role = "payment/" + ex
        children = []
        for row in plan.classes:
            if row.record > day:
                raise ValueError("class register not yet effective")
            key = f"class/{ex}/{row.kind}"
            refs = []
            for obj, loc in sources.get(key, ()):
                if type(obj) is not Original or type(loc) is not str or not loc.strip():
                    raise ValueError("invalid class original")
                refs.append((obj.sha256, loc))
            if not refs or len(refs) != len(set(refs)):
                raise ValueError("missing or duplicate class original")
            keys[key] = _digest(keys[role], key, row.record.isoformat(), row.issued,
                                row.excluded, str(Fraction(row.rate)), row.currency, sorted(refs))
            children.append(keys[key])
        keys[role] = _digest(keys[role], sorted(children))
        events.append(keys[role])
    if set(keys) != set(sources):
        raise ValueError("unexpected class evidence")
    keys["coverage"] = _digest(keys["coverage"], sorted(events))
    return keys


def review_classes(symbol: str, day: date, close: Decimal, shares: int,
                   allocations: Iterable[Allocation], *, volume: int | None,
                   sources: Sources, receipts: Mapping[str, Receipt],
                   include_period_start: bool | None = None) -> Review:
    plans = tuple(allocations)
    keys = bind_classes(symbol, day, close, shares, plans, volume=volume, sources=sources)
    timing = {}
    expected = {}
    roles = {}
    for plan in plans:
        ex = plan.payment.ex
        payment = "payment/" + ex.isoformat()
        expected[payment] = ex
        roles[ex] = [payment]
        for row in plan.classes:
            role = f"class/{ex.isoformat()}/{row.kind}"
            expected[role] = row.record
            roles[ex].append(role)
    for role, key in keys.items():
        if key not in receipts:
            continue
        proof = receipts[key]
        if type(proof) is not Receipt or proof.binding != key or type(proof.timing) is not Evidence:
            raise ValueError("receipt does not match input")
        if role in expected and proof.timing.effective_day != expected[role]:
            raise ValueError(f"incorrect effective date for {role}")
        timing[role] = proof.timing
    missing = sorted(keys.keys() - timing.keys())
    if missing:
        return Review("unbound:" + ",".join(missing))
    class_holds = set()
    for role in expected:
        if role.startswith("class/"):
            class_holds.update(assess(day, (timing[role],)))
    if class_holds:
        return Review("+".join(sorted(class_holds)))
    required = {ex: [timing[names[0]]] for ex, names in roles.items()}
    return review_as_of(symbol, day, close, shares, [p.payment for p in plans], volume=volume,
                        quote=timing["quote"], shares_source=timing["shares"],
                        coverage=timing["coverage"], payment_sources=required,
                        include_period_start=include_period_start)
