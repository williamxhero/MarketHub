"""Offline screening of a listing prefix, with no synthetic factor observations."""
from fractions import Fraction

if __package__:
    from .identity import partition
    from .history import _day
else:
    from identity import partition
    from history import _day


def inspect_prefix(sessions, life, first_event, factors, raw, forward, backward, exchange):
    """Compare three price series to five independent exchange fields.

    Each series maps sessions to (open, high, low, close, previous close).
    Supply a window starting on the listing day and ending before the second
    event. A matching price scale never supplies a missing source event.
    """
    days = tuple(sessions)
    if partition(days, [life]) != [(0, len(days), life)] or days[0] != life.listed:
        raise ValueError("expected a single identity starting on its listing session")
    if _day(first_event) not in days[1:-1]:
        raise ValueError("need an observation before and after the first event")
    if len(factors) != 2 or any(not isinstance(v, Fraction) or v <= 0 for v in factors):
        raise ValueError("expected exact positive forward and backward multipliers")
    tables = (raw, forward, backward, exchange)
    for table in tables:
        if set(table) != set(days):
            raise ValueError("incomplete or extra session")
        for row in table.values():
            if len(row) != 5 or any(not isinstance(v, Fraction) or v <= 0 for v in row):
                raise ValueError("expected five positive exact prices")
            opening, high, low, close, _ = row
            if not low <= min(opening, close) <= max(opening, close) <= high:
                raise ValueError("price outside daily range")
    outcome = {"missing_source_dates": days[:days.index(first_event)],
               "exchange_differences": [], "series": {}}
    for day in days:
        for index, (x, y) in enumerate(zip(raw[day], exchange[day], strict=True)):
            if x != y:
                outcome["exchange_differences"].append((day, index))
    for name, table, factor in zip(("forward", "backward"), tables[1:3], factors, strict=True):
        checks = {"prefix_equal_raw": [], "prefix_scaled": [], "prefix_other": [],
                  "event_or_later_differences": [], "ratio_breaks": []}
        for i, day in enumerate(days):
            ratios = {a / b for a, b in zip(table[day], raw[day], strict=True)}
            if day < first_event:
                if ratios == {1}:
                    checks["prefix_equal_raw"].append(day)
                elif ratios == {factor}:
                    checks["prefix_scaled"].append(day)
                else:
                    checks["prefix_other"].append(day)
            elif ratios != {factor}:
                checks["event_or_later_differences"].append(day)
            if i:
                prior = days[i - 1]
                if table[prior][3] * raw[day][4] != raw[prior][3] * table[day][4]:
                    checks["ratio_breaks"].append(day)
        outcome["series"][name] = checks
    outcome["exchange_reference_changes"] = [
        today for prior, today in zip(days, days[1:])
        if exchange[prior][3] != exchange[today][4]
    ]
    return outcome
