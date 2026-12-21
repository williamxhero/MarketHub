"""Necessary bounds for a replacement window under pairwise quote continuity."""
from fractions import Fraction as F

if __package__:
    from .intervals import Calendar
else:
    from intervals import Calendar


def reachable_at_target(sessions, target, edges, outside_factors):
    """Map each available exterior day to its feasible target factor interval.

    For one listing, edges[current] is (prior close, current pre-close) or
    None. Missing edges stop traversal. Missing exterior factors only exclude
    that endpoint because every interior reported factor may vary freely.
    Zero as a lower bound is an infimum. No source or daily value is inferred.
    """
    days = Calendar(sessions).days
    if target not in days[1:-1] or set(edges) != set(days[1:]):
        raise ValueError("need an interior target and every edge explicitly")
    if not set(outside_factors) <= set(days) - {target}:
        raise ValueError("invalid exterior factor date")
    p, h = F(1, 200), F(1, 20000)
    for value in outside_factors.values():
        if not isinstance(value, F) or value <= h:
            raise ValueError("invalid exterior factor")
    for pair in edges.values():
        if pair is not None:
            a, b = pair
            if not all(isinstance(v, F) and v > p for v in (a, b)):
                raise ValueError("invalid quote")
    result = {}
    i = days.index(target)
    for direction in (-1, 1):
        # Compose monotone affine maps from each farther endpoint inward.
        # Clamping negative lower bounds at zero can be deferred because
        # each lower map has positive slope and negative intercept.
        low, high = F(1), F(1)
        minus, plus = F(0), F(0)
        for j in range(i + direction, len(days) if direction == 1 else -1, direction):
            edge = edges[days[j if direction == 1 else j + 1]]
            if edge is None:
                break
            a, b = edge if direction == -1 else reversed(edge)
            old_low, old_high = low, high
            low *= (a - p) / (b + p)
            high *= (a + p) / (b - p)
            minus += (old_low + low) * h
            plus += (old_high + high) * h
            if days[j] in outside_factors:
                x = outside_factors[days[j]]
                result[days[j]] = max(F(0), low * x - minus), high * x + plus
    return result


def grid_at_target(sessions, target, edges, outside_factors):
    """Reachable positive integer ticks of 0.0001, under the same edge rule.

    Consecutive reported ticks have touching half-unit uncertainty intervals.
    Their union therefore has no internal holes, even after multiplying by
    the positive price interval. Round inward after EACH edge, not just once.
    """
    # Use the same validation and missing-edge traversal as the relaxation.
    sessions = tuple(sessions)
    relaxed = reachable_at_target(sessions, target, edges, outside_factors)
    days = Calendar(sessions).days
    i = days.index(target)
    if any((x * 10000).denominator != 1 for x in outside_factors.values()):
        raise ValueError("exterior value off the four-decimal grid")
    p = F(1, 200)
    result = {}
    for direction in (-1, 1):
        steps = []
        for j in range(i + direction, len(days) if direction == 1 else -1, direction):
            edge = edges[days[j if direction == 1 else j + 1]]
            if edge is None:
                break
            a, b = edge if direction == -1 else reversed(edge)
            low, high = (a - p) / (b + p), (a + p) / (b - p)
            steps.append((low.numerator, low.denominator, high.numerator, high.denominator))
            day = days[j]
            if day not in relaxed:
                continue
            lo = hi = int(outside_factors[day] * 10000)
            for n, d, u, v in reversed(steps):
                lo = max(1, ((2 * lo - 1) * n + d - 1) // (2 * d))
                hi = ((2 * hi + 1) * u + v) // (2 * v)
                if lo > hi:
                    break
            result[day] = (lo, hi) if lo <= hi else None
    return result
