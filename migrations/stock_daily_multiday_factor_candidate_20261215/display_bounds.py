"""Offline bounds for published turnover figures, in base shares and yuan."""
from fractions import Fraction
from math import ceil


def _interval(display, unit, mode):
    if not all(isinstance(x, Fraction) for x in (display, unit)):
        raise ValueError("expected rational display and unit")
    if unit <= 0 or display < 0 or display % unit:
        raise ValueError("display outside the nonnegative reporting grid")
    if mode == "floor":
        return display, display + unit
    if mode == "half_up":
        return max(Fraction(0), display - unit / 2), display + unit / 2
    raise ValueError("unsupported display rule")


def display_contains(value, display, unit, mode):
    """Test one reported value against one fixed display hypothesis."""
    if not isinstance(value, Fraction) or value < 0:
        raise ValueError("expected a nonnegative rational observation")
    lo, hi = _interval(display, unit, mode)
    return lo <= value < hi


def feasible_shares(low, high, volume, amount, volume_unit, amount_unit, mode):
    """Inclusive integer share bounds, or None if the two displays conflict.

    Both totals must describe the same trades, priced within [low, high].
    A feasible interval is a necessary condition only. It can include zero.
    Missing observations must be handled separately by the caller.
    """
    if not all(isinstance(x, Fraction) for x in (low, high)) or not 0 < low <= high:
        raise ValueError("invalid price band")
    v0, v1 = _interval(volume, volume_unit, mode)
    a0, a1 = _interval(amount, amount_unit, mode)
    first = ceil(max(v0, a0 / high))
    last = ceil(min(v1, a1 / low)) - 1
    return (first, last) if first <= last else None
