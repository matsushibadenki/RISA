from risa.core.models import Event, StructuralPrimitive
from risa.core.state import RisaState
from risa.engine.primitive_validation import PrimitiveValidationCase, verify_primitive_transition


def test_missing_support_cannot_validate_a_negative_probe():
    state = RisaState()
    cell = PrimitiveValidationCase('new', 'target', ('operator',), ('device',),
                                   (), (), None, 'prepare')
    primitive = StructuralPrimitive('p', 'transition', 'joint', evidence_event_ids={'missing'})
    assert not verify_primitive_transition(state, primitive, cell)
    state.events_by_id['missing'] = Event('missing', 0, 'actor', 'finish')
    assert verify_primitive_transition(state, primitive, cell)


def test_versioned_panels_invalidate_only_readers_and_survive_restore():
    from dataclasses import replace

    import pytest

    from risa.core.models import TransitionApplication
    from risa.engine.primitive_validation import publish_validation_observation, validate_primitive_observations

    state = RisaState()
    for key in ("e1", "e2"):
        state.events_by_id[key] = Event(key, 0, key, "prepare", source="training")
    for key in ("a", "b", "unrelated"):
        state.structural_primitives[key] = StructuralPrimitive(
            key, "transition", "joint", input_conditions={"process:prepare"},
            input_state_conditions={"state:token"}, output_states={"ready"},
            evidence_event_ids={"e1", "e2"}, validation_score=0.38,
        )
    positive = PrimitiveValidationCase("new", "device", (), (), ("token",), (),
                                       TransitionApplication(["ready"], [], ["ready", "token"]), "prepare")
    negative = replace(positive, states=(), expected=None)
    for source, key, case in (("panel", "pos", positive), ("other", "pos", positive),
                              ("panel", "neg", negative), ("training", "pos", positive)):
        assert publish_validation_observation(state, source, key, 1, case) == ()
    for key, source in (("a", "panel"), ("b", "panel"), ("unrelated", "other")):
        assert validate_primitive_observations(state, key, [(source, "pos", 1), ("panel", "neg", 1)])
        assert state.structural_primitives[key].adopted
    assert not validate_primitive_observations(state, "a", [("training", "pos", 1), ("panel", "neg", 1)])
    assert not validate_primitive_observations(state, "a", [("panel", "pos", 1)])

    restored = RisaState.from_dict(state.to_dict())
    assert publish_validation_observation(restored, "panel", "pos", 1, positive) == ()
    with pytest.raises(ValueError, match="conflicting content"):
        publish_validation_observation(restored, "panel", "pos", 1, negative)
    assert restored.to_dict() == state.to_dict()
    assert publish_validation_observation(restored, "panel", "pos", 2, negative) == ("a", "b")
    assert publish_validation_observation(restored, "panel", "pos", 1, positive) == ()
    assert not validate_primitive_observations(restored, "a", [("panel", "pos", 1), ("panel", "neg", 1)])
    assert not restored.structural_primitives["a"].adopted
    assert not restored.structural_primitives["b"].adopted
    assert restored.structural_primitives["unrelated"].adopted
    assert all(p.replay_score == 0.5 for p in restored.structural_primitives.values())
    assert RisaState.from_dict(restored.to_dict()).to_dict() == restored.to_dict()

    damaged = restored.to_dict()
    damaged["primitive_validation_observations"] = {}
    assert not RisaState.from_dict(damaged).structural_primitives["unrelated"].adopted
