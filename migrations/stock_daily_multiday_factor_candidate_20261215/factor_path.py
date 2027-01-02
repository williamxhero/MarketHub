"""Offline test of whether one factor path can satisfy all adjacent price bounds."""
from fractions import Fraction as F

if __package__:
    from .intervals import Calendar
else:
    from intervals import Calendar


def screen_path(sessions, factors, prices, factor_half, price_half):
    """Use a positive interval per observed factor and per price step.

    prices[t] is (previous observed close, current previous-close field).
    The caller selects a single identity, source edition and observation calendar.
    No forward fill, hidden normalization, or reset after a failure. Closed bounds
    deliberately accept endpoint contact as a conservative diagnostic.
    """
    days = Calendar(sessions).days
    if len(days) < 2 or set(factors) != set(days) or set(prices) != set(days[1:]):
        raise ValueError("incomplete or extra factor or price step")
    if any(not isinstance(x, F) or x < 0 for x in (factor_half, price_half)):
        raise ValueError("expected exact nonnegative half units")

    def bounds(value, half):
        if not isinstance(value, F) or value <= half:
            raise ValueError("expected positive exact lower bound")
        return value - half, value + half

    prior = reachable = bounds(factors[days[0]], factor_half)
    empty_on = None
    local_failures = []
    for day in days[1:]:
        current = bounds(factors[day], factor_half)
        close, reference = prices[day]
        a, b = bounds(close, price_half)
        c, d = bounds(reference, price_half)
        step_low, step_high = a / d, b / c
        if prior[0] * step_low > current[1] or prior[1] * step_high < current[0]:
            local_failures.append(day)
        if reachable is not None:
            lower = max(current[0], reachable[0] * step_low)
            upper = min(current[1], reachable[1] * step_high)
            if lower > upper:
                empty_on = day
                reachable = None
            else:
                reachable = lower, upper
        prior = current
    return {"compatible": reachable is not None,
            "first_empty": empty_on, "pairwise_conflicts": local_failures,
            "edges": len(days) - 1}
