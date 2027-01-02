"""Diagnostic identity partitions and same-provider raw/adjusted price checks."""
from bisect import bisect_left
from fractions import Fraction

if __package__:
    from .history import Life, _day, _key
    from .intervals import Calendar
else:
    from history import Life, _day, _key
    from intervals import Calendar


def partition(sessions, identities):
    """Split a single code's sessions into issuer intervals and explicit vacancies.

    Callers must independently establish each legal start and exclusive end.
    None denotes a period outside supplied listings, never a missing factor.
    """
    days = Calendar(sessions).days
    result = []
    key = previous = None
    cursor = 0
    for life in identities:
        current = _key(life.market, life.code)
        start = _day(life.listed)
        end = _day(life.delisted) if life.delisted is not None else None
        if end is not None and end <= start:
            raise ValueError("invalid identity interval")
        if key is not None and (current != key or previous is None or start < previous):
            raise ValueError("mixed codes, overlapping or unordered intervals")
        key, previous = current, end
        first = bisect_left(days, start)
        stop = len(days) if end is None else bisect_left(days, end)
        if first >= stop:
            raise ValueError("identity has no session in this window")
        if cursor < first:
            result.append((cursor, first, None))
        result.append((first, stop, life))
        cursor = stop
    if key is None:
        raise ValueError("no identity supplied")
    if cursor < len(days):
        result.append((cursor, len(days), None))
    return result


def corroborate(sessions, life: Life, effective, factor, raw, adjusted):
    """Check one dated event against exact (close, pre-close) pairs.

    Caller must supply every session up to the next event, within one identity.
    This does not prove release time, calendar validity or edge continuity.
    """
    days = Calendar(sessions).days
    if partition(days, [life]) != [(0, len(days), life)]:
        raise ValueError("window crosses an identity boundary")
    if not life.listed <= _day(effective) <= days[0]:
        raise ValueError("event outside the applicable identity or after first session")
    if not isinstance(factor, Fraction) or factor <= 0:
        raise ValueError("invalid factor")
    if set(raw) != set(days) or set(adjusted) != set(days):
        raise ValueError("incomplete or extra days")
    for day in days:
        prices, scaled = raw[day], adjusted[day]
        if len(prices) != 2 or len(scaled) != 2:
            raise ValueError("both close and pre-close are required")
        for x, y in zip(prices, scaled):
            if not all(isinstance(v, Fraction) and v > 0 for v in (x,y)) or x*factor != y:
                raise ValueError(f"raw and adjusted prices disagree on {day}")
    return factor
