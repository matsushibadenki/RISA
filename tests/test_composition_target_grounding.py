from dataclasses import replace

from experiments.structural_growth_evaluation import training_episode, heldout_cases
from risa.core.state import RisaState
from risa.engine.runtime import TrainingOptions, train_events
from risa.engine.composer import compose_to_effect, forecast_next_effects


def test_grounded_composition_rejects_unknown_and_reversed_relations_in_both_modes():
    state = train_events(RisaState(), [e for i in range(8) for e in training_episode(13, i)],
                         TrainingOptions(replay_max_events=12))
    for case in heldout_cases(13, 'independent-test', 24):
        q = case['query']
        for enabled in (False, True):
            result = compose_to_effect(state, 'charge', 'online', start_states=case['states'],
                start_variables={'energy': case['energy']}, max_steps=2, actor=q.actor, target=q.target,
                entity_bindings=q.entity_bindings, entity_relations=q.entity_relations,
                enable_candidate_concepts=enabled)
            assert bool(result.primitive_ids) == case['online'], case['kind']
        # The one-step readout shares the same grounding contract.
        forecasts = forecast_next_effects(state, 'charge', current_states=['connected'],
            current_variables={'energy': 2}, target=q.target,
            entity_bindings=q.entity_bindings, entity_relations=q.entity_relations)
        assert bool(forecasts) == (case['kind'] not in ('unsupported_relation', 'reverse_relation'))
    # Abstract planning without a target remains available.
    assert compose_to_effect(state, 'charge', 'online', start_states=['connected'],
                             start_variables={'energy': 2}, max_steps=2).primitive_ids


def test_target_scan_stops_at_match_and_keeps_untyped_fallback(monkeypatch):
    from risa.core.models import Event, StructuralPrimitive
    from risa.engine import composer

    state = RisaState()
    primitive = StructuralPrimitive(id='target-scan', relation_type='transition', role_signature='target')
    untyped = Event(id='untyped', timestamp=1, action='go', actor='operator')
    typed = Event(id='typed', timestamp=2, action='go', actor='operator',
                  target='device', target_roles=['Powered'])

    def events_then_extra(*_):
        yield untyped
        yield typed
        raise AssertionError('target scan should stop at a matching role')

    monkeypatch.setattr(composer, '_grounding_events', events_then_extra)
    assert composer._primitive_target_role_matches(state, primitive, ['powered'])

    monkeypatch.setattr(composer, '_grounding_events', lambda *_: iter([untyped, typed]))
    assert not composer._primitive_target_role_matches(state, primitive, ['unknown'])
    assert not composer._primitive_target_role_matches(state, primitive, [])
    monkeypatch.setattr(composer, '_grounding_events', lambda *_: iter([untyped]))
    assert composer._primitive_target_role_matches(state, primitive, [])
