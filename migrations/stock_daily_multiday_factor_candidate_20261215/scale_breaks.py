"""Closed ratio bounds across two editions of one continuous listing segment.

The caller establishes SH/SZ membership, the session calendar and splits at
missing observations. Each day's two latent factors can vary independently
within their own half units. This screen imposes no price or action constraints.
"""
from fractions import Fraction as F

if __package__:
    from .intervals import Calendar
else:
    from intervals import Calendar


def relative_bounds(old, new, old_half, new_half):
    if not all(isinstance(v, F) for v in (old, new, old_half, new_half)):
        raise ValueError("expected exact fractions")
    if not (old > old_half >= 0 and new > new_half >= 0):
        raise ValueError("need positive lower bounds and nonnegative half units")
    return (old - old_half) / (new + new_half), (old + old_half) / (new - new_half)


def _validated(bounds):
    for lo, hi in bounds:
        if not isinstance(lo, F) or not isinstance(hi, F) or not 0 < lo <= hi:
            raise ValueError("invalid positive interval")
        yield lo, hi


def _running(bounds):
    lo, hi = bounds[0]
    for a, b in bounds:
        lo, hi = max(lo, a), min(hi, b)
        yield (lo, hi) if lo <= hi else None


def splits(sessions, bounds):
    """Return full intersection and possible after/before multipliers per cut.

    Keys are the first sessions after a cut. None means at least one side
    cannot have constant relative scale, even allowing an arbitrary jump.
    """
    days = Calendar(sessions).days
    values = tuple(_validated(bounds))
    if len(days) < 2 or len(values) != len(days):
        raise ValueError("need one interval per day for at least two sessions")
    left = list(_running(values))
    right = list(_running(values[::-1]))[::-1]
    cuts = {}
    for day, a, b in zip(days[1:], left[:-1], right[1:]):
        cuts[day] = None if a is None or b is None else (b[0] / a[1], b[1] / a[0])
    return left[-1], cuts


def maximum_overlap(bounds):
    """Maximum simultaneously covered intervals and smallest witnessing value."""
    events = []
    for lo, hi in _validated(bounds):
        events.extend(((lo, 0), (hi, 1)))  # Enter before leaving at a tie.
    if not events:
        raise ValueError("empty interval collection")
    active = best = 0
    for point, ending in sorted(events):
        active += -1 if ending else 1
        if active > best:
            best, witness = active, point
    return best, witness


def minimum_multipliers(bounds):
    """Return a minimum cover by points and disjoint lower-bound witnesses.

    Select the earliest remaining right endpoint. Every later interval whose
    left endpoint is no greater contains this point. Each new witness starts
    strictly after the prior point, so no solution can use fewer points.
    """
    witnesses = []
    for lo, hi in sorted(_validated(bounds), key=lambda bound: (bound[1], bound[0])):
        if not witnesses or lo > witnesses[-1][1]:
            witnesses.append((lo, hi))
    if not witnesses:
        raise ValueError("empty interval collection")
    return tuple(hi for _, hi in witnesses), tuple(witnesses)
