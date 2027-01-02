"""Screen a single absolute multiplier against two unchanged external sessions."""
from dataclasses import dataclass
from fractions import Fraction as F


@dataclass(frozen=True)
class Boundary:
    outside_price: F
    outside_factor: F
    inside_price: F
    inside_relative_factor: F

    def allowed(self):
        """Invert the half-cent / half-factor-unit test for an unrounded scale."""
        p, h = F(1, 200), F(1, 20000)
        a, b = self.outside_price, self.outside_factor
        t, r = self.inside_price, self.inside_relative_factor
        if not all(isinstance(x, F) for x in (a, b, t, r)):
            raise ValueError("exact fractions required")
        if min(a, t) <= p or b <= h or r <= 0:
            raise ValueError("invalid boundary price, factor or ratio")
        return (max(F(0), (a-p)*(b-h)/(t+p)-h)/r, ((a+p)*(b+h)/(t-p)+h)/r)


def screen_boundaries(left: Boundary | None, right: Boundary | None) -> dict:
    """Missing neighbors cannot be replaced by a different date or counted as passing."""
    ranges = {side: edge.allowed() for side, edge in (("left", left), ("right", right))
              if edge is not None}
    out = {side: list(map(str, interval)) for side, interval in ranges.items()}
    if len(ranges) != 2:
        return dict(out, status="missing")
    lo = max(pair[0] for pair in ranges.values())
    hi = min(pair[1] for pair in ranges.values())
    return dict(out, status="compatible" if lo <= hi else "disjoint", lower=str(lo), upper=str(hi))
