"""Pure verification of a Primitive against an independently observed transition."""

from dataclasses import dataclass

from risa.core.models import TransitionApplication
from risa.engine.composer import _context_compatible, _primitive_actor_binding_matches, _primitive_target_role_matches
from risa.engine.graph_builder import normalize_label
from risa.engine.transitions import apply_primitive_transition


@dataclass(frozen=True)
class PrimitiveValidationCase:
    actor: str
    target: str
    actor_roles: tuple[str, ...]
    target_roles: tuple[str, ...]
    states: tuple[str, ...]
    variables: tuple[tuple[str, float], ...]
    expected: TransitionApplication | None
    action: str
    context_tags: tuple[str, ...] = ()


def verify_primitive_transition(state, primitive, case: PrimitiveValidationCase) -> bool:
    """Compare the fully observed outcome, or explicit inapplicability."""
    if not primitive.evidence_event_ids or not primitive.evidence_event_ids <= state.events_by_id.keys():
        return False
    matches = (
        f'process:{normalize_label(case.action)}' in primitive.input_conditions
        and _context_compatible(primitive.context_tags, {normalize_label(tag) for tag in case.context_tags})
        and _primitive_actor_binding_matches(
            state, primitive, case.actor_roles, case.actor, case.target, case.target_roles
        )
        and _primitive_target_role_matches(state, primitive, case.target_roles)
    )
    actual = apply_primitive_transition(state, primitive, case.states, dict(case.variables)) if matches else None
    return actual == case.expected
