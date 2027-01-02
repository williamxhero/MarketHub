"""Offline #41 timing checks, independent of value and licensing checks.

Use one evidence set per candidate and share class. A source's issue date,
catalogue timestamp or later download is not historical access evidence.
"""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Iterable


BEIJING = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class Evidence:
    """One required input. available_at must refer to the exact version used."""

    effective_day: date | None
    issue_day: date | None = None
    indexed_at: datetime | None = None
    available_at: datetime | None = None


def cutoff(day: date) -> datetime:
    if type(day) is not date:
        raise ValueError("expected a trade date")
    return datetime.combine(day, time(15, 30), tzinfo=BEIJING)


def assess(day: date, required: Iterable[Evidence]) -> tuple[str, ...]:
    """Return timing holds for review, never an approval.

    With conflicting timestamps even an earlier access claim requires review.
    An index time after cutoff only rules out using that index as timely proof.
    """
    end = cutoff(day)
    holds = set()
    count = 0
    for item in required:
        count += 1
        for value in (item.effective_day, item.issue_day):
            if value is not None and type(value) is not date:
                raise ValueError("expected calendar date")
        for stamp in (item.indexed_at, item.available_at):
            if stamp is not None and (type(stamp) is not datetime or stamp.utcoffset() is None):
                raise ValueError("timestamp must include a UTC offset")
        if item.effective_day is None:
            holds.add("effective_day_unverified")
        elif item.effective_day > day:
            holds.add("not_effective")
        if item.issue_day is not None and item.issue_day > day:
            holds.add("future_issue_day")
        if item.indexed_at is not None and item.indexed_at > end:
            holds.add("late_index")
        if item.available_at is None:
            holds.add("availability_unverified")
        elif item.available_at > end:
            holds.add("late_availability")
    if not count:
        raise ValueError("missing evidence set")
    return tuple(sorted(holds))
