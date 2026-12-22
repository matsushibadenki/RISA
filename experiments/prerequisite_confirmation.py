"""Select and validate independent one-condition confirmations."""
from dataclasses import dataclass

from experiments.permission_inference import labels, transition_scope


@dataclass(frozen=True)
class ConfirmationOffer:
    name: str
    signal: str
    observable: bool
    cost: int

    def __post_init__(self):
        if self.cost <= 0:
            raise ValueError("confirmation needs a positive cost")


def outstanding_conditions(offers, successes):
    """A complete success without an observable state refutes its necessity."""
    states = [labels(event.observed_states_before) for event in successes
              if event.before_state_observed and event.transition_succeeded]
    return {offer.name for offer in offers if not offer.observable
            or not any(offer.signal not in reading for reading in states)}


def choose_confirmation(offers, outstanding, budget):
    """Skip discharged and unobservable conditions before requesting outcomes."""
    return min((offer for offer in offers if offer.name in outstanding and offer.observable
                and offer.cost <= budget), key=lambda offer: offer.cost, default=None)


def classify_confirmation(offer, pair, scope):
    """Distinguish necessity, irrelevance and an unusable contrast."""
    present, absent = pair.success, pair.blocked
    with_state, without_state = (labels(event.observed_states_before) for event in (present, absent))
    if (not offer.observable or not pair.comparable_inputs() or not present.transition_succeeded
            or transition_scope(present) != scope or with_state - without_state != {offer.signal}
            or without_state - with_state):
        return "inconclusive"
    if absent.transition_succeeded:
        return "irrelevant" if transition_scope(absent) == scope else "inconclusive"
    return "required" if pair.comparable() else "inconclusive"
