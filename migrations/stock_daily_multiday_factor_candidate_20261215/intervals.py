"""Compress dated factor events into explicit session ranges, including gaps."""
from bisect import bisect_left
from fractions import Fraction

if __package__:
    from .history import _day, _key, Life
else:
    from history import _day, _key, Life


class Calendar:
    def __init__(self, sessions):
        self.days = tuple(_day(d) for d in sessions)
        if not self.days or self.days != tuple(sorted(set(self.days))):
            raise ValueError("invalid trading sessions")

    def spans(self, life: Life, events):
        """Yield [first, stop) session offsets and the source value or None.

        Events outside this exact identity interval do not seed it. A calendar
        disagreement requires explicit review. No synthetic IPO value is used.
        """
        _key(life.market, life.code)
        start = _day(life.listed)
        end = _day(life.delisted) if life.delisted is not None else None
        if end is not None and end <= start:
            raise ValueError("invalid listing interval")
        days = self.days
        first = bisect_left(days, start)
        stop = len(days) if end is None else bisect_left(days, end)
        if first >= stop:
            raise ValueError("no listed session")
        value = None
        previous = ""
        for day, factor in events:
            if not previous < _day(day) <= days[-1]:
                raise ValueError("unordered or future event")
            if not isinstance(factor, Fraction) or factor <= 0:
                raise ValueError("invalid factor")
            previous = day
            if day < start or (end is not None and day >= end):
                continue
            index = bisect_left(days, day)
            if days[index] != day:
                raise ValueError(f"event does not match trading calendar: {day}")
            if index > first:
                yield first, index, value
            first, value = index, factor
        yield first, stop, value


class MarketCalendars:
    """Market-scoped observation dates. Never infer closures from missing bars."""

    def __init__(self, sessions):
        if set(sessions) != {"SHSE", "SZSE"}:
            raise ValueError("both Shanghai and Shenzhen calendars required")
        self._markets = {m: Calendar(days) for m, days in sessions.items()}

    def days(self, market):
        if market not in self._markets:
            raise ValueError("unknown market")
        return self._markets[market].days

    def spans(self, life, events):
        """Use only this security's sessions, rejecting off-calendar events."""
        _key(life.market, life.code)
        return self._markets[life.market].spans(life, events)

    def count(self, market, first, last):
        """Inclusive interval. Endpoints must be sessions of this market."""
        dates = self.days(market)
        a = bisect_left(dates, _day(first))
        z = bisect_left(dates, _day(last))
        if a > z or z == len(dates) or dates[a] != first or dates[z] != last:
            raise ValueError("interval endpoints must be ordered market sessions")
        return z - a + 1
