"""Relearn a withdrawn positive prerequisite as a bounded conjunction."""
from dataclasses import dataclass, replace
from fractions import Fraction
from hashlib import sha256
from itertools import combinations
import json

from experiments.permission_inference import (
    Correction, _group_new_attempts, eligible, independent_pairs, labels, transition_scope,
)


@dataclass(frozen=True)
class ConjunctionOffer:
    id: int
    left: frozenset[str]
    right: frozenset[str]
    cost: int

    def __post_init__(self):
        if self.cost < 1:
            raise ValueError("observation cost must be positive")


def choose_conjunction_offer(offers, hypotheses, *, budget, targeted):
    """Rank affordable offers by worst-case separation of whole conjunctions."""
    candidates = [frozenset(condition) for condition in hypotheses]
    best, best_score = None, Fraction(0)
    for offer in offers:
        if offer.cost > budget:
            continue
        if not targeted:
            return offer
        left = [condition <= offer.left for condition in candidates]
        right = [condition <= offer.right for condition in candidates]
        # This learner needs a success/failure pair. Only use contrasts that
        # produce a matched pair under every currently viable hypothesis.
        if any(a == b for a, b in zip(left, right)):
            continue
        count = sum(left)
        score = Fraction(min(count, len(candidates) - count), offer.cost)
        if score > best_score:
            best, best_score = offer, score
    return best


def relearn_conjunction(history, attempts, scope, withdrawn, *, minimum_pairs, maximum_width, maximum_predicates):
    """Enumerate all bounded conjunctions and adopt only a unique fit."""
    if minimum_pairs < 2 or maximum_width < 2 or maximum_predicates < maximum_width:
        raise ValueError("invalid conjunctive repair limits")
    if withdrawn.status != "conflict" or not withdrawn.excluded:
        raise ValueError("conjunctive repair requires a withdrawn rule")
    groups, _ = _group_new_attempts(attempts, {})
    pairs = groups.get(scope, ())
    evidence = tuple(sorted(event.id for pair in pairs for event in (pair.success, pair.blocked)))
    if not independent_pairs(pairs, minimum_pairs):
        return Correction("insufficient", excluded=withdrawn.excluded, observations=evidence)
    old = {labels(event.preconditions) for event in history
           if event.transition_succeeded and eligible(event) and transition_scope(event) == scope}
    successes = [labels(pair.success.observed_states_before) for pair in pairs]
    failures = [labels(pair.blocked.observed_states_before) for pair in pairs]
    if len(old) != 1:
        return Correction("ambiguous", excluded=withdrawn.excluded, observations=evidence)
    prior, = old
    shared = frozenset.intersection(*successes, *failures)
    stable = prior & shared
    if len(prior - stable) != 1:
        return Correction("ambiguous", excluded=withdrawn.excluded, observations=evidence)
    candidate_states = sorted(frozenset.intersection(*successes) - shared)
    if len(candidate_states) > maximum_predicates:
        return Correction("capacity", excluded=withdrawn.excluded, observations=evidence)
    hypotheses = []
    for width in range(1, min(maximum_width, len(candidate_states)) + 1):
        for states in combinations(candidate_states, width):
            if all(not set(states) <= reading for reading in failures):
                hypotheses.append(states)
    hypotheses = tuple(hypotheses)
    if len(hypotheses) != 1:
        return Correction("ambiguous" if hypotheses else "conflict", hypotheses,
                          withdrawn.excluded, observations=evidence)
    required = sorted(stable | frozenset(hypotheses[0]))
    replacements = []
    for pair in pairs:
        raw = pair.success
        signature = json.dumps([raw.id, required], separators=(",", ":")).encode()
        tag = sha256(signature).hexdigest()[:24]
        replacements.append(replace(raw, id=f"conjunction:{tag}", preconditions=required))
    return Correction("resolved", hypotheses, withdrawn.excluded, tuple(replacements), evidence)
