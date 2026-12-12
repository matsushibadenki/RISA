from dataclasses import replace
import json

import pytest

from experiments.discovered_plan_evaluation import MANIFEST, evaluate_world, training
from risa.core.state import RisaState
from risa.engine.candidate_discovery import OBSERVED_TRANSITION_CHAIN
from risa.engine.composer import compose_to_effect
from risa.engine.runtime import TrainingOptions, train_events


MANIFEST_DATA = json.loads(MANIFEST.read_text())
OPTIONS = TrainingOptions(enable_metabolism=False, enable_replay=False)


@pytest.mark.parametrize("family", MANIFEST_DATA["families"])
def test_train_only_discovery_passes_independent_panels_and_roundtrips(family):
    row = evaluate_world(MANIFEST_DATA, family, MANIFEST_DATA["families"][family], 31607, 1)
    assert row["coverage"]
    assert row["validation"][-1]["status"] == "adopted"
    arms = row["arms"]
    assert arms["on"]["solved"] == arms["on"]["macro_solutions"] == arms["table"]["solved"] == 8
    assert arms["off"]["solved"] == arms["execution_off"]["solved"] == 0
    for trial in arms.values():
        assert not any(trial["false_accepts"])
        assert trial["over_budget"] == trial["invalid_plans"] == 0
    assert arms["on"]["snapshot_sha256"] == arms["execution_off"]["snapshot_sha256"]


def test_join_keeps_identity_scope_and_updates_existing_validation():
    contract = MANIFEST_DATA["families"]["exclusive_permit"]
    actions = ["start", "inspect", "close", "finish"]
    events = training(contract, actions, "train", 1)
    # Last edge is same-entity in this control. Joining it with a cross-entity
    # prefix would assemble the complete goal using mismatched bindings.
    mixed = [replace(event, target=event.actor) if "_2_" in event.id else event for event in events]
    state = train_events(RisaState(enable_long_candidate_discovery=True), mixed, OPTIONS)
    chains = [candidate for candidate in state.unnamed_concept_candidates.values()
              if candidate.derivation_type == OBSERVED_TRANSITION_CHAIN]
    assert not any(len(candidate.structural_schema["steps"]) == 4 for candidate in chains)

    state = train_events(RisaState(enable_long_candidate_discovery=True), events, OPTIONS)
    candidate = next(candidate for candidate in state.unnamed_concept_candidates.values()
                     if candidate.derivation_type == OBSERVED_TRANSITION_CHAIN
                     and len(candidate.structural_schema["steps"]) == 4)
    assert candidate.lifecycle_status == "proposed"
    candidate.lifecycle_status = "adopted"
    restored = RisaState.from_dict(state.to_dict())
    args = dict(actor="new", target="new", actor_roles=["operator"], target_roles=["device"],
                start_states=["ready"], start_variables={"energy": 4}, max_steps=4,
                entity_bindings={"actor": "new", "target": "other"})
    # Explicit binding aliases cannot turn the same concrete actor and target
    # into a cross-entity query.
    assert not compose_to_effect(restored, "start", "complete", **args).primitive_ids

    more = training(contract, actions, "extension", 1)
    train_events(restored, more, OPTIONS)
    updated = restored.unnamed_concept_candidates[candidate.id]
    assert updated.lifecycle_status == "proposed"
    assert set(candidate.supporting_event_ids) < set(updated.supporting_event_ids)
