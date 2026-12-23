from __future__ import annotations

from collections import defaultdict
from copy import copy
from dataclasses import replace
import hashlib
import json
from typing import Callable

from risa.core.models import Event, UnnamedConceptCandidate
from risa.core.state import RisaState
from risa.engine.graph_builder import normalize_label
from risa.engine.restore_readouts import RestoreReadout
from risa.engine.role_induction import (
    effective_event_actor_roles,
    effective_event_entity_role_bindings,
    effective_event_target_roles,
    induced_target_role_hierarchy,
    is_induced_role,
    MAX_ROLE_REFINEMENTS_PER_BASE,
)

OBSERVED_TRANSITION_CHAIN = "observed_transition_chain"


def discover_unnamed_candidates(
    state: RisaState, *, enable_specialization: bool = True, enable_merge: bool = True,
    frozen_context_conditions: dict[str, tuple[tuple[str, ...], ...]] | None = None,
    reactivate_validated_orphaned_ancestors: bool = False,
    retain_validated_on_consistent_extension: bool = False,
    extension_validator: Callable[
        [RisaState, UnnamedConceptCandidate, UnnamedConceptCandidate], bool
    ] | None = None,
    readouts: dict[int, RestoreReadout] | None = None,
) -> dict[str, UnnamedConceptCandidate]:
    """Propose cross-target schemas from primary Event evidence only."""
    if not state.enable_candidate_discovery:
        state.unnamed_concept_candidates.clear()
        state.candidate_inference_index.clear()
        return state.unnamed_concept_candidates
    previous_candidates = state.unnamed_concept_candidates
    groups: dict[tuple[str, str, tuple[str, ...]], list[Event]] = defaultdict(list)
    all_by_action_role: dict[tuple[str, str], list[Event]] = defaultdict(list)
    eligible_events = [
        event
        for event in state.events_by_id.values()
        if event.transition_succeeded
        and event.target
        and event.observed_effects
        and not event.source.startswith(("derived:", "replay:"))
    ]
    event_roles, induced_role_metadata = _single_transition_role_assignments(
        eligible_events, context_conditioned=state.context_conditioned_role_refinement,
        readouts=readouts,
    )

    def effects(event):
        return (readouts[id(event)].effects if readouts is not None
                else _normalized_tuple(event.observed_effects))

    def target(event):
        return (readouts[id(event)].target if readouts is not None
                else normalize_label(event.target or ""))

    for event in eligible_events:
        action = readouts[id(event)].action if readouts is not None else normalize_label(event.action)
        outcome = effects(event)
        for role in event_roles.get(event.id, []):
            groups[(action, role, outcome)].append(event)
            all_by_action_role[(action, role)].append(event)

    candidates: dict[str, UnnamedConceptCandidate] = {}
    for (action, role, outcome), events in sorted(groups.items()):
        targets = {target(event) for event in events}
        sources = {event.source for event in events}
        episodes = {event.episode_id for event in events}
        if len(targets) < 2 or len(sources) < 2 or len(episodes) < 2:
            continue
        signature = f"{action}|target_role:{role}|{'+'.join(outcome)}"
        candidate_id = f"candidate:{hashlib.sha256(signature.encode()).hexdigest()[:16]}"
        counterexamples = [
            event
            for event in all_by_action_role[(action, role)]
            if effects(event) != outcome
        ]
        concrete_length = sum(
            len(action)
            + len(target(event))
            + len(role)
            + sum(len(effect) for effect in outcome)
            for event in events
        )
        schema_length = (
            len(action)
            + len(role)
            + sum(len(effect) for effect in outcome)
            + sum(len(target) for target in targets)
        )
        structural_schema: dict[str, object] = {
            "action": action,
            "target_role": role,
            "effects": list(outcome),
        }
        if is_induced_role(role):
            structural_schema.update(
                induced_role_metadata.get(
                    role,
                    {
                        "target_role_origin": "induced_structure",
                        "target_role_signature": [],
                        "target_role_depth": 1,
                    },
                )
            )
        candidate = UnnamedConceptCandidate(
            id=candidate_id,
            structural_schema=structural_schema,
            typed_role_variables={"target": role},
            supporting_event_ids=sorted(event.id for event in events),
            counterexample_event_ids=sorted(event.id for event in counterexamples),
            source_diversity=len(sources),
            episode_diversity=len(episodes),
            actor_diversity=len({readouts[id(event)].actor if readouts is not None
                                 else normalize_label(event.actor) for event in events}),
            target_diversity=len(targets),
            context_diversity=len(
                {readouts[id(event)].context_tags if readouts is not None
                 else tuple(sorted(normalize_label(tag) for tag in event.context_tags))
                 for event in events}
            ),
            description_length_delta=concrete_length - schema_length,
            reconstruction_gain=round(len(events) / (len(events) + len(counterexamples)), 6),
            exception_cost=len(counterexamples),
        )
        _restore_unchanged_evaluation(candidate, previous_candidates.get(candidate_id))
        candidates[candidate_id] = candidate

    candidates.update(_discover_temporal_sequence_candidates(state, previous_candidates))
    candidates.update(_discover_relational_sequence_candidates(state, previous_candidates))
    if state.enable_long_candidate_discovery:
        from risa.engine.long_candidate_discovery import discover_long_candidates

        candidates.update(discover_long_candidates(state, previous_candidates))
    state.unnamed_concept_candidates = candidates
    from risa.engine.candidate_lifecycle import propose_context_derivations

    propose_context_derivations(
        state,
        enable_specialization=enable_specialization,
        enable_merge=enable_merge,
        frozen_context_conditions=frozen_context_conditions,
    )
    if retain_validated_on_consistent_extension:
        if extension_validator is None:
            raise ValueError("candidate validation inheritance requires an extension validator")
        _retain_validated_consistent_extensions(
            state, previous_candidates, extension_validator
        )
    for candidate in sorted(
        (
            item
            for item in previous_candidates.values()
            if item.derivation_generation > 0
        ),
        key=lambda item: (item.derivation_generation, item.id),
    ):
        if candidate.id in candidates:
            _restore_unchanged_evaluation(candidates[candidate.id], candidate)
            continue
        if all(
            parent_id in candidates
            and candidate.parent_evidence_digests.get(parent_id)
            == _candidate_lineage_fingerprint(candidates[parent_id])
            for parent_id in candidate.parent_candidate_ids
        ):
            candidates[candidate.id] = candidate
    state.unnamed_concept_candidates = candidates
    if reactivate_validated_orphaned_ancestors:
        _reactivate_validated_orphaned_ancestors(state, previous_candidates)
    rebuild_candidate_inference_index(state)
    return candidates


def _reactivate_validated_orphaned_ancestors(
    state: RisaState,
    previous_candidates: dict[str, UnnamedConceptCandidate],
) -> list[str]:
    """Wake unchanged validated ancestors only after their replacement expires.

    This does not validate new evidence or transfer adoption across candidate IDs.
    Manual dormancy without a previously adopted replacement remains untouched.
    """
    keys = ("action", "target_role", "effects")

    def ancestors(candidate, pool):
        pending, visited = list(candidate.parent_candidate_ids), set()
        while pending:
            item = pending.pop()
            if item in visited:
                continue
            visited.add(item)
            parent = pool.get(item)
            if parent is not None:
                pending.extend(parent.parent_candidate_ids)
        return visited

    def same_transition(a, b):
        return all(a.structural_schema.get(key) == b.structural_schema.get(key) for key in keys)

    previous_replaced = set()
    for child in previous_candidates.values():
        if child.lifecycle_status != "adopted" or not child.final_evaluation_event_ids:
            continue
        for item in ancestors(child, previous_candidates):
            parent = previous_candidates.get(item)
            if parent is not None and same_transition(child, parent):
                previous_replaced.add(item)

    current = state.unnamed_concept_candidates
    still_replaced = set()
    for child in current.values():
        if child.lifecycle_status != "adopted" or child.dormant:
            continue
        for item in ancestors(child, current):
            parent = current.get(item)
            if parent is not None and same_transition(child, parent):
                still_replaced.add(item)

    reactivated = []
    for item in sorted(previous_replaced - still_replaced):
        parent, old = current.get(item), previous_candidates.get(item)
        if (parent is None or old is None or not old.dormant or not parent.dormant
                or old.lifecycle_status != "adopted" or parent.lifecycle_status != "adopted"
                or not parent.final_evaluation_event_ids
                or parent.structural_schema != old.structural_schema
                or parent.typed_role_variables != old.typed_role_variables
                or parent.supporting_event_ids != old.supporting_event_ids
                or parent.counterexample_event_ids != old.counterexample_event_ids
                or parent.final_evaluation_event_ids != old.final_evaluation_event_ids
                or parent.development_evaluation_event_ids != old.development_evaluation_event_ids
                or parent.parent_candidate_ids != old.parent_candidate_ids
                or not _matching_parent_semantics(old, previous_candidates, parent, current)):
            continue
        if not old.development_evaluation_event_ids:
            continue
        parent.dormant = False
        reactivated.append(item)
    return reactivated


def _retain_validated_consistent_extensions(
    state: RisaState,
    previous_candidates: dict[str, UnnamedConceptCandidate],
    extension_validator: Callable[
        [RisaState, UnnamedConceptCandidate, UnnamedConceptCandidate], bool
    ],
) -> None:
    """Experimentally carry final validation after independent revalidation.

    This never carries adoption over a new in-scope counterexample, changed
    schema/roles, or overlapping held-out evidence. Normal training leaves it off.
    """
    current = state.unnamed_concept_candidates
    old_adopted = [
        candidate for candidate in previous_candidates.values()
        if candidate.derivation_generation > 0
        and candidate.lifecycle_status == "adopted"
        and candidate.final_evaluation_event_ids
    ]
    for candidate in sorted(current.values(), key=lambda item: item.id):
        if candidate.derivation_generation == 0 or candidate.lifecycle_status != "proposed":
            continue
        possible = [
            old for old in old_adopted
            if old.id != candidate.id
            and old.derivation_type == candidate.derivation_type
            and old.structural_schema == candidate.structural_schema
            and old.typed_role_variables == candidate.typed_role_variables
            and set(old.supporting_event_ids).issubset(candidate.supporting_event_ids)
            and old.counterexample_event_ids == candidate.counterexample_event_ids
            and _matching_parent_semantics(
                old, previous_candidates, candidate, current
            )
        ]
        if not possible:
            continue
        previous = max(
            possible, key=lambda item: (len(item.supporting_event_ids), item.id)
        )
        protected = _candidate_protected_evidence(state, candidate.id)
        if protected.intersection(previous.evaluation_event_ids):
            continue
        if not extension_validator(state, previous, candidate):
            continue
        _copy_candidate_evaluation(candidate, previous)


def _matching_parent_semantics(
    old: UnnamedConceptCandidate,
    old_pool: dict[str, UnnamedConceptCandidate],
    new: UnnamedConceptCandidate,
    new_pool: dict[str, UnnamedConceptCandidate],
) -> bool:
    def descriptions(
        candidate: UnnamedConceptCandidate,
        pool: dict[str, UnnamedConceptCandidate],
    ) -> list[str] | None:
        parents = [pool.get(parent_id) for parent_id in candidate.parent_candidate_ids]
        if any(parent is None for parent in parents):
            return None
        return sorted(
            json.dumps(
                {
                    "schema": parent.structural_schema,
                    "roles": parent.typed_role_variables,
                    "derivation_type": parent.derivation_type,
                },
                sort_keys=True,
            )
            for parent in parents
            if parent is not None
        )

    return descriptions(old, old_pool) == descriptions(new, new_pool)


def _single_transition_role_assignments(
    events: list[Event], *, context_conditioned: bool = False,
    readouts: dict[int, RestoreReadout] | None = None,
) -> tuple[dict[str, list[str]], dict[str, dict[str, object]]]:
    """Refine induced roles on global or opt-in within-context collisions.

    Context variation still produces counterexamples in candidate discovery;
    this only prevents resolved contextual variation from erasing role evidence.
    """
    records: dict[
        str,
        tuple[
            str,
            tuple[str, ...],
            list[str],
            list[tuple[str, tuple[str, ...]]],
        ],
    ] = {}
    contexts: dict[str, tuple[str, ...]] = {}
    base_outcomes: dict[tuple[str, str, tuple[str, ...]], set[tuple[str, ...]]] = defaultdict(set)
    for event in events:
        readout = readouts[id(event)] if readouts is not None else None
        action = readout.action if readout is not None else normalize_label(event.action)
        outcome = readout.effects if readout is not None else _normalized_tuple(event.observed_effects)
        supplied = sorted(
            {normalize_label(role) for role in event.target_roles if normalize_label(role)}
        )
        hierarchy = [] if supplied else induced_target_role_hierarchy(event)
        records[event.id] = (action, outcome, supplied, hierarchy)
        context = ()
        if context_conditioned:
            context = (tuple(dict.fromkeys(readout.context_tags)) if readout is not None
                       else _normalized_tuple(event.context_tags))
        contexts[event.id] = context
        if hierarchy:
            base_outcomes[(action, hierarchy[0][0], context)].add(outcome)

    collision_sets: dict[tuple[str, str], set[tuple[str, ...]]] = defaultdict(set)
    for (action, role, _), outcomes in base_outcomes.items():
        if len(outcomes) > 1:
            collision_sets[(action, role)].update(outcomes)
    collided = {key: sorted(outcomes) for key, outcomes in collision_sets.items()}
    refined_outcomes: dict[tuple[str, str], dict[tuple[str, ...], set[tuple[str, ...]]]] = defaultdict(lambda: defaultdict(set))
    refined_support: dict[tuple[str, str, str], int] = defaultdict(int)
    for event_id, (action, outcome, supplied, hierarchy) in records.items():
        if supplied or len(hierarchy) < 2:
            continue
        base_role = hierarchy[0][0]
        if (action, base_role) in collided:
            refined_outcomes[(action, hierarchy[1][0])][contexts[event_id]].add(outcome)
            refined_support[(action, base_role, hierarchy[1][0])] += 1

    allowed_refinements: set[tuple[str, str, str]] = set()
    for action, base_role in collided:
        ranked = sorted(
            (
                (support, refined_role)
                for (candidate_action, candidate_base, refined_role), support
                in refined_support.items()
                if candidate_action == action
                and candidate_base == base_role
                and all(len(outcomes) == 1
                        for outcomes in refined_outcomes[(action, refined_role)].values())
            ),
            key=lambda item: (-item[0], item[1]),
        )
        allowed_refinements.update(
            (action, base_role, refined_role)
            for _, refined_role in ranked[:MAX_ROLE_REFINEMENTS_PER_BASE]
        )

    assignments: dict[str, list[str]] = {}
    metadata: dict[str, dict[str, object]] = {}
    for event_id, (action, outcome, supplied, hierarchy) in records.items():
        if supplied:
            assignments[event_id] = supplied
            continue
        if not hierarchy:
            assignments[event_id] = []
            continue
        base_role, base_signature = hierarchy[0]
        collision_outcomes = collided.get((action, base_role))
        if not collision_outcomes:
            assignments[event_id] = [base_role]
            metadata[base_role] = {
                "target_role_origin": "induced_structure",
                "target_role_signature": list(base_signature),
                "target_role_depth": 1,
                **({"target_role_context_conditioned": True} if context_conditioned else {}),
            }
            continue
        if len(hierarchy) < 2:
            assignments[event_id] = []
            continue
        refined_role, refined_signature = hierarchy[1]
        if (action, base_role, refined_role) not in allowed_refinements:
            assignments[event_id] = []
            continue
        assignments[event_id] = [refined_role]
        metadata[refined_role] = {
            "target_role_origin": "induced_structure",
            "target_role_signature": list(refined_signature),
            "target_role_depth": 2,
            **({"target_role_context_conditioned": True} if context_conditioned else {}),
            "target_role_parent": base_role,
            "target_role_collision_outcomes": [
                list(colliding_outcome) for colliding_outcome in collision_outcomes
            ],
        }
    return assignments, metadata


def rebuild_candidate_inference_index(state: RisaState) -> None:
    """Rebuild the derived index; source Events and persisted graph stay unchanged."""
    state.candidate_inference_index.clear()
    for candidate in state.unnamed_concept_candidates.values():
        if candidate.lifecycle_status != "adopted" or candidate.dormant:
            continue
        kind = str(candidate.structural_schema.get("kind", "single_transition"))
        if kind in {"temporal_sequence", "relational_sequence"}:
            steps = candidate.structural_schema.get("steps", [])
            goal_effects = candidate.structural_schema.get("goal_effects", [])
            role = normalize_label(
                str(candidate.structural_schema.get("target_role", ""))
            )
            actor_role = normalize_label(
                str(candidate.structural_schema.get("actor_role", ""))
            )
            if not isinstance(steps, list) or not steps:
                continue
            first_step = steps[0]
            if not isinstance(first_step, dict):
                continue
            start_action = normalize_label(str(first_step.get("action", "")))
            indexed_goal_effects = goal_effects if isinstance(goal_effects, list) else []
            for goal_effect in indexed_goal_effects:
                goal = normalize_label(str(goal_effect))
                if start_action and goal and role:
                    role_key = (
                        f"plan_start:{start_action}:goal:{goal}:target_role:{role}"
                    )
                    if actor_role:
                        role_key += f":actor_role:{actor_role}"
                    _add_candidate_index(
                        state,
                        role_key,
                        candidate.id,
                    )
                    _add_candidate_index(
                        state,
                        f"plan_start:{start_action}:goal:{goal}",
                        candidate.id,
                    )
                elif start_action and goal:
                    _add_candidate_index(
                        state,
                        f"plan_start:{start_action}:goal:{goal}",
                        candidate.id,
                    )
            continue
        action = normalize_label(str(candidate.structural_schema.get("action", "")))
        role = normalize_label(str(candidate.structural_schema.get("target_role", "")))
        if not action or not role:
            continue
        key = f"action:{action}:target_role:{role}"
        _add_candidate_index(state, key, candidate.id)


def candidate_evaluation_view(state: RisaState, candidate_id: str) -> RisaState:
    """Temporarily enable a candidate in a view for read-only composition.

    The view shares training evidence and derived rules. Only the candidate
    registry, the trial candidate and its inference index are replaced. Use
    the source state for recording evaluations or any other mutations.
    """
    candidate = replace(state.unnamed_concept_candidates[candidate_id], lifecycle_status="adopted")
    view = copy(state)
    view.unnamed_concept_candidates = {
        **state.unnamed_concept_candidates, candidate_id: candidate,
    }
    view.candidate_inference_index = {}
    rebuild_candidate_inference_index(view)
    return view


def matching_adopted_candidates(
    state: RisaState,
    action: str,
    target_roles: list[str] | set[str] | tuple[str, ...],
    context_tags: list[str] | set[str] | tuple[str, ...] = (),
) -> list[UnnamedConceptCandidate]:
    candidate_ids: set[str] = set()
    normalized_action = normalize_label(action)
    for role in target_roles:
        key = f"action:{normalized_action}:target_role:{normalize_label(role)}"
        candidate_ids.update(state.candidate_inference_index.get(key, []))
    return [
        state.unnamed_concept_candidates[candidate_id]
        for candidate_id in sorted(candidate_ids)
        if candidate_id in state.unnamed_concept_candidates
        and state.unnamed_concept_candidates[candidate_id].lifecycle_status == "adopted"
        and not state.unnamed_concept_candidates[candidate_id].dormant
        and _candidate_context_matches(
            state.unnamed_concept_candidates[candidate_id], context_tags
        )
    ]


def _candidate_context_matches(
    candidate: UnnamedConceptCandidate,
    context_tags: list[str] | set[str] | tuple[str, ...],
) -> bool:
    available = {normalize_label(tag) for tag in context_tags}
    required = candidate.structural_schema.get("required_context_tags", [])
    if isinstance(required, list) and not {
        normalize_label(str(tag)) for tag in required
    }.issubset(available):
        return False
    alternatives = candidate.structural_schema.get(
        "required_context_alternatives", []
    )
    if isinstance(alternatives, list) and alternatives:
        return any(
            isinstance(item, list)
            and {normalize_label(str(tag)) for tag in item}.issubset(available)
            for item in alternatives
        )
    return True


def matching_adopted_plan_candidates(
    state: RisaState,
    start_action: str,
    target_effect: str,
    target_roles: list[str] | set[str] | tuple[str, ...],
    actor_roles: list[str] | set[str] | tuple[str, ...] = (),
    entity_role_bindings: dict[str, list[str]] | None = None,
    context_tags: set[str] | None = None,
) -> list[UnnamedConceptCandidate]:
    """Return adopted temporal schemas matching a role-bound plan query."""
    normalized_action = normalize_label(start_action)
    normalized_effect = normalize_label(target_effect)
    generic_key = f"plan_start:{normalized_action}:goal:{normalized_effect}"
    candidate_ids = set(state.candidate_inference_index.get(generic_key, []))
    query_roles = {
        variable: {normalize_label(role) for role in roles}
        for variable, roles in (entity_role_bindings or {}).items()
    }
    query_roles.setdefault("target", set()).update(
        normalize_label(role) for role in target_roles
    )
    query_roles.setdefault("actor", set()).update(
        normalize_label(role) for role in actor_roles
    )
    return [
        state.unnamed_concept_candidates[candidate_id]
        for candidate_id in sorted(candidate_ids)
        if candidate_id in state.unnamed_concept_candidates
        and state.unnamed_concept_candidates[candidate_id].lifecycle_status == "adopted"
        and not state.unnamed_concept_candidates[candidate_id].dormant
        and (not context_tags or state.unnamed_concept_candidates[candidate_id].derivation_type
             != OBSERVED_TRANSITION_CHAIN)
        and state.unnamed_concept_candidates[candidate_id].structural_schema.get("kind")
        in {"temporal_sequence", "relational_sequence"}
        and _candidate_roles_match(
            state.unnamed_concept_candidates[candidate_id], query_roles
        )
    ]


def has_adopted_plan_candidate_for_goal(
    state: RisaState,
    start_action: str,
    target_effect: str,
) -> bool:
    """Report whether a typed plan can require abstention on a binding mismatch."""
    key = (
        f"plan_start:{normalize_label(start_action)}:"
        f"goal:{normalize_label(target_effect)}"
    )
    return any(
        candidate_id in state.unnamed_concept_candidates
        and state.unnamed_concept_candidates[candidate_id].lifecycle_status == "adopted"
        and state.unnamed_concept_candidates[candidate_id].derivation_type != OBSERVED_TRANSITION_CHAIN
        and not state.unnamed_concept_candidates[candidate_id].dormant
        for candidate_id in state.candidate_inference_index.get(key, [])
    )


def _discover_temporal_sequence_candidates(
    state: RisaState,
    previous_candidates: dict[str, UnnamedConceptCandidate],
) -> dict[str, UnnamedConceptCandidate]:
    """Find two-step, same-target schemas whose first effect enables the second step."""
    by_episode: dict[str, list[Event]] = defaultdict(list)
    for event in state.events_by_id.values():
        if (
            event.target
            and not event.source.startswith(("derived:", "replay:"))
        ):
            by_episode[event.episode_id or "__default__"].append(event)

    pair_groups: dict[
        tuple[object, ...], list[tuple[Event, Event, str, str]]
    ] = defaultdict(list)
    all_by_start_role: dict[
        tuple[str, str, str], list[tuple[Event, Event, str, str]]
    ] = defaultdict(list)
    for episode_events in by_episode.values():
        ordered = sorted(episode_events, key=lambda item: (item.timestamp, item.id))
        for first, second in zip(ordered, ordered[1:]):
            if normalize_label(first.target or "") != normalize_label(second.target or ""):
                continue
            shared_roles = set(effective_event_target_roles(first)).intersection(
                effective_event_target_roles(second)
            )
            shared_actor_roles: set[str] = set()
            if normalize_label(first.actor) == normalize_label(second.actor):
                shared_actor_roles = set(
                    effective_event_actor_roles(first)
                ).intersection(effective_event_actor_roles(second))
            actor_role_options = sorted(shared_actor_roles) or [""]
            for role in sorted(shared_roles):
                for actor_role in actor_role_options:
                    all_by_start_role[
                        (normalize_label(first.action), role, actor_role)
                    ].append((first, second, role, actor_role))
            if (
                not first.transition_succeeded
                or not second.transition_succeeded
                or not first.observed_effects
                or not second.observed_effects
            ):
                continue
            first_effects = _normalized_tuple(first.observed_effects)
            second_requirements = _event_state_requirements(second)
            if not set(first_effects).intersection(second_requirements):
                continue
            first_step = _event_step_signature(first)
            second_step = _event_step_signature(second)
            for role in sorted(shared_roles):
                for actor_role in actor_role_options:
                    signature = (role, actor_role, first_step, second_step)
                    record = (first, second, role, actor_role)
                    pair_groups[signature].append(record)

    candidates: dict[str, UnnamedConceptCandidate] = {}
    for (role, actor_role, first_step, second_step), records in sorted(
        pair_groups.items()
    ):
        targets = {normalize_label(first.target or "") for first, _, _, _ in records}
        sources = {
            event.source for first, second, _, _ in records for event in (first, second)
        }
        episodes = {first.episode_id for first, _, _, _ in records}
        if len(targets) < 2 or len(sources) < 2 or len(episodes) < 2:
            continue
        first_schema = _step_schema(first_step)
        second_schema = _step_schema(second_step)
        goal_effects = list(second_schema["effects"])
        signature_text = repr(
            ("temporal_sequence", role, actor_role, first_step, second_step)
        )
        candidate_id = (
            f"candidate:temporal:{hashlib.sha256(signature_text.encode()).hexdigest()[:16]}"
        )
        counterexample_ids: set[str] = set()
        for other_first, other_second, _, _ in all_by_start_role[
            (first_schema["action"], role, actor_role)
        ]:
            if not (
                other_first.transition_succeeded
                and other_second.transition_succeeded
                and other_first.observed_effects
                and other_second.observed_effects
            ) or (
                _event_step_signature(other_first),
                _event_step_signature(other_second),
            ) != (first_step, second_step):
                counterexample_ids.update((other_first.id, other_second.id))
        supporting_ids = sorted(
            {
                event.id
                for first, second, _, _ in records
                for event in (first, second)
            }
        )
        concrete_length = sum(
            len(normalize_label(first.target or ""))
            + len(repr(_event_step_signature(first)))
            + len(repr(_event_step_signature(second)))
            for first, second, _, _ in records
        )
        schema_length = (
            len(role) + len(actor_role) + len(repr(first_step)) + len(repr(second_step))
        )
        structural_schema: dict[str, object] = {
            "kind": "temporal_sequence",
            "target_role": role,
            "target_binding": "same_target",
            "steps": [first_schema, second_schema],
            "goal_effects": goal_effects,
        }
        typed_role_variables = {"target": role}
        if actor_role:
            identity_relations = {
                normalize_label(first.actor) == normalize_label(first.target or "")
                for first, _, _, _ in records
            }
            variable_constraints: list[dict[str, str]] = []
            if len(identity_relations) == 1:
                variable_constraints.append(
                    {
                        "left": "actor",
                        "relation": "equal" if True in identity_relations else "not_equal",
                        "right": "target",
                    }
                )
            structural_schema.update(
                {
                    "actor_role": actor_role,
                    "actor_binding": "same_actor",
                    "variable_constraints": variable_constraints,
                }
            )
            typed_role_variables["actor"] = actor_role
        candidate = UnnamedConceptCandidate(
            id=candidate_id,
            structural_schema=structural_schema,
            typed_role_variables=typed_role_variables,
            supporting_event_ids=supporting_ids,
            counterexample_event_ids=sorted(counterexample_ids.difference(supporting_ids)),
            source_diversity=len(sources),
            episode_diversity=len(episodes),
            actor_diversity=len(
                {
                    normalize_label(event.actor)
                    for first, second, _, _ in records
                    for event in (first, second)
                }
            ),
            target_diversity=len(targets),
            context_diversity=len(
                {
                    tuple(sorted(normalize_label(tag) for tag in event.context_tags))
                    for first, second, _, _ in records
                    for event in (first, second)
                }
            ),
            description_length_delta=concrete_length - schema_length,
            reconstruction_gain=round(
                len(records) / (len(records) + len(counterexample_ids)), 6
            ),
            exception_cost=len(counterexample_ids),
        )
        _restore_unchanged_evaluation(candidate, previous_candidates.get(candidate_id))
        candidates[candidate_id] = candidate
    return candidates


def _discover_relational_sequence_candidates(
    state: RisaState,
    previous_candidates: dict[str, UnnamedConceptCandidate],
) -> dict[str, UnnamedConceptCandidate]:
    """Discover two-step schemas over an arbitrary set of named entity variables."""
    by_episode: dict[str, list[Event]] = defaultdict(list)
    for event in state.events_by_id.values():
        if event.entity_bindings and not event.source.startswith(("derived:", "replay:")):
            by_episode[event.episode_id or "__default__"].append(event)

    groups: dict[tuple[object, ...], list[tuple[Event, Event]]] = defaultdict(list)
    failures_by_base: dict[tuple[object, ...], list[tuple[Event, Event]]] = defaultdict(list)
    for episode_events in by_episode.values():
        ordered = sorted(episode_events, key=lambda item: (item.timestamp, item.id))
        for first, second in zip(ordered, ordered[1:]):
            variables = sorted(set(first.entity_bindings).intersection(second.entity_bindings))
            if len(variables) < 2 or any(
                normalize_label(first.entity_bindings[variable])
                != normalize_label(second.entity_bindings[variable])
                for variable in variables
            ):
                continue
            role_items: list[tuple[str, str]] = []
            first_roles = effective_event_entity_role_bindings(first)
            second_roles = effective_event_entity_role_bindings(second)
            for variable in variables:
                shared_roles = {
                    normalize_label(role)
                    for role in first_roles.get(normalize_label(variable), [])
                }.intersection(
                    normalize_label(role)
                    for role in second_roles.get(normalize_label(variable), [])
                )
                if not shared_roles:
                    break
                role_items.append((normalize_label(variable), sorted(shared_roles)[0]))
            if len(role_items) != len(variables):
                continue
            if not (
                _entity_relations_are_observed(first)
                and _entity_relations_are_observed(second)
            ):
                continue
            constraints = _entity_identity_constraints(first, variables)
            base_signature = (
                tuple(role_items),
                constraints,
                normalize_label(first.action),
                normalize_label(second.action),
            )
            if (
                not first.transition_succeeded
                or not second.transition_succeeded
                or not first.observed_effects
                or not second.observed_effects
                or not set(_normalized_tuple(first.observed_effects)).intersection(
                    _event_state_requirements(second)
                )
            ):
                if not first.transition_succeeded or not second.transition_succeeded:
                    failures_by_base[base_signature].append((first, second))
                continue
            signature = (
                tuple(role_items),
                constraints,
                _event_step_signature(first),
                _event_step_signature(second),
            )
            groups[signature].append((first, second))

    candidates: dict[str, UnnamedConceptCandidate] = {}
    for signature, records in sorted(groups.items(), key=lambda item: repr(item[0])):
        role_items, constraints, first_step, second_step = signature
        binding_instances = {
            tuple(
                (variable, normalize_label(first.entity_bindings[variable]))
                for variable, _ in role_items
            )
            for first, _ in records
        }
        sources = {event.source for pair in records for event in pair}
        episodes = {first.episode_id for first, _ in records}
        if len(binding_instances) < 2 or len(sources) < 2 or len(episodes) < 2:
            continue
        relation_observations = [
            (
                set(_normalized_entity_relations(first.entity_relations)),
                set(_normalized_entity_relations(second.entity_relations)),
            )
            for first, second in records
        ]
        relation_steps = tuple(
            tuple(sorted(set.intersection(*(observation[index] for observation in relation_observations))))
            for index in range(2)
        )
        base_signature = (
            role_items,
            constraints,
            normalize_label(str(first_step[0])),
            normalize_label(str(second_step[0])),
        )
        matched_failures = failures_by_base.get(base_signature, [])
        counterexample_pairs: list[tuple[Event, Event]] = []
        relation_negative_pairs: list[tuple[Event, Event]] = []
        for failed_pair in matched_failures:
            failed_relations = (
                set(_normalized_entity_relations(failed_pair[0].entity_relations)),
                set(_normalized_entity_relations(failed_pair[1].entity_relations)),
            )
            if all(
                set(required).issubset(observed)
                for required, observed in zip(relation_steps, failed_relations)
            ):
                counterexample_pairs.append(failed_pair)
            else:
                relation_negative_pairs.append(failed_pair)
        signature_text = repr(("relational_sequence", signature))
        candidate_id = (
            "candidate:relational:"
            + hashlib.sha256(signature_text.encode()).hexdigest()[:16]
        )
        steps = [_step_schema(first_step), _step_schema(second_step)]
        for step, relations in zip(steps, relation_steps):
            step["entity_relations"] = [
                {"source": source, "relation": relation, "target": target}
                for source, relation, target in relations
            ]
        supporting_ids = sorted({event.id for pair in records for event in pair})
        counterexample_ids = sorted(
            {event.id for pair in counterexample_pairs for event in pair}
        )
        relation_negative_ids = sorted(
            {event.id for pair in relation_negative_pairs for event in pair}
        )
        relation_requirement_evidence = []
        for step_index, required_relations in enumerate(relation_steps):
            relation_requirement_evidence.append(
                [
                    {
                        "source": source,
                        "relation": relation,
                        "target": target,
                        "success_support": len(records),
                        "failure_absence_support": sum(
                            (source, relation, target)
                            not in set(
                                _normalized_entity_relations(
                                    pair[step_index].entity_relations
                                )
                            )
                            for pair in matched_failures
                        ),
                    }
                    for source, relation, target in required_relations
                ]
            )
        concrete_length = sum(
            len(repr(first.entity_bindings))
            + len(repr(first.entity_relations))
            + len(repr(second.entity_relations))
            + len(repr(_event_step_signature(first)))
            + len(repr(_event_step_signature(second)))
            for first, second in records
        )
        schema_length = len(repr(signature))
        role_variables = dict(role_items)
        candidate = UnnamedConceptCandidate(
            id=candidate_id,
            structural_schema={
                "kind": "relational_sequence",
                "entity_binding": "same_by_variable",
                "entity_role_bindings": role_variables,
                "variable_constraints": [
                    {"left": left, "relation": relation, "right": right}
                    for left, relation, right in constraints
                ],
                "steps": steps,
                "goal_effects": list(steps[-1]["effects"]),
                "relation_requirement_evidence": relation_requirement_evidence,
                "relation_negative_event_ids": relation_negative_ids,
            },
            typed_role_variables=role_variables,
            supporting_event_ids=supporting_ids,
            counterexample_event_ids=counterexample_ids,
            source_diversity=len(sources),
            episode_diversity=len(episodes),
            actor_diversity=len(
                {normalize_label(event.actor) for pair in records for event in pair}
            ),
            target_diversity=len(binding_instances),
            context_diversity=len(
                {
                    tuple(sorted(normalize_label(tag) for tag in event.context_tags))
                    for pair in records
                    for event in pair
                }
            ),
            description_length_delta=concrete_length - schema_length,
            reconstruction_gain=round(
                len(records) / (len(records) + len(counterexample_pairs)), 6
            ),
            exception_cost=len(counterexample_pairs),
        )
        _restore_unchanged_evaluation(candidate, previous_candidates.get(candidate_id))
        candidates[candidate_id] = candidate
    return candidates


def _normalized_entity_relations(
    relations: list[dict[str, str]],
) -> tuple[tuple[str, str, str], ...]:
    return tuple(
        sorted(
            (
                normalize_label(relation.get("source", "")),
                normalize_label(relation.get("relation", "")),
                normalize_label(relation.get("target", "")),
            )
            for relation in relations
        )
    )


def _entity_relations_are_observed(event: Event) -> bool:
    """Treat legacy non-empty relation lists as complete observations."""
    return event.entity_relations_observed or bool(event.entity_relations)


def _entity_identity_constraints(
    event: Event,
    variables: list[str],
) -> tuple[tuple[str, str, str], ...]:
    constraints = []
    for index, left in enumerate(variables):
        for right in variables[index + 1 :]:
            relation = (
                "equal"
                if normalize_label(event.entity_bindings[left])
                == normalize_label(event.entity_bindings[right])
                else "not_equal"
            )
            constraints.append((normalize_label(left), relation, normalize_label(right)))
    return tuple(constraints)


def _candidate_roles_match(
    candidate: UnnamedConceptCandidate,
    query_roles: dict[str, set[str]],
) -> bool:
    return all(
        normalize_label(role) in query_roles.get(normalize_label(variable), set())
        for variable, role in candidate.typed_role_variables.items()
    )


def _normalized_tuple(values: list[str]) -> tuple[str, ...]:
    return tuple(sorted({normalize_label(value) for value in values}))


def _event_state_requirements(event: Event) -> tuple[str, ...]:
    requirements = {normalize_label(value) for value in event.preconditions}
    if event.before_state_observed:
        requirements.update(normalize_label(value) for value in event.observed_states_before)
    return tuple(sorted(requirements))


def _event_step_signature(event: Event) -> tuple[object, ...]:
    group_updates = tuple(sorted(
        (normalize_label(group), normalize_label(value))
        for group, value in event.state_group_updates.items()
    ))
    return (
        normalize_label(event.action),
        _event_state_requirements(event),
        _normalized_tuple(event.consumed_states),
        tuple(sorted((normalize_label(key), float(value)) for key, value in event.numeric_preconditions.items())),
        tuple(sorted((normalize_label(key), float(value)) for key, value in event.state_variable_deltas.items())),
        _normalized_tuple(event.observed_effects),
        *((group_updates,) if group_updates else ()),
    )


def _step_schema(signature: tuple[object, ...]) -> dict[str, object]:
    action, requirements, consumed, numeric, deltas, effects, *group_updates = signature
    return {
        "action": action,
        "target_variable": "target",
        "requires": list(requirements),
        "consumes": list(consumed),
        "numeric_preconditions": dict(numeric),
        "state_variable_deltas": dict(deltas),
        "effects": list(effects),
        **({"state_group_updates": dict(group_updates[0])} if group_updates else {}),
    }


def _restore_unchanged_evaluation(
    candidate: UnnamedConceptCandidate,
    previous: UnnamedConceptCandidate | None,
) -> None:
    if (
        previous is None
        or previous.supporting_event_ids != candidate.supporting_event_ids
        or previous.counterexample_event_ids != candidate.counterexample_event_ids
    ):
        return
    _copy_candidate_evaluation(candidate, previous)


def _copy_candidate_evaluation(
    candidate: UnnamedConceptCandidate,
    previous: UnnamedConceptCandidate,
) -> None:
    candidate.lifecycle_status = previous.lifecycle_status
    candidate.evaluation_event_ids = list(previous.evaluation_event_ids)
    candidate.development_evaluation_event_ids = list(
        previous.development_evaluation_event_ids
    )
    candidate.final_evaluation_event_ids = list(previous.final_evaluation_event_ids)
    candidate.heldout_prediction_delta = previous.heldout_prediction_delta
    candidate.heldout_composition_delta = previous.heldout_composition_delta
    candidate.prediction_delta_ci_lower = previous.prediction_delta_ci_lower
    candidate.composition_delta_ci_lower = previous.composition_delta_ci_lower
    candidate.false_generalization_delta = previous.false_generalization_delta
    candidate.parent_heldout_prediction_delta = previous.parent_heldout_prediction_delta
    candidate.parent_heldout_composition_delta = previous.parent_heldout_composition_delta
    candidate.parent_prediction_delta_ci_lower = previous.parent_prediction_delta_ci_lower
    candidate.parent_composition_delta_ci_lower = previous.parent_composition_delta_ci_lower
    candidate.selected_for_final = previous.selected_for_final
    candidate.dormant = previous.dormant


def _add_candidate_index(state: RisaState, key: str, candidate_id: str) -> None:
    values = state.candidate_inference_index.setdefault(key, [])
    if candidate_id not in values:
        values.append(candidate_id)


def evaluate_unnamed_candidate(
    state: RisaState,
    candidate_id: str,
    *,
    partition: str,
    evaluation_event_ids: list[str],
    prediction_delta: float,
    composition_delta: float,
    prediction_delta_ci_lower: float,
    composition_delta_ci_lower: float,
    false_generalization_delta: float,
    minimum_gain: float = 0.05,
) -> UnnamedConceptCandidate:
    candidate = state.unnamed_concept_candidates[candidate_id]
    protected_evidence = _candidate_protected_evidence(state, candidate_id)
    overlap = protected_evidence.intersection(evaluation_event_ids)
    if overlap:
        raise ValueError(
            "candidate evaluation overlaps candidate or ancestor evidence: "
            f"{sorted(overlap)}"
        )
    if not evaluation_event_ids:
        raise ValueError("candidate evaluation requires held-out evidence")
    training_overlap = state.events_by_id.keys() & set(evaluation_event_ids)
    if training_overlap:
        raise ValueError(f"candidate evaluation overlaps training evidence: {sorted(training_overlap)}")
    if partition not in {"development", "final"}:
        raise ValueError("partition must be 'development' or 'final'")
    if partition == "final" and candidate.lifecycle_status != "provisional":
        raise ValueError("final evaluation requires a provisional candidate")
    partition_ids = set(evaluation_event_ids)
    if partition == "development":
        cross_partition_overlap = partition_ids.intersection(
            candidate.final_evaluation_event_ids
        )
    else:
        cross_partition_overlap = partition_ids.intersection(
            candidate.development_evaluation_event_ids
        )
    if cross_partition_overlap:
        raise ValueError(
            "candidate evaluation overlaps development/final evidence: "
            f"{sorted(cross_partition_overlap)}"
        )
    candidate.evaluation_event_ids = sorted(
        set(candidate.evaluation_event_ids).union(evaluation_event_ids)
    )
    if partition == "development":
        candidate.development_evaluation_event_ids = sorted(
            set(candidate.development_evaluation_event_ids).union(evaluation_event_ids)
        )
    else:
        candidate.final_evaluation_event_ids = sorted(
            set(candidate.final_evaluation_event_ids).union(evaluation_event_ids)
        )
    candidate.heldout_prediction_delta = prediction_delta
    candidate.heldout_composition_delta = composition_delta
    candidate.prediction_delta_ci_lower = prediction_delta_ci_lower
    candidate.composition_delta_ci_lower = composition_delta_ci_lower
    candidate.false_generalization_delta = false_generalization_delta

    has_supported_gain = (
        prediction_delta >= minimum_gain and prediction_delta_ci_lower > 0.0
    ) or (
        composition_delta >= minimum_gain and composition_delta_ci_lower > 0.0
    )
    passes = (
        candidate.description_length_delta > 0
        and has_supported_gain
        and false_generalization_delta <= 0.0
    )
    if partition == "development":
        candidate.lifecycle_status = "provisional" if passes else "rejected"
    else:
        candidate.lifecycle_status = "adopted" if passes else "rejected"
    rebuild_candidate_inference_index(state)
    return candidate


def evaluate_derived_candidate(
    state: RisaState,
    candidate_id: str,
    *,
    partition: str,
    evaluation_event_ids: list[str],
    prediction_delta: float,
    composition_delta: float,
    prediction_delta_ci_lower: float,
    composition_delta_ci_lower: float,
    false_generalization_delta: float,
    parent_prediction_delta: float,
    parent_composition_delta: float,
    parent_prediction_delta_ci_lower: float,
    parent_composition_delta_ci_lower: float,
    minimum_gain: float = 0.05,
    enable_ancestor_dormancy: bool = True,
) -> UnnamedConceptCandidate:
    """Evaluate a derived candidate against a baseline and its strongest parent."""
    candidate = state.unnamed_concept_candidates[candidate_id]
    if candidate.derivation_generation <= 0 or not candidate.parent_candidate_ids:
        raise ValueError("derived evaluation requires a candidate with parents")
    if partition == "final" and not candidate.selected_for_final:
        raise ValueError(
            "final evaluation requires development selection for a derived candidate"
        )
    parent_has_supported_gain = (
        parent_prediction_delta >= minimum_gain
        and parent_prediction_delta_ci_lower > 0.0
    ) or (
        parent_composition_delta >= minimum_gain
        and parent_composition_delta_ci_lower > 0.0
    )
    evaluated = evaluate_unnamed_candidate(
        state,
        candidate_id,
        partition=partition,
        evaluation_event_ids=evaluation_event_ids,
        prediction_delta=prediction_delta,
        composition_delta=composition_delta,
        prediction_delta_ci_lower=prediction_delta_ci_lower,
        composition_delta_ci_lower=composition_delta_ci_lower,
        false_generalization_delta=false_generalization_delta,
        minimum_gain=minimum_gain,
    )
    evaluated.parent_heldout_prediction_delta = parent_prediction_delta
    evaluated.parent_heldout_composition_delta = parent_composition_delta
    evaluated.parent_prediction_delta_ci_lower = parent_prediction_delta_ci_lower
    evaluated.parent_composition_delta_ci_lower = parent_composition_delta_ci_lower
    if not parent_has_supported_gain:
        evaluated.lifecycle_status = "rejected"
        rebuild_candidate_inference_index(state)
    elif partition == "development":
        evaluated.selected_for_final = False
    elif evaluated.lifecycle_status == "adopted":
        if enable_ancestor_dormancy:
            _dormant_replaced_ancestors(state, evaluated)
        rebuild_candidate_inference_index(state)
    return evaluated


def select_derived_candidates_for_final(
    state: RisaState,
    candidate_ids: list[str],
    *,
    max_selected: int = 1,
) -> list[UnnamedConceptCandidate]:
    """Select a bounded development winner set before touching final evidence."""
    if max_selected < 1:
        raise ValueError("max_selected must be positive")
    candidates = [state.unnamed_concept_candidates[item] for item in candidate_ids]
    if not candidates or any(candidate.derivation_generation <= 0 for candidate in candidates):
        raise ValueError("selection requires at least one derived candidate")
    eligible = [
        candidate
        for candidate in candidates
        if candidate.lifecycle_status == "provisional"
        and candidate.development_evaluation_event_ids
        and not candidate.final_evaluation_event_ids
    ]
    if not eligible:
        raise ValueError("selection requires a provisional development evaluation")
    development_partitions = {
        tuple(candidate.development_evaluation_event_ids) for candidate in eligible
    }
    if len(development_partitions) != 1:
        raise ValueError("selection candidates must share one development partition")
    selected_ids = {
        candidate.id
        for candidate in sorted(
            eligible,
            key=lambda item: (
                -max(
                    item.parent_prediction_delta_ci_lower,
                    item.parent_composition_delta_ci_lower,
                ),
                -max(
                    item.parent_heldout_prediction_delta,
                    item.parent_heldout_composition_delta,
                ),
                -max(item.prediction_delta_ci_lower, item.composition_delta_ci_lower),
                item.id,
            ),
        )[:max_selected]
    }
    for candidate in candidates:
        candidate.selected_for_final = candidate.id in selected_ids
        if candidate.lifecycle_status == "provisional" and not candidate.selected_for_final:
            candidate.lifecycle_status = "rejected"
    rebuild_candidate_inference_index(state)
    return [state.unnamed_concept_candidates[item] for item in sorted(selected_ids)]


def _dormant_replaced_ancestors(
    state: RisaState, candidate: UnnamedConceptCandidate
) -> None:
    """Deactivate adopted ancestors whose broader transition is replaced by a child."""
    transition_keys = ("action", "target_role", "effects")
    expected = tuple(candidate.structural_schema.get(key) for key in transition_keys)
    pending = list(candidate.parent_candidate_ids)
    visited: set[str] = set()
    while pending:
        ancestor_id = pending.pop()
        if ancestor_id in visited:
            continue
        visited.add(ancestor_id)
        ancestor = state.unnamed_concept_candidates.get(ancestor_id)
        if ancestor is None:
            continue
        if (
            ancestor.lifecycle_status == "adopted"
            and tuple(ancestor.structural_schema.get(key) for key in transition_keys)
            == expected
        ):
            ancestor.dormant = True
        pending.extend(ancestor.parent_candidate_ids)


def _candidate_protected_evidence(state: RisaState, candidate_id: str) -> set[str]:
    from risa.engine.candidate_lifecycle import validate_candidate_ancestry

    validate_candidate_ancestry(state, candidate_id)
    candidate = state.unnamed_concept_candidates[candidate_id]
    protected: set[str] = set(candidate.supporting_event_ids)
    pending = list(candidate.parent_candidate_ids)
    visited: set[str] = set()
    while pending:
        current_id = pending.pop()
        if current_id in visited:
            continue
        visited.add(current_id)
        current = state.unnamed_concept_candidates.get(current_id)
        if current is None:
            raise ValueError(f"candidate ancestry references missing parent '{current_id}'")
        protected.update(current.supporting_event_ids)
        protected.update(current.evaluation_event_ids)
        pending.extend(current.parent_candidate_ids)
    return protected


def _candidate_lineage_fingerprint(candidate: UnnamedConceptCandidate) -> str:
    payload = repr(
        (
            candidate.structural_schema,
            candidate.typed_role_variables,
            candidate.supporting_event_ids,
            candidate.counterexample_event_ids,
        )
    )
    return hashlib.sha256(payload.encode()).hexdigest()[:20]
