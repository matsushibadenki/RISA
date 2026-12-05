"""Chronological replay over independent connected components of resource bindings."""

from bisect import bisect_right
from collections import OrderedDict
from dataclasses import dataclass, replace
from sys import getsizeof

from risa.engine.ordered_transitions import EntityTransitionState, OrderedTransitionReplay, TransitionRecord
from risa.engine.transitions import apply_primitive_transition


@dataclass(frozen=True)
class SharedResourceState:
    entities: tuple[tuple[str, EntityTransitionState], ...]
    pools: tuple[tuple[str, float], ...]


@dataclass(frozen=True)
class _CompactPrefix:
    state: SharedResourceState
    decisions: tuple[tuple[str, bytes], ...]


class SharedResourceReplay(OrderedTransitionReplay):
    """Track fixed entity-to-pool bindings and entity-local effects.

    A pool is a numeric variable shared by its bound entities; an unbound
    variable remains local. Bindings and rules are fixed for a replay scope.
    Each connected component is a conservative dependency boundary.
    """

    _incremental_charge = True

    def __init__(self, world, *, bindings, pools, initial_states=(), initial_variables=(),
                 checkpoint_budget_bytes=0, prefix_budget_bytes=0, prefix_stride=16,
                 compact_prefix_evidence=False):
        super().__init__(world, initial_states=initial_states, initial_variables=initial_variables,
                         checkpoint_budget_bytes=checkpoint_budget_bytes)
        if type(prefix_budget_bytes) is not int or prefix_budget_bytes < 0:
            raise ValueError('prefix budget must be a nonnegative integer')
        if type(prefix_stride) is not int or prefix_stride < 1:
            raise ValueError('prefix stride must be a positive integer')
        self._prefix_budget = prefix_budget_bytes
        self._rejected_prefixes = {}
        self._prefix_stride = prefix_stride
        self._compact_prefix_evidence = compact_prefix_evidence
        self._prefixes = OrderedDict()
        self.prefix_bytes = 0
        self._bindings = {entity: dict(values) for entity, values in bindings.items()}
        self._pools = dict(pools)
        pool_users = {}
        pool_names = {}
        parent = {entity: entity for entity in bindings}

        def root(entity):
            while entity != parent[entity]:
                parent[entity] = parent[parent[entity]]
                entity = parent[entity]
            return entity

        for entity, variables in self._bindings.items():
            for name, pool in variables.items():
                if pool not in self._pools or name not in world.state_variable_specs:
                    raise ValueError(f'unknown resource binding {entity}/{name}/{pool}')
                if pool_names.setdefault(pool, name) != name:
                    raise ValueError(f'inconsistent variable name for pool {pool}')
                previous = pool_users.setdefault(pool, entity)
                parent[root(entity)] = root(previous)
        self._scopes = {entity: root(entity) for entity in bindings}
        self._components = {}
        for entity, scope in self._scopes.items():
            self._components.setdefault(scope, []).append(entity)
        self._scope_pools = {scope: sorted({pool for e in members for pool in self._bindings[e].values()})
                             for scope, members in self._components.items()}

    def _scope(self, entity):
        if entity not in self._scopes:
            raise ValueError(f'unknown entity {entity}')
        return self._scopes[entity]

    def _initial_for(self, scope):
        return SharedResourceState((), tuple((pool, self._pools[pool]) for pool in self._scope_pools[scope]))

    def _invalidate_prefixes(self, record, previous):
        if not self._prefixes and not self._rejected_prefixes:
            return
        scope = self._scope(record.entity)
        key = (record.position, record.event_id)
        keys = self._by_entity.get(scope)
        if previous is None and keys and key > keys[-1]:
            return
        affected = {scope: key}
        if previous is not None:
            scope, key = self._scope(previous.entity), (previous.position, previous.event_id)
            affected[scope] = min(key, affected.get(scope, key))
        for scope, key in affected.items():
            rejected = self._rejected_prefixes.get(scope)
            if rejected is not None and rejected >= key:
                del self._rejected_prefixes[scope]
        for scope, key in list(self._prefixes):
            if scope in affected and key >= affected[scope]:
                _, size = self._prefixes.pop((scope, key))
                self.prefix_bytes -= size

    def _remember_prefix(self, scope, key, state):
        if (scope, key) in self._prefixes or self._rejected_prefixes.get(scope) == key:
            return
        if self._compact_prefix_evidence:
            # Charge the compact layout before encoding. The authoritative
            # log already owns the Event IDs, entities and revisions.
            decision_overhead = getsizeof((None, None)) + getsizeof(b'')
            size = self._checkpoint_size(scope, state, include_proof=False) + 256
            size += getsizeof(state.entities) + sum(
                decision_overhead + len(snapshot.evidence) for _, snapshot in state.entities)
        else:
            size = self._checkpoint_size(scope, state) + 256
        if size > self._prefix_budget:
            self._rejected_prefixes[scope] = key
            return
        if self._compact_prefix_evidence:
            decisions = tuple((entity, bytes(row[2] for row in snapshot.evidence))
                              for entity, snapshot in state.entities)
            without_proof = replace(state, entities=tuple(
                (entity, replace(snapshot, evidence=())) for entity, snapshot in state.entities))
            state = _CompactPrefix(without_proof, decisions)
        while self.prefix_bytes + size > self._prefix_budget:
            _, (_, charge) = self._prefixes.popitem(last=False)
            self.prefix_bytes -= charge
        self._prefixes[scope, key] = state, size
        self.prefix_bytes += size

    def _retain(self, scope, result, *, evict=False):
        keys = self._by_entity[scope]
        if self._prefix_budget and len(keys) % self._prefix_stride == 0:
            self._remember_prefix(scope, keys[-1], result)
        super()._retain(scope, result, evict=evict)

    def _replay(self, scope, initial, keys):
        if not self._prefix_budget:
            return super()._replay(scope, initial, keys)
        latest = max((key for component, key in self._prefixes if component == scope), default=None)
        start = 0
        if latest is not None:
            initial = self._prefixes[scope, latest][0]
            start = bisect_right(keys, latest)
            if isinstance(initial, _CompactPrefix):
                initial = self._expand_prefix(initial, keys, start)
        boundary = len(keys) // self._prefix_stride * self._prefix_stride
        if (start < boundary < len(keys)
                and self._rejected_prefixes.get(scope) != keys[boundary - 1]):
            initial = super()._replay(scope, initial, keys[start:boundary])
            self._remember_prefix(scope, keys[boundary - 1], initial)
            start = boundary
        return super()._replay(scope, initial, keys[start:])

    def _expand_prefix(self, prefix, keys, stop):
        # Corrections at or before the boundary discard this checkpoint,
        # so the authoritative log supplies the same IDs and revisions.
        expected = {entity: iter(values) for entity, values in prefix.decisions}
        evidence = {entity: [] for entity in expected}
        for i in range(stop):
            record = self._records[keys[i][1]]
            evidence[record.entity].append((record.event_id, record.revision, bool(next(expected[record.entity]))))
        return replace(prefix.state, entities=tuple(
            (entity, replace(state, evidence=tuple(evidence[entity]))) for entity, state in prefix.state.entities))

    def entity_state(self, entity):
        scope = self._scope(entity)
        result = self._entity_state(scope, evict=True)
        initial = EntityTransitionState(self._initial.states, tuple(
            (name, value) for name, value in self._initial.variables if name not in self._bindings[entity]))
        return dict(result.entities).get(entity, initial)

    def states(self) -> SharedResourceState:
        entities, pools = {}, dict(self._pools)
        for result in super().states().values():
            entities.update(result.entities)
            pools.update(result.pools)
        return SharedResourceState(tuple(sorted(entities.items())), tuple(sorted(pools.items())))

    def _apply(self, base, records):
        pools, entities, evidence = dict(base.pools), dict(base.entities), {}
        charges = {}
        track_charge = self._incremental_charge and (self._budget or self._prefix_budget)
        for record in records:
            self.replayed_events += 1
            entity = record.entity
            previous = entities.get(entity, self._initial)
            if entity not in evidence:
                evidence[entity] = list(previous.evidence)
                charges[entity] = previous._evidence_charge or 0
            bindings = self._bindings[entity]
            variables = dict(previous.variables)
            variables.update((name, pools[pool]) for name, pool in bindings.items())
            outcome = apply_primitive_transition(self._world, self._world.structural_primitives[record.rule_id],
                                                 previous.states, variables)
            if outcome is not None:
                for name, pool in bindings.items():
                    pools[pool] = outcome.resulting_variables.pop(name)
                entities[entity] = EntityTransitionState(
                    tuple(outcome.resulting_states), tuple(sorted(outcome.resulting_variables.items())))
            row = (record.event_id, record.revision, outcome is not None)
            evidence[entity].append(row)
            if track_charge:
                charges[entity] += getsizeof(row) + sum(map(getsizeof, row))
        for entity, trail in evidence.items():
            previous = entities.get(entity, self._initial)
            bindings = self._bindings[entity]
            entities[entity] = EntityTransitionState(previous.states,
                tuple((name, value) for name, value in previous.variables if name not in bindings), tuple(trail), charges[entity] if track_charge else None)
        return SharedResourceState(tuple(sorted(entities.items())), tuple(sorted(pools.items())))

    def _checkpoint_size(self, scope, result, *, include_proof=True):
        size = 256 + getsizeof(result) + getsizeof(result.entities) + getsizeof(result.pools)
        entity_size = super()._checkpoint_size
        size += sum(entity_size(entity, state, include_proof=include_proof) for entity, state in result.entities)
        return size + sum(getsizeof(item) + sum(map(getsizeof, item)) for item in result.pools)

    def to_dict(self):
        return dict(super().to_dict(), bindings={e: bind.copy() for e, bind in self._bindings.items()},
                    pools=self._pools.copy())

    @classmethod
    def from_dict(cls, world, payload, *, checkpoint_budget_bytes=0, prefix_budget_bytes=0, prefix_stride=16,
                 compact_prefix_evidence=False):
        replay = cls(world, bindings=payload['bindings'], pools=payload['pools'],
                     initial_states=payload['initial_states'], initial_variables=payload['initial_variables'],
                     checkpoint_budget_bytes=checkpoint_budget_bytes, prefix_budget_bytes=prefix_budget_bytes,
                     prefix_stride=prefix_stride, compact_prefix_evidence=compact_prefix_evidence)
        for record in payload['records']:
            OrderedTransitionReplay.submit(replay, TransitionRecord(**record))
        return replay
