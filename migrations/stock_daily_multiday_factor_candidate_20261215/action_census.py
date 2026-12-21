"""Offline, symmetric comparison of dated action lists and observed price changes."""
from fractions import Fraction as F

if __package__:
    from .history import _key
    from .intervals import Calendar
else:
    from history import _key
    from intervals import Calendar


def reconcile(sessions, quotes, registers):
    """Use one lead-in session and explicit partitions, even on empty days.

    quotes[day][(market, code)] is (positive volume, pre-close, close) for
    each listed identity. A zero-volume record is never a comparison price.
    registers[source][day, market] is a sequence of codes, or None if the
    source lacks that partition. No source is selected as authoritative.
    """
    days = Calendar(sessions).days
    if len(days) < 2 or set(quotes) != set(days) or not registers:
        raise ValueError("calendar, opening session and registers required")
    coverage = {(d, market) for d in days[1:] for market in ('SHSE', 'SZSE')}
    for daily in quotes.values():
        if not daily:
            raise ValueError("empty quote day")
        for key, (traded, pre, close) in daily.items():
            _key(*key)
            if (type(traded) is not bool or not isinstance(pre, F) or pre <= 0
                    or not isinstance(close, F) or close < 0 or (traded and not close)):
                raise ValueError("invalid daily observation")

    changes, unavailable, zero = set(), set(), set()
    for a, d in zip(days, days[1:]):
        for key, (trade, pre, _) in quotes[d].items():
            event = (d, *key)
            if not trade:
                zero.add(event)
            prior = quotes[a].get(key)
            if not trade or not prior or not prior[0]:
                unavailable.add(event)
            elif pre != prior[2]:
                changes.add(event)
    reports = {}
    for name, parts in registers.items():
        if set(parts) != coverage:
            raise ValueError("incomplete register partitions")
        events, missing, outside = set(), set(), set()
        for (day, market), codes in parts.items():
            if codes is None:
                missing.add((day, market))
                continue
            for code in codes:
                key = _key(market, code)
                event = day, *key
                if event in events:
                    raise ValueError("duplicate action key")
                events.add(event)
                if key not in quotes[day]:
                    outside.add(event)
        reports[name] = {
            'count': len(events),
            'missing_partitions': sorted(missing),
            'outside_roster': sorted(outside),
            'without_pair': sorted(events & unavailable),
            'unchanged': sorted(events - changes - unavailable - outside),
            'change_unlisted': sorted(x for x in changes - events if x[:2] not in missing),
            'change_uncovered': sorted(x for x in changes if x[:2] in missing),
            'zero_uncovered': sorted(x for x in zero if x[:2] in missing),
        }
    return dict(changes=sorted(changes), zero_volume=sorted(zero),
                without_pair=sorted(unavailable), registers=reports)
