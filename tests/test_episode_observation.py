from risa.core.models import CompositionResult
from risa.core.state import RisaState
from risa.engine import episode_observation
from risa.engine.episode_observation import (
    EpisodeCompositionQuery, EpisodeObservationSearch, IntermediateObservation,
)


def test_episode_search_invalidates_only_corrected_evidence(monkeypatch):
    observed = IntermediateObservation(('staged', 'ticket_a'))
    missing = IntermediateObservation(('staged',), complete=False)
    query = EpisodeCompositionQuery('bridge', 'done_a', 'a', 'b', ('operator',), ('remote',))
    calls = []

    def planner(_state, _action, effect, **kwargs):
        states = kwargs['start_states']
        calls.append(states)
        return CompositionResult(effect, primitive_ids=['supported'] if 'ticket_a' in states else [])

    monkeypatch.setattr(episode_observation, 'compose_to_effect', planner)
    search = EpisodeObservationSearch(RisaState())
    search.replace('left', observed)
    search.replace('right', observed)
    search.query('left', query).result.primitive_ids.clear()
    assert search.query('left', query).result.primitive_ids == ['supported']
    search.query('right', query)
    search.replace('left', missing)
    assert search.query('left', query).needs_observation
    assert search.query('right', query).result.primitive_ids == ['supported']
    assert len(calls) == 3

    search.replace('left', observed)
    assert search.query('left', query).result.primitive_ids == ['supported']
    search.clear()
    assert search.query('right', query).result.primitive_ids == ['supported']
    assert len(calls) == 5


def test_rule_scope_includes_failed_search_and_support_edits(monkeypatch):
    from risa.core.models import Event, StructuralPrimitive

    state = RisaState()
    rule = StructuralPrimitive(id='go', relation_type='transition', role_signature='go',
                               input_conditions={'process:go'}, output_states={'done'},
                               evidence_event_ids={'e'}, adopted=True)
    state.structural_primitives[rule.id] = rule
    state.events_by_id['e'] = Event(id='e', timestamp=1, actor='a', target='b', action='go',
                                    actor_roles=['operator'], target_roles=['wrong'])
    query = EpisodeCompositionQuery('go', 'done', 'a', 'b', ('operator',), ('remote',))
    unrelated = EpisodeCompositionQuery('wait', 'done', 'a', 'b', ('operator',), ('remote',))
    compose = episode_observation.compose_to_effect
    calls = []

    def counted(*args, **kwargs):
        calls.append(args[1])
        return compose(*args, **kwargs)

    monkeypatch.setattr(episode_observation, 'compose_to_effect', counted)
    search = EpisodeObservationSearch(state, enable_candidate_concepts=False,
                                      track_rule_dependencies=True)
    search.replace('obs', IntermediateObservation(()))
    assert not search.query('obs', query).result.primitive_ids
    search.query('obs', unrelated)
    state.events_by_id['e'].target_roles = ['remote']
    search.invalidate_rules((), changed_support_ids=['e'])
    assert search.query('obs', query).result.primitive_ids == ['go']
    search.query('obs', unrelated)
    assert calls == ['go', 'wait', 'go']
