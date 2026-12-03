"""Chronological replay over independent connected components of resource bindings."""

from dataclasses import dataclass
from sys import getsizeof

from risa.engine.ordered_transitions import EntityTransitionState, OrderedTransitionReplay, TransitionRecord
from risa.engine.transitions import apply_primitive_transition


@dataclass(frozen=True)
class SharedResourceState:
    entities: tuple[tuple[str, EntityTransitionState], ...]
    pools: tuple[tuple[str, float], ...]


class SharedResourceReplay(OrderedTransitionReplay):
    """Track fixed entity-to-pool bindings and entity-local effects.

    A pool is a numeric variable shared by its bound entities; an unbound
    variable remains local. Bindings and rules are fixed for a replay scope.
    Each connected component is a conservative dependency boundary.
    """

    def __init__(self, world, *, bindings, pools, initial_states=(), initial_variables=(),
                 checkpoint_budget_bytes=0):
        super().__init__(world, initial_states=initial_states, initial_variables=initial_variables,
                         checkpoint_budget_bytes=checkpoint_budget_bytes)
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
        for record in records:
            self.replayed_events += 1
            entity = record.entity
            previous = entities.get(entity, self._initial)
            if entity not in evidence:
                evidence[entity] = list(previous.evidence)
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
            evidence[entity].append((record.event_id, record.revision, outcome is not None))
        for entity, trail in evidence.items():
            previous = entities.get(entity, self._initial)
            bindings = self._bindings[entity]
            entities[entity] = EntityTransitionState(previous.states,
                tuple((name, value) for name, value in previous.variables if name not in bindings), tuple(trail))
        return SharedResourceState(tuple(sorted(entities.items())), tuple(sorted(pools.items())))

    def _checkpoint_size(self, scope, result):
        size = 256 + getsizeof(result) + getsizeof(result.entities) + getsizeof(result.pools)
        entity_size = super()._checkpoint_size
        size += sum(entity_size(entity, state) for entity, state in result.entities)
        return size + sum(getsizeof(item) + sum(map(getsizeof, item)) for item in result.pools)

    def to_dict(self):
        return dict(super().to_dict(), bindings={e: bind.copy() for e, bind in self._bindings.items()},
                    pools=self._pools.copy())

    @classmethod
    def from_dict(cls, world, payload, *, checkpoint_budget_bytes=0):
        replay = cls(world, bindings=payload['bindings'], pools=payload['pools'],
                     initial_states=payload['initial_states'], initial_variables=payload['initial_variables'],
                     checkpoint_budget_bytes=checkpoint_budget_bytes)
        for record in payload['records']:
            replay.submit(TransitionRecord(**record))
        return replay
