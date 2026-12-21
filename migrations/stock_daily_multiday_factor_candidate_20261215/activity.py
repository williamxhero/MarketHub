"""Compare reported trading activity independently of listing status."""
from dataclasses import dataclass
from decimal import Decimal

if __package__:
    from .history import _day, _key
else:
    from history import _day, _key


@dataclass(frozen=True)
class Observation:
    market: str
    code: str
    day: str
    volume: int | None
    close: Decimal | None
    previous: Decimal | None


@dataclass(frozen=True)
class ActivityReview:
    blank: tuple[str, ...]
    zero: tuple[str, ...]
    positive: tuple[str, ...]
    differences: tuple[tuple[Observation, Observation], ...]


def compare_activity(calendars, market, code, first, last, daily, trades):
    """Check inclusive daily rows against an independent positive-volume tape.

    Inputs must be scoped to one security and the exact requested sessions.
    A missing daily row is an error. A blank volume is unresolved, even if
    absent from the tape. Value differences retain both observations.
    """
    _key(market, code)
    days = calendars.days(market)
    start = days.index(_day(first))
    stop = days.index(_day(last)) + 1
    if start >= stop:
        raise ValueError("empty activity window")
    sessions = days[start:stop]
    expected = set(sessions)

    def index(rows, tape):
        result = {}
        for row in rows:
            if (row.market, row.code) != (market, code) or _day(row.day) not in expected:
                raise ValueError("observation outside window or security")
            if row.day in result:
                raise ValueError("duplicate observation")
            v = row.volume
            if v is not None and (type(v) is not int or v < 0):
                raise ValueError("invalid volume")
            if tape and not v:
                raise ValueError("trade requires positive volume")
            for price in (row.close, row.previous):
                if price is None and not v:
                    continue
                if not isinstance(price, Decimal) or not price.is_finite() or price <= 0:
                    raise ValueError("invalid price")
            result[row.day] = row
        return result

    full = index(daily, False)
    tape = index(trades, True)
    if full.keys() != expected:
        raise ValueError("incomplete daily observations")
    positive = tuple(d for d in sessions if full[d].volume)
    if set(positive) != tape.keys():
        raise ValueError("positive volume dates disagree")
    return ActivityReview(
        tuple(d for d in sessions if full[d].volume is None),
        tuple(d for d in sessions if full[d].volume == 0),
        positive,
        tuple((full[d], tape[d]) for d in positive if full[d] != tape[d]),
    )
