"""Expand provider-neutral dated events over an independently supplied listing roster."""
from dataclasses import dataclass
from datetime import date
from fractions import Fraction

if __package__:
    from .candidate import _key
else:
    from candidate import _key


@dataclass(frozen=True)
class Life:
    market: str
    code: str
    listed: str
    delisted: str | None = None


def _day(value):
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError("expected ISO day")
    return value


def expand(sessions, lives, events, quotes):
    """Yield exact source factors for [listing, delisting), preserving quote gaps.

    The caller supplies vetted ordinary-share identities, effective events and
    market sessions. True and False mean positive and zero volume respectively.
    A missing quote is never inferred to be a suspension. Consume the entire
    iterator before accepting a candidate.
    """
    days = tuple(_day(d) for d in sessions)
    if not days or tuple(sorted(set(days))) != days or set(quotes) != set(days):
        raise ValueError("invalid calendar or missing daily quote partition")
    roster = {}
    for life in lives:
        key = _key(life.market, life.code)
        start = _day(life.listed)
        end = None if life.delisted is None else _day(life.delisted)
        if key in roster or (end and end <= start):
            raise ValueError("duplicate identity or empty listing interval")
        if not any(start <= d and (end is None or d < end) for d in days):
            raise ValueError("listing does not overlap the calendar")
        roster[key] = life
    if not roster or set(events) != set(roster):
        raise ValueError("history keys must match the full window union")
    positions = {}
    for key, history in events.items():
        previous = ""
        for day, factor in history:
            if not previous < _day(day) <= days[-1]:
                raise ValueError(f"unordered or future factor event for {key}")
            if not isinstance(factor, Fraction) or factor <= 0:
                raise ValueError(f"invalid factor for {key}")
            previous = day
        positions[key] = -1
    ordered = sorted(roster)
    for day in days:
        active = {key for key, life in roster.items()
                  if life.listed <= day and (life.delisted is None or day < life.delisted)}
        for key, traded in quotes[day].items():
            if type(traded) is not bool or (traded and key not in active):
                raise ValueError(f"unresolved volume or outside trade for {key} on {day}")
        for key in ordered:
            if key not in active:
                continue
            history = events[key]
            i = positions[key]
            while i + 1 < len(history) and history[i+1][0] <= day:
                i += 1
            if i < 0 or history[i][0] < roster[key].listed:
                raise ValueError(f"no effective factor for {key} on {day}")
            positions[key] = i
            status = ("missing_quote" if key not in quotes[day] else
                      "traded" if quotes[day][key] else "zero_volume")
            yield day, *key, history[i][1], status
