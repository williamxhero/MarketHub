"""Timing-constrained counterpart to the retrospective cash diagnostic."""
from datetime import date
from decimal import Decimal
from typing import Iterable, Mapping

if __package__:
    from .dividend_review import Payment, Review, review
    from .evidence_time import Evidence, assess
else:
    from dividend_review import Payment, Review, review
    from evidence_time import Evidence, assess


def review_as_of(
    symbol: str, day: date, close: Decimal, shares: int, events: Iterable[Payment], *,
    volume: int | None, quote: Evidence, shares_source: Evidence, coverage: Evidence,
    payment_sources: Mapping[date, Iterable[Evidence]],
    include_period_start: bool | None = None,
) -> Review:
    """Require timing for the quote, capital, ledger coverage and every supplied payment.

    Callers must bind the original records to the same security and amounts.
    Coverage describes the ledger through the observation day, including no-event
    cases. Supply only the inputs used for the observation, not future events.
    """
    payments = tuple(events)
    if set(payment_sources) != {item.ex for item in payments}:
        raise ValueError("payment evidence keys must match ex-dates")
    holds = set(assess(day, (quote, shares_source, coverage)))
    if quote.effective_day != day:
        holds.add("quote_day_mismatch")
    if shares_source.effective_day != day:
        holds.add("shares_day_mismatch")
    if coverage.effective_day != day:
        holds.add("coverage_day_mismatch")
    for ex, sources in payment_sources.items():
        if type(ex) is not date or ex > day:
            raise ValueError("expected a historical ex-date")
        evidence = tuple(sources)
        holds.update(assess(day, evidence))
        if any(item.effective_day != ex for item in evidence):
            holds.add("payment_day_mismatch")
    if holds:
        return Review("+".join(sorted(holds)))
    return review(symbol, day, close, shares, payments, volume=volume,
                  include_period_start=include_period_start)
