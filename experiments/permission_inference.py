"""Infer one disputed positive precondition from matched observations."""
from collections import defaultdict
from dataclasses import dataclass, replace

from risa.core.models import Event
from risa.engine.graph_builder import normalize_label


def labels(values):
    return frozenset(normalize_label(value) for value in values)


def transition_scope(event: Event) -> tuple:
    """Group the observed outcome with its structural and binding conditions."""
    return (
        normalize_label(event.action), labels(event.observed_effects), labels(event.consumed_states),
        tuple(sorted(event.state_group_updates.items())), tuple(sorted(event.numeric_preconditions.items())),
        tuple(sorted(event.state_variable_deltas.items())),
        labels(event.actor_roles), labels(event.target_roles),
        normalize_label(event.actor) == normalize_label(event.target or ""), labels(event.context_tags),
    )


def eligible(event: Event) -> bool:
    return bool(event.target and event.actor_roles and event.target_roles
                and not (event.context_tags or event.entity_bindings or event.entity_role_bindings
                         or event.entity_relations or event.entity_relations_observed))


@dataclass(frozen=True)
class MatchedAttempts:
    success: Event
    blocked: Event
    success_variables: dict[str, float]
    blocked_variables: dict[str, float]

    def comparable_inputs(self) -> bool:
        first, second = self.success, self.blocked
        return (
            first.id != second.id and first.episode_id == second.episode_id
            and first.episode_id != "__default__"
            and eligible(first) and eligible(second)
            and first.before_state_observed and second.before_state_observed
            and first.action == second.action and first.actor == second.actor and first.target == second.target
            and labels(first.actor_roles) == labels(second.actor_roles)
            and labels(first.target_roles) == labels(second.target_roles)
            and labels(first.context_tags) == labels(second.context_tags)
            and self.success_variables == self.blocked_variables
            and all(self.success_variables.get(name, float("-inf")) >= bound
                    for name, bound in first.numeric_preconditions.items())
        )

    def comparable(self) -> bool:
        return (self.comparable_inputs() and self.success.transition_succeeded
                and not self.blocked.transition_succeeded
                and bool(self.success.observed_effects) and not self.blocked.observed_effects)


@dataclass(frozen=True)
class Correction:
    status: str
    hypotheses: tuple[str, ...] | tuple[tuple[str, ...], ...] = ()
    excluded: tuple[str, ...] = ()
    replacements: tuple[Event, ...] = ()
    observations: tuple[str, ...] = ()


def _group_new_attempts(attempts, seen):
    groups, added = defaultdict(list), {}
    for pair in attempts:
        if not pair.comparable():
            continue
        ids = (pair.success.id, pair.blocked.id)
        previous = [added.get(event_id, seen.get(event_id)) for event_id in ids]
        if any(old is not None for old in previous):
            if any(old != pair for old in previous):
                raise ValueError("matched observation IDs must identify one pair")
            continue
        added.update((event_id, pair) for event_id in ids)
        groups[transition_scope(pair.success)].append(pair)
    return groups, added


def infer_corrections(history, attempts, *, minimum_pairs):
    """Keep only positive predicates consistent with every matched observation.

    Failed complete observations can refute old conjunctions independently of
    whether a replacement is unique. Replacements require one old conjunction,
    one disputed member of it, and independent scenes. Incomplete or mismatched
    observations do not count as either support or refutation.
    """
    if minimum_pairs < 2:
        raise ValueError("independent matched observations are required")
    groups, _ = _group_new_attempts(attempts, {})
    evidence = defaultdict(list)
    for event in history:
        if event.transition_succeeded and eligible(event):
            scope = transition_scope(event)
            if scope in groups:
                evidence[scope].append(event)
    return {scope: _infer_group(groups[scope], evidence[scope], minimum_pairs) for scope in groups}


class IncrementalPermissionInference:
    """Recheck only scopes with new evidence against immutable original history."""

    def __init__(self, history, *, minimum_pairs):
        if minimum_pairs < 2:
            raise ValueError("independent matched observations are required")
        self._minimum_pairs = minimum_pairs
        self._history = defaultdict(list)
        for event in history:
            if event.transition_succeeded and eligible(event):
                self._history[transition_scope(event)].append(event)
        self._attempts = {}
        self._seen = {}
        self.decisions = {}

    def ingest(self, attempts):
        groups, added = _group_new_attempts(attempts, self._seen)
        for scope, new in groups.items():
            pairs = self._attempts.setdefault(scope, [])
            pairs.extend(new)
            self.decisions[scope] = _infer_group(pairs, self._history.get(scope, ()), self._minimum_pairs)
        self._seen.update(added)
        return self.decisions, len(groups)


def _infer_group(pairs, history, minimum_pairs):
    positives = [labels(pair.success.observed_states_before) for pair in pairs]
    negatives = [labels(pair.blocked.observed_states_before) for pair in pairs]
    references = tuple(sorted({event.id for p in pairs for event in (p.success, p.blocked)}))
    if not independent_pairs(pairs, minimum_pairs):
        return Correction("insufficient", observations=references)
    invalidated = tuple(sorted(event.id for event in history
                               if any(labels(event.preconditions) <= states for states in negatives)))
    if not invalidated:
        return Correction("no_contradiction", observations=references)
    old = {labels(event.preconditions) for event in history}
    if len(old) != 1:
        return Correction("ambiguous", excluded=invalidated, observations=references)
    prior, = old
    shared = frozenset.intersection(*positives, *negatives)
    stable = prior & shared
    if len(prior - stable) != 1:
        return Correction("ambiguous", excluded=invalidated, observations=references)
    hypotheses = tuple(sorted(frozenset.intersection(*positives) - frozenset.union(*negatives)))
    if len(hypotheses) != 1:
        status = "ambiguous" if hypotheses else "conflict"
        return Correction(status, hypotheses, invalidated, observations=references)
    predicate, = hypotheses
    replacements = tuple(replace(
        pair.success, preconditions=sorted(stable | {predicate}),
    ) for pair in pairs)
    return Correction("resolved", hypotheses, invalidated, replacements, references)


def independent_pairs(pairs, minimum_pairs):
    episodes = {pair.success.episode_id for pair in pairs}
    actors = {normalize_label(pair.success.actor) for pair in pairs}
    targets = {normalize_label(pair.success.target or "") for pair in pairs}
    return min(len(episodes), len(actors), len(targets)) >= minimum_pairs
