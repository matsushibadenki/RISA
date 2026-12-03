"""Compose against versioned intermediate observations within a fixed world."""

from collections.abc import Iterable
from copy import deepcopy
from dataclasses import dataclass

from risa.core.models import CompositionResult, StructuralPrimitive
from risa.core.state import RisaState
from risa.engine.composer import compose_to_effect


@dataclass(frozen=True)
class IntermediateObservation:
    states: tuple[str, ...]
    complete: bool = True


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


class EpisodeObservationSearch:
    """Reuse complete planner results for intermediate observations.

    Replace observations through this session. Call clear() after changing the
    learned world, or use invalidate_rules() for fully described ordinary rule edits.
    The bounded cache is disposable and is deliberately excluded from snapshots.
    """

    def __init__(self, state: RisaState, *, max_entries: int = 1024,
                 enable_candidate_concepts: bool = True, track_rule_dependencies: bool = False):
        if max_entries < 0:
            raise ValueError('max_entries must be nonnegative')
        self._state = state
        self._max_entries = max_entries
        self._enable_candidates = enable_candidate_concepts
        self._track_dependencies = track_rule_dependencies and not enable_candidate_concepts
        self._observations: dict[str, IntermediateObservation] = {}
        self._cache: dict[str, dict[EpisodeCompositionQuery, tuple[CompositionResult, set[str] | None]]] = {}
        self._size = 0

    def replace(self, observation_id: str, observation: IntermediateObservation) -> None:
        if self._observations.get(observation_id) == observation:
            return
        self._size -= len(self._cache.pop(observation_id, ()))
        self._observations[observation_id] = observation

    def clear(self) -> None:
        self._cache.clear()
        self._size = 0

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
        for observation_id, bucket in list(self._cache.items()):
            for query, (_, actions) in list(bucket.items()):
                if actions is not None and not affected.isdisjoint(actions):
                    del bucket[query]
                    self._size -= 1
            if not bucket:
                del self._cache[observation_id]

    def query(self, observation_id: str, query: EpisodeCompositionQuery) -> EpisodeCompositionAnswer:
        observation = self._observations[observation_id]
        bucket = self._cache.get(observation_id)
        cached = bucket.get(query) if bucket is not None else None
        if cached is not None:
            result = deepcopy(cached[0])
        else:
            searched_actions = set() if self._track_dependencies else None
            result = compose_to_effect(self._state, query.start_action, query.target_effect,
                actor=query.actor, target=query.target, actor_roles=list(query.actor_roles),
                target_roles=list(query.target_roles), start_states=list(observation.states),
                start_variables=dict(query.variables), max_steps=query.max_steps,
                enable_candidate_concepts=self._enable_candidates, _searched_actions=searched_actions)
            if self._size < self._max_entries:
                self._cache.setdefault(observation_id, {})[query] = (deepcopy(result), searched_actions)
                self._size += 1
        return EpisodeCompositionAnswer(result, observation_id, observation,
                                        not observation.complete and not bool(result.primitive_ids))
