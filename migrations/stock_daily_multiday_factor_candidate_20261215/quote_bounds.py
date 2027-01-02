"""Exact, non-authorizing checks for a positive-volume daily quote."""
from dataclasses import dataclass
from fractions import Fraction

if __package__:
    from .history import _day, _key
else:
    from history import _day, _key


@dataclass(frozen=True)
class QuoteCheck:
    single_price: bool
    amount_gap: Fraction
    implied_reference: Fraction
    reference_matches: bool

    @property
    def amount_compatible(self):
        return self.amount_gap == 0


def check_quote(market, code, day, *, ohlc, shares, amount, amount_half,
                reference, change):
    """Check a reported turnover interval against low/high times share count.

    Prices, change and amount are exact yuan fractions. The change must be
    absolute (close minus reference), never a percentage. The amount interval
    is closed. Overlap does not prove that any particular trade occurred.
    """
    _key(market, code)
    _day(day)
    if type(shares) is not int or shares <= 0:
        raise ValueError("expected positive integer shares")
    if not isinstance(ohlc, tuple) or len(ohlc) != 4:
        raise ValueError("expected (open, high, low, close)")
    if not all(isinstance(x, Fraction) for x in (*ohlc, amount, amount_half,
                                                reference, change)):
        raise ValueError("expected exact fractions")
    opening, high, low, close = ohlc
    if not (0 < low <= opening <= high and low <= close <= high):
        raise ValueError("invalid OHLC bounds")
    if not 0 <= amount_half < amount or reference <= 0 or close <= change:
        raise ValueError("invalid amount or reference")
    gap = max(Fraction(0), low * shares - (amount + amount_half),
              (amount - amount_half) - high * shares)
    implied = close - change
    return QuoteCheck(low == high, gap, implied, implied == reference)
