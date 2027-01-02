"""Exact interval screen for an independently supplied chain of factor steps."""

from collections.abc import Mapping, Sequence
from datetime import date
from fractions import Fraction


def screen_scale(
    sessions: Sequence[str],
    source_values: Mapping[str, Fraction],
    steps: Mapping[str, Fraction],
    half_unit: Fraction,
) -> dict:
    """Intersect feasible first-day factors for one security over a listed window.

    Each step is current / previous and is keyed by the current session.
    Callers must establish the calendar, listing boundary, and source values.
    No missing step, quote or factor is inferred here.
    """
    days = tuple(sessions)
    if (len(days) < 2 or not all(isinstance(day, str) and date.fromisoformat(day).isoformat() == day
                                 for day in days) or days != tuple(sorted(set(days)))):
        raise ValueError("expected at least two ordered, unique ISO sessions")
    if set(source_values) != set(days) or set(steps) != set(days[1:]):
        raise ValueError("source factors and steps must cover exactly the listed sessions")
    if not isinstance(half_unit, Fraction) or half_unit <= 0:
        raise ValueError("expected a positive exact half-unit")

    cumulative = Fraction(1)
    lower = upper = None
    for index, day in enumerate(days):
        value = source_values[day]
        if not isinstance(value, Fraction) or value <= half_unit:
            raise ValueError(f"invalid source factor for {day}")
        if index:
            step = steps[day]
            if not isinstance(step, Fraction) or step <= 0:
                raise ValueError(f"invalid factor step for {day}")
            cumulative *= step
        # value(day) = value(first) * cumulative. Keep dates of binding bounds
        # so an empty intersection has a reproducible pair of witnesses.
        lo, hi = (value - half_unit) / cumulative, (value + half_unit) / cumulative
        if lower is None or lo > lower:
            lower, lower_day = lo, day
        if upper is None or hi < upper:
            upper, upper_day = hi, day
    return {
        "compatible": lower <= upper,
        "lower": str(lower),
        "lower_day": lower_day,
        "upper": str(upper),
        "upper_day": upper_day,
    }
