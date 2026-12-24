"""Pure verification of a Primitive against an independently observed transition."""

import json
from collections.abc import Iterable
from dataclasses import asdict, dataclass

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


def publish_validation_observation(state, source: str, observation_id: str, revision: int,
                                   case: PrimitiveValidationCase) -> tuple[str, ...]:
    """Publish a complete observation and invalidate panels pinned to its previous revision."""
    from risa.engine.learner import refresh_primitive_adoption

    if not source or not observation_id or type(revision) is not int or revision < 1:
        raise ValueError("validation observations require a source, ID and positive integer revision")
    key = _observation_key(source, observation_id)
    previous = state.primitive_validation_observations.get(key)
    if previous is not None and revision < previous["revision"]:
        return ()
    # Store an isolated JSON representation so delivery and restore compare identically.
    record = {"revision": revision, "case": json.loads(json.dumps(asdict(case), allow_nan=False))}
    if previous is not None and revision == previous["revision"]:
        if previous != record:
            raise ValueError("conflicting content for the same observation revision")
        return ()
    state.primitive_validation_observations[key] = record
    if previous is None:
        return ()
    invalidated = []
    for primitive in state.structural_primitives.values():
        if key in primitive.validation_observation_revisions:
            primitive.validation_observation_revisions.clear()
            refresh_primitive_adoption(primitive)
            invalidated.append(primitive.id)
    return tuple(sorted(invalidated))


def validate_primitive_observations(state, primitive_id: str,
                                    references: Iterable[tuple[str, str, int]]) -> bool:
    """Install one fully verified, explicitly revision-pinned positive/negative panel."""
    from risa.engine.learner import refresh_primitive_adoption

    primitive = state.structural_primitives[primitive_id]
    pins = primitive_observation_pins(state, primitive, references)
    if pins is None:
        return False
    primitive.validation_observation_revisions = pins
    refresh_primitive_adoption(primitive)
    return True


def primitive_observation_pins(state, primitive, references: Iterable[tuple[str, str, int]]) -> dict[str, int] | None:
    """Return the proof of a complete independent panel without changing the learner."""
    if primitive.superseded_by or len(primitive.evidence_event_ids) < 2:
        return None
    supports = [state.events_by_id.get(event_id) for event_id in primitive.evidence_event_ids]
    if any(event is None for event in supports):
        return None
    training_sources = {event.source for event in supports}
    pins = {}
    outcomes = set()
    for source, observation_id, revision in references:
        key = _observation_key(source, observation_id)
        record = state.primitive_validation_observations.get(key)
        if (source in training_sources or type(revision) is not int
                or record is None or record["revision"] != revision):
            return None
        payload = dict(record["case"])
        expected = payload["expected"]
        payload["expected"] = TransitionApplication(**expected) if expected is not None else None
        case = PrimitiveValidationCase(**payload)
        if (f'process:{normalize_label(case.action)}' not in primitive.input_conditions
                or not verify_primitive_transition(state, primitive, case)):
            return None
        pins[key] = revision
        outcomes.add(expected is not None)
    return pins if outcomes == {False, True} else None


def invalidate_stale_primitive_validations(state) -> None:
    """Fail closed when a loaded panel refers to unavailable observations or support."""
    from risa.engine.learner import refresh_primitive_adoption

    observations = state.primitive_validation_observations
    for primitive in state.structural_primitives.values():
        pins = primitive.validation_observation_revisions
        if pins and (len(primitive.evidence_event_ids) < 2
                     or not primitive.evidence_event_ids <= state.events_by_id.keys()
                     or any(observations.get(key, {}).get("revision") != revision
                            for key, revision in pins.items())):
            pins.clear()
            refresh_primitive_adoption(primitive)


def _observation_key(source: str, observation_id: str) -> str:
    return json.dumps([source, observation_id], ensure_ascii=False, separators=(",", ":"))
