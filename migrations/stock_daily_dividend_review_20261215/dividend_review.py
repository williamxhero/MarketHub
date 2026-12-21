"""Offline #41 cash-window audit. No provider, admission, or persistence hooks.

Callers verify membership in the frozen ordinary-stock roster, then supply the complete A-share event ledger, one total per ex-date, and
same-basis market inputs. A calculated yield does not certify those inputs.
"""
from calendar import monthrange
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from fractions import Fraction
import re
from typing import Iterable


@dataclass(frozen=True)
class Payment:
    symbol: str
    record: date
    ex: date
    periods: tuple[date | None, ...]
    cash: Decimal
    amounts: tuple[Decimal, ...] = ()


@dataclass(frozen=True)
class Review:
    status: str
    cash: Fraction | None = None
    percent: Fraction | None = None


def validate_symbol(symbol: str) -> None:
    if not isinstance(symbol, str) or not re.fullmatch(r"(?:(?:60[0135]|688)[0-9]{3}\.SH|(?:00[0123]|30[012])[0-9]{3}\.SZ)", symbol):
        raise ValueError("expected SH/SZ ordinary stock")


def _positive(value: Decimal) -> Fraction:
    if type(value) is not Decimal or not value.is_finite() or value <= 0:
        raise ValueError("expected positive finite decimal")
    return Fraction(value)


def _validate(payment: Payment, symbol: str) -> None:
    if (payment.symbol != symbol or type(payment.record) is not date
            or type(payment.ex) is not date or payment.record >= payment.ex):
        raise ValueError("invalid payment identity or record date")
    periods = payment.periods
    if (not periods or any(t is not None and (type(t) is not date or t > payment.record)
                           for t in periods) or len(set(periods)) != len(periods)):
        raise ValueError("missing, duplicate or future report period")
    total = _positive(payment.cash)
    if payment.amounts and (len(payment.amounts) != len(periods)
                            or sum(map(_positive, payment.amounts)) != total):
        raise ValueError("unreconciled payment components")


def review(symbol: str, day: date, close: Decimal, shares: int, events: Iterable[Payment],
           *, volume: int | None, include_period_start: bool | None = None) -> Review:
    """Closed ex-date window. Leave an undecided report anniversary unresolved."""
    validate_symbol(symbol)
    if type(day) is not date or type(shares) is not int or shares <= 0:
        raise ValueError("invalid day or total shares")
    if include_period_start is not None and type(include_period_start) is not bool:
        raise ValueError("invalid anniversary policy")
    basis = _positive(close) * shares
    if volume is not None and (type(volume) is not int or volume < 0):
        raise ValueError("invalid ordinary volume")
    if volume is None:
        return Review("volume_unverified")
    if volume == 0:
        return Review("no_trade")
    year = day.year - 1
    start = date(year, day.month, min(day.day, monthrange(year, day.month)[1]))
    seen = set()
    holds = set()
    total = Fraction(0)
    for payment in events:
        _validate(payment, symbol)
        if payment.ex in seen:
            raise ValueError("aggregate and reconcile multiple rates before review")
        seen.add(payment.ex)
        if not start <= payment.ex <= day:
            continue
        if None in payment.periods:
            holds.add("unknown_period")
        if start in payment.periods and include_period_start is None:
            holds.add("ambiguous_boundary")
        if None in payment.periods or (start in payment.periods and include_period_start is None):
            continue
        eligible = [t > start or (t == start and include_period_start) for t in payment.periods]
        if all(eligible):
            total += Fraction(payment.cash)
        elif any(eligible):
            if not payment.amounts:
                holds.add("unallocated")
            else:
                total += sum(Fraction(x) for x, ok in zip(payment.amounts, eligible) if ok)
    if holds:
        return Review("+".join(sorted(holds)))
    if not total:
        return Review("outside" if any(start <= ex <= day for ex in seen) else "no_event")
    return Review("eligible", total, total * 100 / basis)
