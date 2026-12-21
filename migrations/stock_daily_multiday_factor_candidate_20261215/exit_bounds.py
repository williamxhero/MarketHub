"""Reconcile an issuer's recorded P runs with explicit exit evidence."""
from bisect import bisect_left
from dataclasses import dataclass

if __package__:
    from .history import Life, _day
    from .pauses import Pause, split_pauses
else:
    from history import Life, _day
    from pauses import Pause, split_pauses


@dataclass(frozen=True)
class ExitBound:
    life: Life
    start: str
    stop: str
    basis: str


def check_exits(calendars, life, rows, bounds):
    """Verify the entire identity and return unresolved terminal session counts.

    Each row is (first, last, count, evidence), inclusive. A restoration
    concludes a run but says nothing about a later delisting. A terminal
    cutoff limits evidence and leaves [stop, delisted) unreviewed. Actual
    delisting may be a non-session. No deduction is made from trading.
    """
    days = calendars.days(life.market)
    rows = tuple(rows)
    windows = []
    tails = []
    terminal = False
    for bound in bounds:
        if bound.life != life or terminal:
            raise ValueError("wrong issuer or episode after terminal cutoff")
        if windows and bound.start == windows[-1].stop:
            raise ValueError("adjacent windows lack a distinct intervening session")
        kind = bound.basis
        tail = 0
        if kind != "restoration":
            if kind not in ("decision", "receipt", "publication", "delisting"):
                raise ValueError("unknown exit basis")
            if life.delisted is None or _day(life.delisted) > days[-1]:
                raise ValueError("terminal cutoff requires a covered delisting")
            if _day(bound.stop) > life.delisted:
                raise ValueError("cutoff after delisting")
            terminal = True
            tail = bisect_left(days, life.delisted) - bisect_left(days, _day(bound.stop))
            if kind != "delisting":
                kind = "decision_cutoff"
        windows.append(Pause(bound.start, bound.stop, kind))
        tails.append(tail)

    intervals = [(a, z, n) for a, z, n, status in rows]
    parts = split_pauses(calendars, life, intervals, windows)
    if len(parts) != len(rows) or any(rows[i][3] != status for i, *_, status in parts):
        raise ValueError("recorded P runs differ from supplied exit evidence")
    return tuple(tails)
