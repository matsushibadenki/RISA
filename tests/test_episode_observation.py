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


def test_deferred_admission_counts_markers_and_resets_on_edit(monkeypatch):
    calls = []

    def planner(_state, _action, effect, **kwargs):
        calls.append(kwargs['start_states'])
        return CompositionResult(effect, primitive_ids=['supported'])

    monkeypatch.setattr(episode_observation, 'compose_to_effect', planner)
    query = EpisodeCompositionQuery('go', 'done', 'a', 'b', ('operator',), ('remote',))
    search = EpisodeObservationSearch(RisaState(), cache_budget_bytes=8192, defer_admission=True)
    search.replace('obs', IntermediateObservation(('first',)))
    search.query('obs', query)
    assert search.cache_accounting[:2] == (0, 1)
    search.replace('obs', IntermediateObservation(('corrected',)))
    assert search.cache_accounting == (0, 0, 0, 0)
    search.query('obs', query)
    search.query('obs', query)
    results, markers, result_bytes, marker_bytes = search.cache_accounting
    assert (results, markers, marker_bytes) == (1, 0, 0)
    assert 0 < result_bytes <= 8192
    search.query('obs', query)
    assert calls == [['first'], ['corrected'], ['corrected']]
    search.clear()
    assert search.cache_accounting == (0, 0, 0, 0)


def test_byte_budget_includes_waiting_markers_and_result_payload(monkeypatch):
    def planner(_state, _action, effect, **kwargs):
        return CompositionResult(effect, explanation='x' * 8192)

    monkeypatch.setattr(episode_observation, 'compose_to_effect', planner)
    search = EpisodeObservationSearch(RisaState(), cache_budget_bytes=8192, defer_admission=True)
    queries = [EpisodeCompositionQuery(f'go-{i}', 'done', 'a', 'b', (), ()) for i in range(8)]
    search.replace('obs', IntermediateObservation(()))
    for query in queries:
        search.query('obs', query)
        results, markers, result_bytes, marker_bytes = search.cache_accounting
        assert results == result_bytes == 0
        assert markers <= 2
        assert marker_bytes <= 2048
    search.query('obs', queries[-1])
    assert search.cache_accounting[0] == 0


def test_replacement_requires_reuse_and_evicts_least_recent_result(monkeypatch):
    calls = []

    def planner(_state, action, effect, **_):
        calls.append(action)
        return CompositionResult(effect, primitive_ids=[action])

    monkeypatch.setattr(episode_observation, 'compose_to_effect', planner)
    search = EpisodeObservationSearch(RisaState(), max_entries=2, cache_budget_bytes=16384,
                                      defer_admission=True, replace_on_reuse=True)
    search.replace('obs', IntermediateObservation(()))
    old, recent, new = [EpisodeCompositionQuery(action, 'done', 'a', 'b', (), ())
                        for action in ('old', 'recent', 'new')]
    for query in (old, old, recent, recent, old, new):
        search.query('obs', query)
    assert calls == ['old', 'old', 'recent', 'recent', 'new']
    assert search.cache_accounting[:2] == (2, 1)
    search.query('obs', new)
    search.query('obs', old)
    search.query('obs', recent)
    assert calls == ['old', 'old', 'recent', 'recent', 'new', 'new', 'recent']
    _, _, results, markers = search.cache_accounting
    assert results + markers <= 16384
    search.replace('obs', IntermediateObservation(('corrected',)))
    assert search.cache_accounting == (0, 0, 0, 0)
    search.query('obs', new)
    search.query('obs', new)
    search.clear()
    assert search.cache_accounting == (0, 0, 0, 0)


def test_oversized_replacement_preserves_existing_result(monkeypatch):
    calls = []

    def planner(_state, action, effect, **_):
        calls.append(action)
        return CompositionResult(effect, explanation='x' * 20000 if action == 'large' else '')

    monkeypatch.setattr(episode_observation, 'compose_to_effect', planner)
    search = EpisodeObservationSearch(RisaState(), cache_budget_bytes=12288, defer_admission=True,
                                      replace_on_reuse=True)
    search.replace('obs', IntermediateObservation(()))
    small, large = [EpisodeCompositionQuery(action, 'done', 'a', 'b', (), ())
                    for action in ('small', 'large')]
    for query in (small, small, large, large, small):
        search.query('obs', query)
    assert calls == ['small', 'small', 'large', 'large']
    assert search.cache_accounting[0] == 1


def test_marker_collision_cannot_return_another_query_result(monkeypatch):
    def planner(_state, action, effect, **_):
        return CompositionResult(effect, primitive_ids=[action])

    monkeypatch.setattr(EpisodeCompositionQuery, '__hash__', lambda _: 7)
    monkeypatch.setattr(episode_observation, 'compose_to_effect', planner)
    search = EpisodeObservationSearch(RisaState(), cache_budget_bytes=16384, defer_admission=True,
                                      replace_on_reuse=True)
    search.replace('obs', IntermediateObservation(()))
    first, second = [EpisodeCompositionQuery(action, 'done', 'a', 'b', (), ())
                     for action in ('first', 'second')]
    for query in (first, second, first, second, first):
        assert search.query('obs', query).result.primitive_ids == [query.start_action]


def test_replacement_guard_keeps_incumbent_until_four_observed_uses(monkeypatch):
    calls = []

    def planner(_state, action, effect, **_):
        calls.append(action)
        return CompositionResult(effect, primitive_ids=[action])

    monkeypatch.setattr(episode_observation, 'compose_to_effect', planner)
    search = EpisodeObservationSearch(RisaState(), max_entries=1, cache_budget_bytes=16384,
                                      defer_admission=True, replace_on_reuse=True, replacement_min_uses=4)
    search.replace('obs', IntermediateObservation(()))
    incumbent, fresh = [EpisodeCompositionQuery(action, 'done', 'a', 'b', (), ())
                        for action in ('old', 'fresh')]
    for query in (incumbent, incumbent, fresh, fresh, fresh, incumbent):
        search.query('obs', query)
    assert calls == ['old', 'old', 'fresh', 'fresh', 'fresh']
    search.query('obs', fresh)
    search.query('obs', fresh)
    assert calls[-1] == 'fresh'
    assert len(calls) == 6
    search.query('obs', incumbent)
    assert calls[-1] == 'old'
    assert sum(search.cache_accounting[2:]) <= 16384


def test_versioned_observation_rejects_delayed_and_conflicting_updates_after_reload(tmp_path):
    import pytest

    from experiments.observation_correction_evaluation import snapshot
    from risa.core.models import StructuralPrimitive

    state = RisaState()
    rule = StructuralPrimitive(id='finish', relation_type='transition', role_signature='finish',
                               input_conditions={'process:finish'}, input_state_conditions={'state:ticket_b'},
                               output_states={'done'}, adopted=True)
    state.structural_primitives[rule.id] = rule
    query = EpisodeCompositionQuery('finish', 'done', 'a', 'b', (), ())
    previous = IntermediateObservation(('ticket_a',), revision=1)
    corrected = IntermediateObservation(('ticket_b',), revision=2)
    search = EpisodeObservationSearch(state, enable_candidate_concepts=False)
    search.replace('episode', previous)
    assert not search.query('episode', query).result.primitive_ids
    search.replace('episode', corrected)
    expected = search.query('episode', query)
    assert expected.result.primitive_ids == ['finish']
    assert expected.observation.revision == 2

    restored_state, restored_observations, _ = snapshot(tmp_path, {'episode': corrected}, state, {})
    restored = EpisodeObservationSearch(restored_state, enable_candidate_concepts=False)
    restored.replace('episode', restored_observations['episode'])
    for session in (search, restored):
        session.replace('episode', corrected)
        with pytest.raises(ValueError, match='stale'):
            session.replace('episode', previous)
        with pytest.raises(ValueError, match='stale'):
            session.replace('episode', IntermediateObservation(('ticket_a',)))
        with pytest.raises(ValueError, match='conflicting'):
            session.replace('episode', IntermediateObservation(('ticket_a',), revision=2))
        assert session.query('episode', query) == expected
    assert IntermediateObservation.from_dict({'states': ['ticket_a'], 'complete': True}) == (
        IntermediateObservation(('ticket_a',))
    )
