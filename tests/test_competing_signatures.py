import json

from experiments.competing_signatures_evaluation import MANIFEST, evaluate, full_copy_trial
from risa.core.models import UnnamedConceptCandidate
from risa.core.state import RisaState
from risa.engine.candidate_discovery import candidate_evaluation_view, evaluate_unnamed_candidate


def test_competing_signatures_trial_views_agree_with_full_copies():
    manifest = json.loads(MANIFEST.read_text())
    manifest["seed_worlds"] = manifest["seed_worlds"][:1]
    manifest["world_widths"] = manifest["world_widths"][-1:]
    for expected, observed in zip(evaluate(manifest, full_copy_trial), evaluate(manifest)):
        assert expected["validation"] == observed["validation"]
        assert observed["adopted"] == 2
        assert observed["arms"]["on"]["solved"] == observed["arms"]["table"]["solved"] == 8
        assert observed["arms"]["off"]["solved"] == 0
        for name, metrics in observed["arms"].items():
            assert metrics["false_accepts"] == metrics["invalid_plans"] == metrics["over_budget"] == 0
            for key in ("results", "work", "snapshot_sha256"):
                assert metrics[key] == expected["arms"][name][key]


def test_trial_candidate_status_and_index_stay_local_to_view():
    model = RisaState()
    candidate = UnnamedConceptCandidate(
        "plan", structural_schema={
            "kind": "temporal_sequence", "target_role": "device",
            "steps": [{"action": "start"}], "goal_effects": ["done"],
        },
        description_length_delta=1,
    )
    model.unnamed_concept_candidates[candidate.id] = candidate
    before = model.to_dict()
    view = candidate_evaluation_view(model, candidate.id)
    assert view.candidate_inference_index["plan_start:start:goal:done"] == [candidate.id]
    assert view.unnamed_concept_candidates[candidate.id].lifecycle_status == "adopted"
    assert model.candidate_inference_index == {}
    assert candidate.lifecycle_status == "proposed"
    assert model.to_dict() == before
    evaluate_unnamed_candidate(
        model, candidate.id, partition="development", evaluation_event_ids=["holdout"],
        prediction_delta=0, prediction_delta_ci_lower=0, composition_delta=0.5,
        composition_delta_ci_lower=0.1, false_generalization_delta=0,
    )
    assert candidate.lifecycle_status == "provisional"
    assert view.unnamed_concept_candidates[candidate.id].lifecycle_status == "adopted"
