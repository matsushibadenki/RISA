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
