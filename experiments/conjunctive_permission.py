"""Relearn a withdrawn positive prerequisite as a bounded conjunction."""
from dataclasses import dataclass, replace
from fractions import Fraction
from functools import lru_cache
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


def choose_conjunction_lookahead(offers, hypotheses, *, budget, depth, max_offers):
    """Choose a bounded decision tree using only the remaining hypotheses.

    Rank trees by the number of hypotheses resolved, then by the largest
    remaining ambiguity, then by cost summed over equally weighted hypotheses.
    Resolve ties using the original menu order.
    """
    if not 1 <= depth <= 3 or not 1 <= max_offers <= 12:
        raise ValueError("invalid lookahead limits")
    if len(hypotheses) <= 1:
        return None
    affordable = tuple(offer for offer in offers if offer.cost <= budget)
    if len(affordable) > max_offers:
        return choose_conjunction_offer(affordable, hypotheses, budget=budget, targeted=True)
    candidates = tuple(frozenset(condition) for condition in hypotheses)
    partitions = []
    for offer in affordable:
        left = frozenset(i for i, condition in enumerate(candidates) if condition <= offer.left)
        right = frozenset(i for i, condition in enumerate(candidates) if condition <= offer.right)
        # Predicted identical outcomes cannot be used as a matched pair.
        partitions.append((left - right, right - left))

    @lru_cache(maxsize=None)
    def evaluate(remaining, available, balance, steps):
        size = len(remaining)
        best = (-int(size == 1), size, 0)
        choice = None
        if size <= 1 or not steps:
            return best, choice
        for index in available:
            offer = affordable[index]
            if offer.cost > balance:
                continue
            first, second = (side & remaining for side in partitions[index])
            if not first or not second or len(first) + len(second) != size:
                continue
            later = tuple(item for item in available if item != index)
            a, _ = evaluate(first, later, balance - offer.cost, steps - 1)
            b, _ = evaluate(second, later, balance - offer.cost, steps - 1)
            score = (a[0] + b[0], max(a[1], b[1]), size * offer.cost + a[2] + b[2])
            if score < best:
                best, choice = score, index
        return best, choice

    _, chosen = evaluate(frozenset(range(len(candidates))), tuple(range(len(affordable))), budget, depth)
    evaluate.cache_clear()
    return None if chosen is None else affordable[chosen]


def relearn_conjunction(history, attempts, scope, withdrawn, *, minimum_pairs, maximum_width,
                       maximum_predicates, inclusion_minimal=False):
    """Adopt a unique bounded fit, optionally excluding redundant supersets."""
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
            condition = frozenset(states)
            if inclusion_minimal and any(existing <= condition for _, existing in hypotheses):
                continue
            if all(not condition <= reading for reading in failures):
                hypotheses.append((states, condition))
    hypotheses = tuple(states for states, _ in hypotheses)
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
