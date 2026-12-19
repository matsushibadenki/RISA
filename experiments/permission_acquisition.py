"""Choose a matched observation using the currently plausible predicates."""
from dataclasses import dataclass
from fractions import Fraction


@dataclass(frozen=True)
class ObservationOffer:
    id: int
    left: frozenset[str]
    cost: int

    def __post_init__(self):
        if self.cost < 1:
            raise ValueError("observation cost must be positive")


def choose_observation(offers, hypotheses, *, budget, targeted):
    """Return an affordable offer from the fixed order or by separation per unit cost.

    Each hypothesis predicts which side of the matched observation succeeds.
    Prefer offers that leave fewer hypotheses even under the less informative
    outcome. Follow the fixed order when scores tie.
    """
    affordable = [offer for offer in offers if offer.cost <= budget]
    if not affordable:
        return None
    if not targeted:
        return affordable[0]
    possible = frozenset(hypotheses)
    best, highest = None, Fraction(0)
    for offer in affordable:
        left = len(offer.left & possible)
        score = Fraction(min(left, len(possible) - left), offer.cost)
        if score > highest:
            best, highest = offer, score
    return best
