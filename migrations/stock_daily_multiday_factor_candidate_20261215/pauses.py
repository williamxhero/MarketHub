"""Apply bounded, independently evidenced suspension windows to one issuer."""
from bisect import bisect_left
from dataclasses import dataclass

if __package__:
    from .history import _day, _key
else:
    from history import _day, _key


@dataclass(frozen=True)
class Pause:
    start: str
    stop: str
    boundary: str


def split_pauses(calendars, life, intervals, pauses):
    """Return (source row index, first day, last day, count, status).

    Intervals are consecutive inclusive market sessions covering one identity.
    Stop is exclusive. A decision cutoff limits evidence, never implies L or D.
    No price, volume or absence of a quote can create a suspension.
    """
    _key(life.market, life.code)
    days = calendars.days(life.market)
    first = bisect_left(days, _day(life.listed))
    stop = len(days) if life.delisted is None else bisect_left(days, _day(life.delisted))
    if first >= stop:
        raise ValueError("no sessions in identity")
    segments = []
    cursor = first
    for pause in pauses:
        if pause.boundary not in ("restoration", "decision_cutoff", "delisting"):
            raise ValueError("unsupported evidence boundary")
        if pause.boundary == "delisting" and pause.stop != life.delisted:
            raise ValueError("delisting must match the identity")
        if pause.boundary == "restoration" and life.delisted and pause.stop >= life.delisted:
            raise ValueError("restoration outside identity")
        a = bisect_left(days, _day(pause.start))
        z = bisect_left(days, _day(pause.stop))
        if not cursor <= a < z <= stop or z == len(days) or days[a] != pause.start or days[z] != pause.stop:
            raise ValueError("overlapping, out-of-range or non-session pause")
        if cursor < a:
            segments.append((a, "unreviewed"))
        segments.append((z, "P"))
        cursor = z
    if cursor < stop:
        segments.append((stop, "unreviewed"))
    output = []
    cursor = first
    segment = 0
    for index, (a, z, n) in enumerate(intervals):
        if (cursor >= stop or a != days[cursor] or type(n) is not int
                or n != calendars.count(life.market, a, z) or cursor + n > stop):
            raise ValueError("inconsistent source interval")
        end = cursor + n
        while cursor < end:
            bound, state = segments[segment]
            right = min(bound, end)
            output.append((index, days[cursor], days[right - 1], right - cursor, state))
            cursor = right
            if right == bound:
                segment += 1
    if cursor != stop:
        raise ValueError("incomplete source coverage")
    return output


def add_pauses(calendars, life, rows, additions):
    """Split existing (first, last, count, evidence) rows without losing prior P.

    Return the same tuple layout as split_pauses. Only unreviewed sessions
    can receive new evidence. Reject any overlap, including duplicate input,
    so callers cannot count the same sessions twice.
    """
    rows = tuple(rows)
    if any(state not in ("P", "unreviewed") for _, _, _, state in rows):
        raise ValueError("unsupported prior evidence")
    parts = split_pauses(calendars, life, [(a, z, n) for a, z, n, _ in rows], additions)
    result = []
    for i, a, z, n, state in parts:
        prior = rows[i][3]
        if prior == "P" and state == "P":
            raise ValueError("new evidence overlaps a prior suspension")
        result.append((i, a, z, n, prior if state == "unreviewed" else state))
    return result
