"""Replay entity-local transitions with bounded, disposable checkpoints."""

from bisect import insort
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
from sys import getsizeof

from risa.core.state import RisaState
from risa.engine.transitions import apply_primitive_transition


@dataclass(frozen=True)
class TransitionRecord:
    event_id: str
    entity: str
    position: int
    rule_id: str
    revision: int = 0

    def __post_init__(self):
        if type(self.position) is not int or type(self.revision) is not int or self.revision < 0:
            raise ValueError('position and nonnegative revision must be integers')


@dataclass(frozen=True)
class EntityTransitionState:
    states: tuple[str, ...]
    variables: tuple[tuple[str, float], ...]
    # The authoritative log supplies the exact rule and entity for each ID.
    evidence: tuple[tuple[str, int, bool], ...] = ()
    _evidence_charge: int | None = field(default=None, compare=False, repr=False)


class OrderedTransitionReplay:
    """Track independent entity-local rules from a fixed learned world.

    Position is causal order, independent of delivery order. Event ID breaks
    position ties and revision orders corrections to that event. Rule changes,
    cross-entity effects and shared resources require a new replay scope.
    Only the authoritative log is serialized; checkpoints can be discarded.
    """

    def __init__(self, world: RisaState, *, initial_states=(), initial_variables=(),
                 checkpoint_budget_bytes: int = 0):
        if type(checkpoint_budget_bytes) is not int or checkpoint_budget_bytes < 0:
            raise ValueError('checkpoint budget must be a nonnegative integer')
        self._world = world
        self._initial = EntityTransitionState(tuple(initial_states), tuple(sorted(dict(initial_variables).items())))
        self._budget = checkpoint_budget_bytes
        self._records: dict[str, TransitionRecord] = {}
        self._by_entity: dict[str, list[tuple[int, str]]] = {}
        self._checkpoints: OrderedDict[str, tuple[EntityTransitionState, int]] = OrderedDict()
        self.checkpoint_bytes = 0
        self.replayed_events = 0

    def _scope(self, entity: str) -> str:
        return entity

    def _initial_for(self, scope: str):
        return self._initial

    def _invalidate_prefixes(self, record, previous):
        pass

    def submit(self, record: TransitionRecord) -> bool:
        previous = self._records.get(record.event_id)
        if previous is not None:
            if record.revision < previous.revision or record == previous:
                return False
            if record.revision == previous.revision:
                raise ValueError(f'conflicting revision for {record.event_id}')
        if record.rule_id not in self._world.structural_primitives:
            raise ValueError(f'unknown transition rule {record.rule_id}')
        scope = self._scope(record.entity)
        self._invalidate_prefixes(record, previous)
        key = record.position, record.event_id
        if previous is not None:
            old_scope = self._scope(previous.entity)
            old_keys = self._by_entity[old_scope]
            old_keys.remove((previous.position, previous.event_id))
            if not old_keys:
                del self._by_entity[old_scope]
            self._discard(old_scope)
        keys = self._by_entity.setdefault(scope, [])
        at_end = not keys or keys[-1] < key
        checkpoint = self._discard(scope)
        insort(keys, key)
        self._records[record.event_id] = record
        if at_end and checkpoint is not None:
            self._retain(scope, self._apply(checkpoint, (record,)))
        return True

    def entity_state(self, entity: str) -> EntityTransitionState:
        return self._entity_state(entity, evict=True)

    def _entity_state(self, entity: str, *, evict: bool) -> EntityTransitionState:
        checkpoint = self._checkpoints.get(entity)
        if checkpoint is not None:
            if evict:
                self._checkpoints.move_to_end(entity)
            return checkpoint[0]
        keys = self._by_entity.get(entity)
        initial = self._initial_for(entity)
        if not keys:
            return initial
        result = self._replay(entity, initial, keys)
        self._retain(entity, result, evict=evict)
        return result

    def _replay(self, scope, initial, keys):
        return self._apply(initial, (self._records[eid] for _, eid in keys))

    def states(self) -> dict[str, EntityTransitionState]:
        # A wide audit should not displace all previously useful checkpoints.
        return {entity: self._entity_state(entity, evict=False) for entity in sorted(self._by_entity)}

    def _apply(self, base, records):
        states, variables = base.states, dict(base.variables)
        evidence = list(base.evidence)
        for record in records:
            self.replayed_events += 1
            outcome = apply_primitive_transition(self._world, self._world.structural_primitives[record.rule_id],
                                                 states, variables)
            if outcome is not None:
                states, variables = outcome.resulting_states, outcome.resulting_variables
            evidence.append((record.event_id, record.revision, outcome is not None))
        return EntityTransitionState(tuple(states), tuple(sorted(variables.items())), tuple(evidence))

    def _discard(self, entity):
        item = self._checkpoints.pop(entity, None)
        if item is None:
            return None
        result, size = item
        self.checkpoint_bytes -= size
        return result

    def _checkpoint_size(self, entity, result, *, include_proof=True):
        # Charge the full proof rows and shared immutable values conservatively.
        size = 256 + getsizeof(entity) + getsizeof(result)
        size += getsizeof(result.evidence if include_proof else ())
        if include_proof:
            if result._evidence_charge is None:
                size += sum(getsizeof(row) + sum(map(getsizeof, row)) for row in result.evidence)
            else:
                size += result._evidence_charge
        for items in (result.states, result.variables):
            size += getsizeof(items)
            for item in items:
                size += getsizeof(item)
                if isinstance(item, tuple):
                    size += sum(map(getsizeof, item))
        return size

    def _retain(self, entity, result, *, evict=False):
        if not self._budget:
            return
        size = self._checkpoint_size(entity, result)
        if size > self._budget or (not evict and self.checkpoint_bytes + size > self._budget):
            return
        while self.checkpoint_bytes + size > self._budget:
            self._discard(next(iter(self._checkpoints)))
        self._checkpoints[entity] = result, size
        self.checkpoint_bytes += size

    def to_dict(self) -> dict:
        return dict(initial_states=list(self._initial.states), initial_variables=dict(self._initial.variables),
                    records=[asdict(item) for item in sorted(self._records.values(), key=lambda r: r.event_id)])

    @classmethod
    def from_dict(cls, world: RisaState, payload: dict, *, checkpoint_budget_bytes: int = 0):
        replay = cls(world, initial_states=payload['initial_states'],
                     initial_variables=payload['initial_variables'], checkpoint_budget_bytes=checkpoint_budget_bytes)
        for record in payload['records']:
            replay.submit(TransitionRecord(**record))
        return replay
