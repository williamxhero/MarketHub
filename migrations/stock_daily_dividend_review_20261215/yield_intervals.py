"""Offline consistency diagnostic for two displays of a dividend yield.

A caller must establish dated roster membership and supply each observation's
own denominator in yuan. Display rules are explicit hypotheses. Overlap alone
does not identify a payment, its share class, source rights or availability.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from fractions import Fraction
import re
from typing import Literal


@dataclass(frozen=True)
class Observation:
    symbol: str
    day: date
    percent: Decimal | None
    basis: Decimal
    places: int
    display: Literal["half_up", "truncate"]


@dataclass(frozen=True)
class CashRange:
    """Nonnegative cash amounts in yuan, low inclusive and high exclusive."""
    low: Fraction
    high: Fraction

    def contains(self, amount: Fraction) -> bool:
        return self.low <= amount < self.high


@dataclass(frozen=True)
class Comparison:
    status: Literal["missing", "disjoint", "overlap"]
    intersection: CashRange | None = None


def implied_cash(value: Observation) -> CashRange | None:
    if (type(value.day) is not date or not isinstance(value.symbol, str)
            or not re.fullmatch(r"(?:(?:60[0135]|688)[0-9]{3}\.SH|(?:00[0123]|30[012])[0-9]{3}\.SZ)", value.symbol)):
        raise ValueError("expected a dated ordinary SH/SZ observation")
    if (type(value.places) is not int or not 0 <= value.places <= 9
            or value.display not in ("half_up", "truncate")):
        raise ValueError("invalid display precision or rule")
    if type(value.basis) is not Decimal or not value.basis.is_finite() or value.basis <= 0:
        raise ValueError("expected positive finite denominator in yuan")
    if value.percent is None:
        return None
    if type(value.percent) is not Decimal or not value.percent.is_finite() or value.percent < 0:
        raise ValueError("invalid reported percent")
    scale = 10 ** value.places
    ticks = Fraction(value.percent) * scale
    if ticks.denominator != 1:
        raise ValueError("reported percent exceeds specified precision")
    lower = ticks - (Fraction(1, 2) if value.display == "half_up" else 0)
    unit = Fraction(value.basis) / (100 * scale)
    return CashRange(max(Fraction(0), lower * unit), (lower + 1) * unit)


def compare(left: Observation, right: Observation) -> Comparison:
    if (left.symbol, left.day) != (right.symbol, right.day):
        raise ValueError("observations refer to different stocks or dates")
    a, b = implied_cash(left), implied_cash(right)
    if a is None or b is None:
        return Comparison("missing")
    low, high = max(a.low, b.low), min(a.high, b.high)
    if low >= high:
        return Comparison("disjoint")
    return Comparison("overlap", CashRange(low, high))

def market_value(close: Decimal, shares: Decimal) -> Decimal:
    """Return price times whole shares, without using the caller's precision."""
    from decimal import Context, Inexact, InvalidOperation, Overflow

    if any(type(x) is not Decimal or not x.is_finite() or x <= 0 for x in (close, shares)):
        raise ValueError("expected positive finite price and shares")
    if shares != shares.to_integral_value():
        raise ValueError("expected whole shares")
    precision = len(close.as_tuple().digits) + len(shares.as_tuple().digits)
    ctx = Context(prec=precision, traps=[InvalidOperation, Overflow, Inexact])
    return ctx.multiply(close, shares)
