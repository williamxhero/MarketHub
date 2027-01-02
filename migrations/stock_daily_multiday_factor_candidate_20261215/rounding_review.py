"""Compare rounding hypotheses offline. Never seed a path from the observations."""
from fractions import Fraction

if __package__:
    from .intervals import Calendar
else:
    from intervals import Calendar


def half_up(value, places):
    if not isinstance(value, Fraction) or value <= 0:
        raise ValueError("positive rational required")
    if type(places) is not int or not 0 <= places <= 12:
        raise ValueError("invalid precision")
    scale = 10 ** places
    result = Fraction(int(value * scale + Fraction(1, 2)), scale)
    if not result:
        raise ValueError("rounded to zero")
    return result


def compare_rounding(sessions, prices, observed, seed, rules):
    """One identity, ordered positive-volume dates. Each rule is (mode, places).

    'exact' rounds the full product only for comparison. 'carry' multiplies
    the previous simulated display by the next price ratio, then rounds.
    Rules must cover every date including the initial display. No fitting.
    """
    days = Calendar(sessions).days
    if set(prices) != set(days[1:]) or set(observed) != set(days) or set(rules) != set(days):
        raise ValueError("incomplete or extra inputs")
    full = displayed = seed
    differences = {}
    for day in days:
        if day != days[0]:
            close, reference = prices[day]
            if any(not isinstance(x, Fraction) or x <= 0 for x in (close, reference)):
                raise ValueError("invalid price")
            ratio = close / reference
            full *= ratio
            displayed *= ratio
        mode, places = rules[day]
        if mode not in ("exact", "carry"):
            raise ValueError("invalid mode")
        displayed = half_up(full if mode == "exact" else displayed, places)
        actual = observed[day]
        if not isinstance(actual, Fraction) or actual <= 0:
            raise ValueError("invalid observation")
        if actual != displayed:
            differences[day] = (actual, displayed)
    return differences
