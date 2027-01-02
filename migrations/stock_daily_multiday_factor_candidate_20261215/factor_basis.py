"""Diagnostic only: can two rounded series share one constant scale?"""

from collections.abc import Iterable
from datetime import date
from fractions import Fraction


def screen_basis(rows: Iterable[tuple[str, str, Fraction, Fraction]],
                 fore_half: Fraction, back_half: Fraction) -> dict:
    """Check ordered (issuer identity, ISO day, fore, back) events from one snapshot.

    The caller supplies a stable identity including the listing spell and source
    version, and checks the event window. Both factor intervals are closed.
    """
    if any(not isinstance(h, Fraction) or h < 0 for h in (fore_half, back_half)):
        raise ValueError("expected nonnegative exact half-units")
    previous = identity = None
    breaks = []
    count = 0
    for key, day, fore, back in rows:
        if not isinstance(key, str) or not key.strip() or (count and key != identity):
            raise ValueError("expected a single issuer identity")
        if (not isinstance(day, str) or date.fromisoformat(day).isoformat() != day
                or (count and day <= previous)):
            raise ValueError("expected unique increasing ISO dates")
        if (not isinstance(fore, Fraction) or fore <= fore_half
                or not isinstance(back, Fraction) or back <= back_half):
            raise ValueError("both factor intervals must be strictly positive")
        lo = (back - back_half) / (fore + fore_half)
        hi = (back + back_half) / (fore - fore_half)
        if count and (lo > prev_hi or hi < prev_lo):
            breaks.append((previous, day))
        if not count or lo > lower:
            lower, lower_day = lo, day
        if not count or hi < upper:
            upper, upper_day = hi, day
        identity, previous, prev_lo, prev_hi = key, day, lo, hi
        count += 1
    if count < 2:
        raise ValueError("need at least two events")
    return dict(compatible=lower <= upper, lower=lower, upper=upper,
                lower_day=lower_day, upper_day=upper_day, adjacent_breaks=breaks)
