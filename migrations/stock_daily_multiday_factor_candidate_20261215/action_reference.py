"""Offline reference hypotheses for a single action and one share class."""
from dataclasses import dataclass
from fractions import Fraction as F

if __package__:
    from .rounding_review import half_up
else:
    from rounding_review import half_up


@dataclass(frozen=True)
class OrdinaryTerms:
    """Amounts per original share. Rights price is per subscribed share."""
    cash: F = F(0)
    bonus: F = F(0)
    rights: F = F(0)
    rights_price: F = F(0)


def action_reference(close: F, *, ordinary: OrdinaryTerms | None = None,
                     disclosed: F | None = None) -> F:
    """Require a single basis. A special published price is never recalculated."""
    if not isinstance(close, F) or close <= 0:
        raise ValueError("expected a positive exact prior close")
    if (ordinary is None) == (disclosed is None):
        raise ValueError("select exactly one reference basis")
    if disclosed is not None:
        if not isinstance(disclosed, F) or disclosed <= 0:
            raise ValueError("invalid published reference")
        return disclosed
    if not isinstance(ordinary, OrdinaryTerms):
        raise ValueError("invalid ordinary terms")
    t = ordinary
    if any(not isinstance(x, F) or x < 0 for x in (t.cash, t.bonus, t.rights, t.rights_price)):
        raise ValueError("expected nonnegative exact terms")
    if bool(t.rights) != bool(t.rights_price) or not (t.cash or t.bonus or t.rights):
        raise ValueError("missing action or incomplete subscription")
    if t.cash >= close:
        raise ValueError("unsupported distribution")
    return half_up((close - t.cash + t.rights * t.rights_price)
                   / (1 + t.bonus + t.rights), 2)
