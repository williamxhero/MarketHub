"""Offline diagnostics for quoted previous closes within one listing identity."""
from dataclasses import dataclass
from fractions import Fraction

if __package__:
    from .identity import partition
else:
    from identity import partition


@dataclass(frozen=True)
class ReferenceCheck:
    previous: str
    current: str
    missing_sessions: tuple[str, ...]
    expected: Fraction | None
    reported: Fraction
    outcome: str
    repeated_prior_reference: bool


def compare_references(sessions, life, quotes, actions):
    """Compare exact (close, prevClose) quotes to independently documented terms.

    An action maps an observation date to (cash per old share, shares per old
    share after distribution), or None for explicit no-reference treatment.
    Results spanning missing sessions compare observations only. No inference
    about intervening dates, price precision, or source approval is made.
    """
    days = tuple(sessions)
    if partition(days, [life]) != [(0, len(days), life)]:
        raise ValueError("window crosses identity boundary")
    if not quotes or not set(quotes) <= set(days):
        raise ValueError("empty or out-of-window quotes")
    if not set(actions) <= set(quotes):
        raise ValueError("action without a matching observation")
    result = []
    last = None
    for i, day in enumerate(days):
        if day not in quotes:
            continue
        close, reference = quotes[day]
        if any(not isinstance(v, Fraction) or v <= 0 for v in (close, reference)):
            raise ValueError("expected positive exact quotes")
        if last is None:
            if day in actions:
                raise ValueError("action lacks prior observation")
        else:
            previous = days[last]
            prior_close, prior_reference = quotes[previous]
            expected = prior_close
            if day in actions:
                terms = actions[day]
                if terms is None:
                    expected = None
                else:
                    cash, units = terms
                    if not (isinstance(cash, Fraction) and isinstance(units, Fraction)
                            and 0 <= cash < prior_close and units > 0):
                        raise ValueError("invalid distribution terms")
                    expected = (prior_close - cash) / units
            if expected is None:
                outcome = "no_ex_reference"
            elif reference == expected:
                outcome = "action_match" if day in actions else "unchanged"
            else:
                outcome = "action_difference" if day in actions else "unexplained"
            result.append(ReferenceCheck(
                previous, day, days[last + 1:i], expected, reference, outcome,
                reference == prior_reference and reference != prior_close,
            ))
        last = i
    return result
