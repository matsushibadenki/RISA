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
