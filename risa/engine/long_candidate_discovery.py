"""Join observed transitions into bounded, same-actor and same-target proposals."""
from __future__ import annotations

from collections import defaultdict
from functools import cache
import hashlib
import json

from risa.core.models import Event, UnnamedConceptCandidate
from risa.core.state import RisaState
from risa.engine.candidate_discovery import (
    OBSERVED_TRANSITION_CHAIN,
    _event_step_signature,
    _normalized_tuple,
    _restore_unchanged_evaluation,
    _step_schema,
)
from risa.engine.graph_builder import normalize_label


MIN_STEPS = 3
MAX_STEPS = 8
MAX_EXPANDED_PREFIXES = 2048
MAX_PROPOSALS = 24


def _eligible(event: Event) -> bool:
    # The temporal executor supports this typed, context-free fragment.
    return bool(
        event.target and event.transition_succeeded and event.observed_effects
        and event.actor_roles and event.target_roles
        and not event.source.startswith(("derived:", "replay:"))
        and not (event.context_tags or event.entity_bindings or event.entity_role_bindings
                 or event.entity_relations or event.entity_relations_observed)
    )


def discover_long_candidates(
    state: RisaState, previous: dict[str, UnnamedConceptCandidate],
    *, diagnostics: dict[str, int] | None = None,
) -> dict[str, UnnamedConceptCandidate]:
    episodes = defaultdict(list)
    for event in state.events_by_id.values():
        if event.episode_id and event.episode_id != "__default__":
            episodes[event.episode_id].append(event)

    # A shared vertex requires an identical transition signature AND binding
    # scope. Do not form edges by crossing episode or entity boundaries.
    successors = defaultdict(lambda: defaultdict(set))
    for events in episodes.values():
        ordered = sorted(events, key=lambda event: (event.timestamp, event.id))
        for first, second in zip(ordered, ordered[1:]):
            if not (_eligible(first) and _eligible(second)):
                continue
            actor, target = normalize_label(first.actor), normalize_label(first.target or "")
            if (actor, target) != (normalize_label(second.actor), normalize_label(second.target or "")):
                continue
            actor_roles = set(_normalized_tuple(first.actor_roles)) & set(_normalized_tuple(second.actor_roles))
            target_roles = set(_normalized_tuple(first.target_roles)) & set(_normalized_tuple(second.target_roles))
            left, right = _event_step_signature(first), _event_step_signature(second)
            for actor_role in actor_roles:
                for target_role in target_roles:
                    scope = (actor_role, target_role, actor == target)
                    successors[(scope, left)][right].update((first.id, second.id))

    # A prefix can combine effects from several earlier steps. Track effects
    # that survive and states removed by consumption or exclusive replacement.
    # Numeric constraints are preserved and checked by the existing executor.
    proposals = []
    expanded = 0
    blocked = numeric_links = 0

    def explore(scope, prefix, step, present, removed, support, resource_gains):
        nonlocal expanded, blocked, numeric_links
        expanded += 1
        requirements, effects = set(step[1]), set(step[5])
        if requirements & removed:
            return
        if prefix and not requirements & present:
            # An observed edge may carry a dependency through a resource.
            # This only proposes a chain. Execution still checks the exact
            # inputs, transitions and bounds, and adoption requires validation.
            if resource_gains is None or not any(
                threshold > 0 and resource_gains.get(variable, 0.0) > 0
                for variable, threshold in step[3]
            ):
                blocked += 1
                return
            numeric_links += 1
        actions = (*prefix, step)
        deleted = set(step[2])
        if len(step) == 7:
            for group, value in step[6]:
                deleted.update(
                    member.removeprefix("state:")
                    for member in state.exclusive_state_groups.get(group, ())
                    if member != f"state:{value}"
                )
        present = (present - deleted) | effects
        removed = (removed | deleted) - effects
        if len(actions) >= MIN_STEPS:
            proposals.append((scope, actions, support))
        if len(actions) == MAX_STEPS:
            return
        outgoing = successors.get((scope, step), {})
        if resource_gains is not None and outgoing and step[4]:
            resource_gains = resource_gains.copy()
            for variable, delta in step[4]:
                resource_gains[variable] = resource_gains.get(variable, 0.0) + delta
        for following, evidence_ids in sorted(outgoing.items()):
            if expanded >= MAX_EXPANDED_PREFIXES:
                return
            if following[0] in {item[0] for item in actions}:
                continue
            explore(scope, actions, following, present, removed, support | evidence_ids, resource_gains)

    for scope, start in sorted(successors):
        if expanded >= MAX_EXPANDED_PREFIXES:
            break
        gains = {} if state.enable_numeric_candidate_links else None
        explore(scope, (), start, set(), set(), set(), gains)
    if diagnostics is not None:
        diagnostics.update(
            observed_edges=sum(len(edges) for edges in successors.values()),
            expanded_prefixes=expanded, blocked_without_dependency=blocked,
            numeric_link_extensions=numeric_links,
        )

    @cache
    def event_bytes(event_id):
        # Many candidate prefixes share the same Event.
        return len(json.dumps(state.events_by_id[event_id].to_dict(), sort_keys=True).encode())

    candidates = {}
    for scope, chain, supporting_ids in sorted(
        proposals, key=lambda item: (-len(item[1]), -len(item[2]), item[0], item[1]),
    ):
        actor_role, target_role, equal = scope
        sources, episodes, actors, targets = set(), set(), set(), set()
        for event_id in supporting_ids:
            event = state.events_by_id[event_id]
            sources.add(event.source)
            episodes.add(event.episode_id)
            actors.add(normalize_label(event.actor))
            targets.add(normalize_label(event.target or ""))
        if min(len(sources), len(episodes), len(targets)) < 2:
            continue
        steps = [{"state_group_updates": {}, **_step_schema(signature)} for signature in chain]
        schema = {
            "kind": "temporal_sequence",
            "actor_role": actor_role,
            "target_role": target_role,
            "actor_binding": "same_actor",
            "target_binding": "same_target",
            "steps": steps,
            "goal_effects": steps[-1]["effects"],
            "variable_constraints": [{
                "left": "actor", "right": "target", "relation": "equal" if equal else "not_equal",
            }],
        }
        encoded = json.dumps(schema, sort_keys=True, separators=(",", ":")).encode()
        candidate_id = f"candidate:chain:{hashlib.sha256(encoded).hexdigest()[:16]}"
        # The per-Event encoding proxy follows the supplied-plan experiment.
        # Actual persisted bytes and validation cost are measured separately.
        concrete_length = sum(
            event_bytes(event_id) for event_id in supporting_ids
        )
        candidate = UnnamedConceptCandidate(
            id=candidate_id,
            structural_schema=schema,
            typed_role_variables={"actor": actor_role, "target": target_role},
            supporting_event_ids=sorted(supporting_ids),
            source_diversity=len(sources),
            episode_diversity=len(episodes),
            actor_diversity=len(actors),
            target_diversity=len(targets),
            context_diversity=1,
            description_length_delta=concrete_length - len(encoded),
            # Each adjacent fragment reuses its exact observed transitions.
            reconstruction_gain=1.0,
            derivation_type=OBSERVED_TRANSITION_CHAIN,
        )
        _restore_unchanged_evaluation(candidate, previous.get(candidate_id))
        candidates[candidate_id] = candidate
        if len(candidates) == MAX_PROPOSALS:
            break
    return candidates


def select_rehearsed_candidates(
    state: RisaState, queries: list[dict], *, slots: int, exploration_slots: int = 0,
) -> list[UnnamedConceptCandidate]:
    """Prioritize proposed chains for independent validation on a read-only snapshot.

    Pass a bounded history of unlabeled compose_to_effect keyword arguments.
    Count only previously unanswered requests solved by the trial chain itself.
    A rehearsal supplies no adoption evidence. Ties retain discovery order.
    Fill any reserved exploration slots from the remaining discovery order.
    """
    from risa.engine.candidate_discovery import candidate_evaluation_view
    from risa.engine.composer import compose_to_effect

    if slots < 0:
        raise ValueError("slots must be nonnegative")
    if not 0 <= exploration_slots <= slots:
        raise ValueError("exploration_slots must be between zero and slots")
    if not slots:
        return []
    proposals = [
        candidate for candidate in state.unnamed_concept_candidates.values()
        if candidate.derivation_type == OBSERVED_TRANSITION_CHAIN
        and candidate.lifecycle_status == "proposed" and not candidate.dormant
    ]
    replay_slots = slots - exploration_slots
    if len(proposals) <= slots or not queries or not replay_slots:
        return proposals[:slots]

    pending = defaultdict(list)
    for index, query in enumerate(queries):
        if not compose_to_effect(state, **query).primitive_ids:
            key = normalize_label(query["start_action"]), normalize_label(query["target_effect"])
            pending[key].append((index, query))

    coverage = {}
    for candidate in proposals:
        schema = candidate.structural_schema
        start = schema["steps"][0]["action"]
        hits = set()
        coverage[candidate.id] = hits
        trial = None
        for goal in schema["goal_effects"]:
            for index, query in pending.get((start, goal), ()):
                if trial is None:
                    trial = candidate_evaluation_view(state, candidate.id)
                result = compose_to_effect(trial, **query)
                if result.primitive_ids and result.primitive_ids[0] == f"derived:{candidate.id}:step:1":
                    hits.add(index)

    selected = []
    while len(selected) < replay_slots:
        best = max(proposals, key=lambda candidate: len(coverage[candidate.id]))
        selected.append(best)
        proposals.remove(best)
        covered = coverage.pop(best.id)
        for hits in coverage.values():
            hits.difference_update(covered)
    return selected + proposals[:exploration_slots]
