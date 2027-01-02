"""Offline #41 screen of two contemporaneous top-holder lists.

Assumes complete, identically consolidated A-only registers, and a diagnostic
rule excluding each individual account with >=5% of all issued shares.
A range is a necessary condition only. Neither group membership nor timely
publication follows from the disclosure of a register date.
"""
from dataclasses import dataclass
from datetime import date

if __package__:
    from .dividend_review import validate_symbol
else:
    from dividend_review import validate_symbol


@dataclass(frozen=True)
class Register:
    symbol: str
    day: date
    entries: tuple[tuple[str, int], ...]
    classes: frozenset[str]


def _counts(register: Register, limit: int) -> dict[str, int]:
    if type(register.entries) is not tuple or len(register.entries) < 10:
        raise ValueError("expected at least ten ranked accounts")
    counts = {}
    previous = limit
    for row in register.entries:
        if type(row) is not tuple or len(row) != 2:
            raise ValueError("malformed account")
        name, shares = row
        if (type(name) is not str or not name or name.strip() != name or name in counts
                or type(shares) is not int or not 0 < shares <= previous):
            raise ValueError("invalid account, share count or rank")
        counts[name] = shares
        previous = shares
    if sum(counts.values()) > limit:
        raise ValueError("registered holdings exceed available capital")
    return counts


def bounds(symbol: str, day: date, issued: int, circulating: int,
           total: Register, unrestricted: Register, *, ordinary_a_only: bool) -> tuple[int, int]:
    """Inclusive integer bounds, with unranked accounts capped at the last rank."""
    validate_symbol(symbol)
    if (ordinary_a_only is not True or type(day) is not date
            or type(issued) is not int or type(circulating) is not int
            or not 0 < circulating <= issued):
        raise ValueError("need comparable A-only capital on the target day")
    for register in (total, unrestricted):
        if (type(register) is not Register or register.symbol != symbol
                or type(register.day) is not date or register.day != day
                or type(register.classes) is not frozenset or register.classes != {"A"}):
            raise ValueError("register identity or date mismatch")
    owners = _counts(total, issued)
    free = _counts(unrestricted, circulating)
    last_owner, last_free = min(owners.values()), min(free.values())
    if 20 * last_owner >= issued:
        raise ValueError("cannot rule out another qualifying account outside total list")
    if any(n > owners.get(k, last_owner) for k, n in free.items()):
        raise ValueError("unrestricted holdings exceed total or rank bound")
    outside = sum(n for k, n in free.items() if k not in owners)
    if outside + sum(owners.values()) > issued:
        raise ValueError("combined holdings exceed share capital")

    known = sum(free.get(k, 0) for k, n in owners.items() if 20 * n >= issued)
    missing = owners.keys() - free.keys()
    maximum = sum(min(owners[k], last_free) for k in missing if owners[k] * 20 >= issued)
    other = sum(min(owners[k], last_free) for k in missing if owners[k] * 20 < issued)
    # Capital outside the total list can absorb at most its entire balance.
    residual = circulating - sum(free.values())
    unlisted = issued - sum(owners.values()) - outside
    minimum = max(0, residual - unlisted - other)
    maximum = min(maximum, residual)
    if minimum > maximum:
        raise ValueError("rank bounds inconsistent with circulating capital")
    return circulating - known - maximum, circulating - known - minimum
