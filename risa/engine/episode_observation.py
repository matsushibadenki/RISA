"""Compose against versioned intermediate observations within a fixed world."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable
from copy import deepcopy
from dataclasses import dataclass
from sys import getsizeof

from risa.core.models import CompositionResult, StructuralPrimitive
from risa.core.state import RisaState
from risa.engine.composer import compose_to_effect


@dataclass(frozen=True)
class IntermediateObservation:
    states: tuple[str, ...]
    complete: bool = True
    revision: int | None = None

    def __post_init__(self) -> None:
        if self.revision is not None and (type(self.revision) is not int or self.revision < 0):
            raise ValueError('observation revision must be a nonnegative integer or None')

    def to_dict(self) -> dict:
        payload = dict(states=list(self.states), complete=self.complete)
        if self.revision is not None:
            payload['revision'] = self.revision
        return payload

    @classmethod
    def from_dict(cls, payload: dict) -> IntermediateObservation:
        return cls(tuple(payload['states']), payload.get('complete', True), payload.get('revision'))


@dataclass(frozen=True)
class EpisodeCompositionQuery:
    start_action: str
    target_effect: str
    actor: str
    target: str
    actor_roles: tuple[str, ...]
    target_roles: tuple[str, ...]
    variables: tuple[tuple[str, float], ...] = ()
    max_steps: int = 3


@dataclass
class EpisodeCompositionAnswer:
    result: CompositionResult
    observation_id: str
    observation: IntermediateObservation
    needs_observation: bool


def _retention_charge(value):
    """Conservative accounting for payloads, charging shared values per entry."""
    size = getsizeof(value)
    if isinstance(value, dict):
        return size + sum(_retention_charge(key) + _retention_charge(item) for key, item in value.items())
    if isinstance(value, (list, tuple, set)):
        return size + sum(map(_retention_charge, value))
    if isinstance(value, (EpisodeCompositionQuery, CompositionResult)):
        return size + _retention_charge(vars(value))
    return size


class EpisodeObservationSearch:
    """Reuse complete planner results for intermediate observations.

    Replace observations through this session. Call clear() after changing the
    learned world, or use invalidate_rules() for fully described ordinary rule edits.
    The bounded cache is disposable and is deliberately excluded from snapshots.
    With replacement enabled, replacement_min_uses applies only when admission
    needs to evict a retained result; admission into free space still uses two.
    """

    def __init__(self, state: RisaState, *, max_entries: int = 1024,
                 enable_candidate_concepts: bool = True, track_rule_dependencies: bool = False,
                 cache_budget_bytes: int | None = None, defer_admission: bool = False,
                 replace_on_reuse: bool = False, replacement_min_uses: int = 2):
        if max_entries < 0:
            raise ValueError('max_entries must be nonnegative')
        if cache_budget_bytes is not None and (type(cache_budget_bytes) is not int or cache_budget_bytes < 0):
            raise ValueError('cache_budget_bytes must be a nonnegative integer or None')
        if defer_admission and cache_budget_bytes is None:
            raise ValueError('deferred admission requires a byte budget')
        if replace_on_reuse and not defer_admission:
            raise ValueError('replacement requires deferred admission')
        if type(replacement_min_uses) is not int or replacement_min_uses < 2:
            raise ValueError('replacement_min_uses must be an integer of at least two')
        if replacement_min_uses > 2 and not replace_on_reuse:
            raise ValueError('a replacement guard requires replacement')
        self._replacement_min_uses = replacement_min_uses
        self._recency: OrderedDict[tuple[str, EpisodeCompositionQuery], None] | None = (
            OrderedDict() if replace_on_reuse else None
        )
        self._budget = cache_budget_bytes
        self._defer_admission = defer_admission
        self._pending: OrderedDict[tuple[str, EpisodeCompositionQuery | int], tuple[int, int]] = OrderedDict()
        self._pending_bytes = 0
        self._result_bytes = 0
        self._state = state
        self._max_entries = max_entries
        self._enable_candidates = enable_candidate_concepts
        self._track_dependencies = track_rule_dependencies and not enable_candidate_concepts
        self._observations: dict[str, IntermediateObservation] = {}
        self._cache: dict[str, dict[EpisodeCompositionQuery, tuple[CompositionResult, set[str] | None, int]]] = {}
        self._size = 0

    def replace(self, observation_id: str, observation: IntermediateObservation) -> None:
        previous = self._observations.get(observation_id)
        if previous == observation:
            return
        if previous is not None and previous.revision is not None:
            if observation.revision is None or observation.revision < previous.revision:
                raise ValueError(f'stale observation revision for {observation_id}')
            if observation.revision == previous.revision:
                raise ValueError(f'conflicting observation at revision {observation.revision} for {observation_id}')
        evicted = self._cache.pop(observation_id, {})
        self._size -= len(evicted)
        self._result_bytes -= sum(entry[2] for entry in evicted.values())
        if self._recency is not None:
            for query in evicted:
                del self._recency[observation_id, query]
        for key in list(self._pending):
            if key[0] == observation_id:
                self._pending_bytes -= self._pending.pop(key)[0]
        self._observations[observation_id] = observation

    def clear(self) -> None:
        self._cache.clear()
        self._size = 0
        self._result_bytes = 0
        self._pending.clear()
        self._pending_bytes = 0
        if self._recency is not None:
            self._recency.clear()

    @property
    def cache_accounting(self) -> tuple[int, int, int, int]:
        """Return result/marker counts and their estimated retained bytes."""
        return self._size, len(self._pending), self._result_bytes, self._pending_bytes

    def _admit(self, observation_id, query, result, searched_actions):
        if not self._max_entries or (self._recency is None and self._size >= self._max_entries):
            return
        key = (observation_id, query)
        marker = None
        if self._defer_admission:
            # Fingerprints only decide admission. Result hits still require
            # equality of the complete query and the exact observation ID.
            marker = (observation_id, hash(query)) if self._recency is not None else key
            previous = self._pending.pop(marker, None)
            if previous is None:
                self._remember(marker)
                return
            marker_charge, uses = previous
            self._pending_bytes -= marker_charge
        charge = 0
        if self._budget is not None:
            charge = 512 + _retention_charge((key, result, searched_actions))
            if self._recency is not None:
                charge += 256  # Recency key and ordered-map overhead.
                limit = self._budget - self._budget // 8
                if charge > limit:
                    return
                needs_eviction = self._size >= self._max_entries or self._result_bytes + charge > limit
                if needs_eviction and uses + 1 < self._replacement_min_uses:
                    self._pending[marker] = (marker_charge, uses + 1)
                    self._pending_bytes += marker_charge
                    return
                self._make_room(charge, limit)
            elif self._result_bytes + self._pending_bytes + charge > self._budget:
                return
        self._cache.setdefault(observation_id, {})[query] = (deepcopy(result), searched_actions, charge)
        self._size += 1
        self._result_bytes += charge
        if self._recency is not None:
            self._recency[key] = None

    def _make_room(self, charge, limit):
        while self._size >= self._max_entries or self._result_bytes + charge > limit:
            victim, _ = self._recency.popitem(last=False)
            self._remove_result(*victim)

    def _remove_result(self, observation_id, query):
        bucket = self._cache[observation_id]
        self._result_bytes -= bucket.pop(query)[2]
        self._size -= 1
        if not bucket:
            del self._cache[observation_id]

    def _remember(self, key):
        charge = 256 + _retention_charge(key)
        reserve = self._budget // (8 if self._recency is not None else 4)
        limit = min(reserve, self._budget - self._result_bytes)
        if charge > limit:
            return
        while self._pending_bytes + charge > limit:
            _, (old_charge, _) = self._pending.popitem(last=False)
            self._pending_bytes -= old_charge
        self._pending[key] = (charge, 1)
        self._pending_bytes += charge

    def invalidate_rules(self, changed_primitives: Iterable[StructuralPrimitive], *,
                         changed_support_ids: Iterable[str] = ()) -> None:
        """Invalidate after ordinary Primitive edits and/or witness Event edits.

        Supply pre- and post-edit Primitives for changes to action membership.
        Use clear() for training, graph, candidate, or global transition changes.
        """
        if not self._track_dependencies:
            self.clear()
            return
        support_ids = set(changed_support_ids)
        affected = {condition.removeprefix('process:')
                    for primitive in changed_primitives
                    for condition in primitive.input_conditions
                    if condition.startswith('process:')}
        if support_ids:
            affected.update(condition.removeprefix('process:')
                            for primitive in self._state.structural_primitives.values()
                            if not support_ids.isdisjoint(primitive.evidence_event_ids)
                            for condition in primitive.input_conditions
                            if condition.startswith('process:'))
        if not affected:
            return
        self._pending.clear()
        self._pending_bytes = 0
        for observation_id, bucket in list(self._cache.items()):
            for query, (_, actions, charge) in list(bucket.items()):
                if actions is not None and not affected.isdisjoint(actions):
                    del bucket[query]
                    self._size -= 1
                    self._result_bytes -= charge
                    if self._recency is not None:
                        del self._recency[observation_id, query]
            if not bucket:
                del self._cache[observation_id]

    def query(self, observation_id: str, query: EpisodeCompositionQuery) -> EpisodeCompositionAnswer:
        observation = self._observations[observation_id]
        bucket = self._cache.get(observation_id)
        cached = bucket.get(query) if bucket is not None else None
        if cached is not None:
            if self._recency is not None:
                self._recency.move_to_end((observation_id, query))
            result = deepcopy(cached[0])
        else:
            can_admit = self._max_entries and (self._recency is not None or self._size < self._max_entries)
            searched_actions = set() if self._track_dependencies and can_admit else None
            result = compose_to_effect(self._state, query.start_action, query.target_effect,
                actor=query.actor, target=query.target, actor_roles=list(query.actor_roles),
                target_roles=list(query.target_roles), start_states=list(observation.states),
                start_variables=dict(query.variables), max_steps=query.max_steps,
                enable_candidate_concepts=self._enable_candidates, _searched_actions=searched_actions)
            self._admit(observation_id, query, result, searched_actions)
        return EpisodeCompositionAnswer(result, observation_id, observation,
                                        not observation.complete and not bool(result.primitive_ids))
