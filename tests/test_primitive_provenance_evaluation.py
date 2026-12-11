import pytest

from experiments.primitive_provenance_evaluation import MEASUREMENT_SOURCE, audit_partitions
from risa.core.models import Event


def test_partition_audit_rejects_aliases_and_actor_target_overlap():
    training = [Event("train", 1, "actor_a", "act", target="target_a", source="first")]
    observations = [("second", {"actor": "actor_b", "target": "target_b"})]
    queries = [{"actor": "actor_c", "target": "target_c"}]
    lineage = {"first": "training", "second": "validation", MEASUREMENT_SOURCE: "measurement"}

    assert audit_partitions(training, observations, queries, lineage)["validation"] == {
        "origin": 1, "entity": 2,
    }
    with pytest.raises(ValueError, match="training/validation share origin"):
        audit_partitions(training, observations, queries, dict(lineage, second="training"))
    with pytest.raises(ValueError, match="training/measurement share entity"):
        audit_partitions(training, observations, [{"actor": "target_a", "target": "target_c"}], lineage)


def test_candidate_gate_rejects_empty_and_unrelated_training_evidence():
    from risa.core.models import UnnamedConceptCandidate
    from risa.core.state import RisaState
    from risa.engine.candidate_discovery import evaluate_unnamed_candidate

    state = RisaState()
    candidate = UnnamedConceptCandidate("proposal", description_length_delta=1)
    state.unnamed_concept_candidates[candidate.id] = candidate
    state.events_by_id["unrelated"] = Event("unrelated", 0, "a", "train")
    for ids, reason in (([], "requires held-out evidence"), (["unrelated"], "overlaps training evidence")):
        with pytest.raises(ValueError, match=reason):
            evaluate_unnamed_candidate(state, candidate.id, partition="development", evaluation_event_ids=ids,
                prediction_delta=0, prediction_delta_ci_lower=0, composition_delta=1,
                composition_delta_ci_lower=1, false_generalization_delta=0)
        assert candidate.lifecycle_status == "proposed"
        assert candidate.evaluation_event_ids == []
