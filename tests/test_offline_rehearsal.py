from copy import deepcopy
import json

from experiments.competing_signatures_evaluation import OPTIONS, make_panel
from experiments.discovered_plan_evaluation import chain_proposals
from experiments.offline_rehearsal_evaluation import QUERY_MANIFEST, build_world
from risa.core.state import RisaState
from risa.engine.long_candidate_discovery import select_rehearsed_candidates
from risa.engine.runtime import train_events


def test_query_rehearsal_is_read_only_and_ranks_only_new_coverage():
    protocol = json.loads(QUERY_MANIFEST.read_text())
    base = json.loads(QUERY_MANIFEST.with_name(protocol["base_manifest"]).read_text())
    world, actions, contracts, events, _, _ = build_world(protocol, base, "key", protocol["seeds"][0])
    state = train_events(RisaState(enable_long_candidate_discovery=True), events, OPTIONS)
    # Target the last two complete chains in discovery order. One is already
    # answered when we repeat the rehearsal on the restored model.
    ranked = chain_proposals(state)
    assert select_rehearsed_candidates(state, [], slots=2) == ranked[:2]
    assert select_rehearsed_candidates(state, [], slots=0) == []
    panel = make_panel(base, contracts, [2, 3], world, "wake")
    history = [dict(case.query, start_action=actions[0], target_effect=contracts[i]["goal"])
               for i, case in panel if case.control == "valid"]
    baseline = deepcopy(state.unnamed_concept_candidates)
    before = state.to_dict()
    selected = select_rehearsed_candidates(state, history, slots=2)
    assert {c.id for c in selected} == {c.id for c in ranked[2:4]}
    reserved = select_rehearsed_candidates(state, history, slots=2, exploration_slots=1)
    assert [c.id for c in reserved] == [selected[0].id, ranked[0].id]
    assert select_rehearsed_candidates(state, history, slots=2, exploration_slots=2) == ranked[:2]
    assert state.to_dict() == before
    assert state.unnamed_concept_candidates == baseline
    assert not state.candidate_inference_index

    selected[0].lifecycle_status = "adopted"
    restored = RisaState.from_dict(state.to_dict())
    choices = select_rehearsed_candidates(restored, history, slots=2)
    assert [c.id for c in choices] == [selected[1].id, ranked[0].id]
    assert all(c.lifecycle_status == "proposed" and not c.evaluation_event_ids for c in choices)
