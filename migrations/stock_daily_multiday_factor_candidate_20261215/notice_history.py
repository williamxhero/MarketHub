"""Resolve explicitly linked cash notice revisions before a calendar date."""
from dataclasses import dataclass
from fractions import Fraction as F
import re

if __package__:
    from .action_prefix import CashNotice
    from .history import _day, _key
else:
    from action_prefix import CashNotice
    from history import _day, _key


@dataclass(frozen=True)
class Filing:
    notice: CashNotice
    replaces: str | None = None


def disclosed_before(cutoff, filings):
    """Return announced terms including upcoming events, not their effective factors.

    Same-day publication times are unknown. Corrections that change the
    effective date, branch, arrive on/after the event, or lack a predecessor
    require separate review. Do not silently re-date or overwrite a filing.
    """
    _day(cutoff)
    available = [row for row in filings if _day(row.notice.announced) < cutoff]
    selected = {}
    seen = set()
    for row in sorted(available, key=lambda r: r.notice.announced):
        n = row.notice
        key = (*_key(n.market, n.code), _day(n.effective))
        if (n.announced >= n.effective or not isinstance(n.cash, F) or n.cash <= 0
                or not isinstance(n.pdf_sha256, str)
                or not re.fullmatch('[0-9a-f]{64}', n.pdf_sha256)
                or n.pdf_sha256 in seen):
            raise ValueError("late, duplicate or malformed filing")
        prior = selected.get(key)
        if prior is None:
            if row.replaces is not None:
                raise ValueError("missing predecessor for the same action")
        elif prior.pdf_sha256 != row.replaces or prior.announced >= n.announced:
            raise ValueError("ambiguous or branched filing history")
        selected[key] = n
        seen.add(n.pdf_sha256)
    return tuple(selected[k] for k in sorted(selected))
