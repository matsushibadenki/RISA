from __future__ import annotations

from risa.core.models import Event
from risa.core.state import RisaState
from risa.engine.graph_builder import normalize_label
from risa.engine.role_induction import event_readout_target_roles
from risa.engine.restore_readouts import RestoreReadout


def rebuild_prediction_indexes(
    state: RisaState, *, ordered_events: list[Event] | None = None,
    readouts: dict[int, RestoreReadout] | None = None,
) -> None:
    """Rebuild deterministic prediction read models from immutable Events."""
    state.actor_action_effect_counts.clear()
    state.action_effect_counts.clear()
    state.actor_action_context_effect_counts.clear()
    state.action_context_effect_counts.clear()
    state.actor_action_target_context_effect_counts.clear()
    state.action_target_context_effect_counts.clear()
    state.action_target_role_context_effect_counts.clear()
    state.activation_index.clear()
    # Temporary membership sets only for large buckets; discarded after rebuild.
    activation_membership: dict[str, set[str]] = {}

    if ordered_events is None:
        ordered_events = sorted(state.events_by_id.values(), key=lambda item: (item.timestamp, item.id))
    for event in ordered_events:
        if readouts is None:
            actor = normalize_label(event.actor)
            action = normalize_label(event.action)
            target = normalize_label(event.target or "")
            context = (
                "|".join(sorted(normalize_label(tag) for tag in event.context_tags))
                or "__no_context__"
            )
            effects = sorted({normalize_label(effect) for effect in event.observed_effects})
            if not effects:
                continue
            roles = event_readout_target_roles(event, state.target_role_readout_hops)
        else:
            action, actor, target, _, context, effects, roles = readouts[id(event)]
            if not effects:
                continue
        activation_keys = (
            f"actor_action:{actor}:{action}",
            f"actor:{actor}",
            f"action:{action}",
            f"context:{context}",
        )
        actor_target_key = _target_key(actor, action, target, context) if target else ""
        action_target_key = _target_key("*", action, target, context) if target else ""
        role_keys = [_target_key("role", action, role, context) for role in roles]
        for effect in effects:
            _increment_nested(state.actor_action_effect_counts, (actor, action), effect)
            _increment_nested(state.action_effect_counts, (action,), effect)
            _increment_nested(
                state.actor_action_context_effect_counts,
                (actor, action, context),
                effect,
            )
            _increment_nested(
                state.action_context_effect_counts,
                (action, context),
                effect,
            )
            if target:
                _increment_nested(
                    state.actor_action_target_context_effect_counts,
                    (actor_target_key,),
                    effect,
                )
                _increment_nested(
                    state.action_target_context_effect_counts,
                    (action_target_key,),
                    effect,
                )
            for role_key in role_keys:
                _increment_nested(
                    state.action_target_role_context_effect_counts,
                    (role_key,),
                    effect,
                )
            for key in activation_keys:
                values = state.activation_index.setdefault(key, [])
                if len(values) < 16:
                    if effect not in values:
                        values.append(effect)
                    continue
                membership = activation_membership.get(key)
                if membership is None:
                    membership = set(values)
                    activation_membership[key] = membership
                if effect not in membership:
                    values.append(effect)
                    membership.add(effect)


def _increment_nested(
    index: dict,
    path: tuple[str, ...],
    effect: str,
) -> None:
    bucket = index
    for key in path:
        bucket = bucket.setdefault(key, {})
    bucket[effect] = bucket.get(effect, 0) + 1


def _target_key(actor: str, action: str, target: str, context: str) -> str:
    return "\x1f".join((actor, action, target, context))
