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
