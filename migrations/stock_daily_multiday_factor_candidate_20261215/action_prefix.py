"""Retrospective cash-action diagnostic, with no future factor or terminal anchor."""
from dataclasses import dataclass
from fractions import Fraction as F
import re

if __package__:
    from .action_reference import OrdinaryTerms, action_reference
    from .edition_replay import Quote
    from .history import _day, _key
    from .intervals import Calendar
else:
    from action_reference import OrdinaryTerms, action_reference
    from edition_replay import Quote
    from history import _day, _key
    from intervals import Calendar


@dataclass(frozen=True)
class CashNotice:
    market: str
    code: str
    announced: str
    effective: str
    cash: F
    pdf_sha256: str


def replay_days(sessions, quotes, notices):
    """Yield (session, key -> (run start, factor)) for a verified positive-volume panel.

    Only adjacent traded dates share a base. Each new run starts at one,
    without claiming a listing factor, or bridging a gap. Prices are used to
    validate, never to infer a missing cash term. Exhaust the iterator before
    accepting a diagnostic. Publication dates do not attest availability times.
    """
    days = Calendar(sessions).days
    if set(quotes) != set(days):
        raise ValueError("incomplete quote calendar")
    actions = {day: {} for day in days}
    for item in notices:
        key = _key(item.market, item.code)
        if (_day(item.effective) not in actions or _day(item.announced) >= item.effective
                or not isinstance(item.cash, F) or item.cash <= 0
                or not isinstance(item.pdf_sha256, str)
                or not re.fullmatch('[0-9a-f]{64}', item.pdf_sha256)):
            raise ValueError("invalid or late notice")
        if key in actions[item.effective]:
            raise ValueError("ambiguous notice revision")
        actions[item.effective][key] = item.cash

    previous = {}
    for day in days:
        today = quotes[day]
        if not today or not actions[day].keys() <= (previous.keys() & today.keys()):
            raise ValueError("unpaired notice or empty partition")
        current = {}
        for key in sorted(today):
            _key(*key)
            q = today[key]
            if not isinstance(q, Quote) or any(not isinstance(x, F) or x <= 0
                                               for x in (q.pre_close, q.close)):
                raise ValueError("invalid quote")
            if key not in previous:
                current[key] = (day, F(1), q.close)
                continue
            start, value, close = previous[key]
            cash = actions[day].get(key)
            reference = (action_reference(close, ordinary=OrdinaryTerms(cash=cash))
                         if cash is not None else close)
            if q.pre_close != reference:
                raise ValueError(f"unexplained reference on {day} for {key}")
            current[key] = (start, value * close / reference, q.close)
        previous = current
        yield day, {k: (start, value) for k, (start, value, _) in current.items()}
