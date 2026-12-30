from dataclasses import replace
import json

import pytest

from experiments.confirmed_candidate_requirements import ConfirmedRequirement
from experiments.incidental_prerequisite_evaluation import SIGNAL, acquire, fixed_measurements, frozen_inputs, make_world


@pytest.mark.parametrize("condition, expected", (("irrelevant", "irrelevant"), ("required", "required"),
                                                 ("indistinguishable", "insufficient")))
def test_confirmation_projection_is_scoped_versioned_and_round_trips(condition, expected):
    study, correction, protocol = frozen_inputs()
    seed = study["seeds"]["resource_chain"][0]
    group, actions, contracts = make_world(correction, protocol, "resource_chain", seed)
    inputs = group["north"]
    reference = inputs["corrected"]
    proof = acquire(study, seed, condition, reference, 2, 2, contracts[0]["valid_energy"])
    assert proof.status == expected
    assert ConfirmedRequirement.from_dict(json.loads(json.dumps(proof.to_dict()))) == proof
    projected = proof.project(reference)
    assert (SIGNAL in projected.observed_states_before) == (condition != "irrelevant")
    assert (SIGNAL in projected.preconditions) == (condition == "required")
    assert SIGNAL in reference.observed_states_before and SIGNAL not in reference.preconditions
    unrelated = replace(reference, actor_roles=["other_role"])
    assert proof.project(unrelated) == unrelated
    amended = replace(reference, id=f"{reference.id}_replacement")
    assert ConfirmedRequirement.assess(amended, 2, SIGNAL, proof.packets).status == "insufficient"
    nested_id = replace(proof.packets[0], key=f"{reference.id}/other/1")
    assert ConfirmedRequirement.assess(reference, 2, SIGNAL, (nested_id, proof.packets[1])).status == "insufficient"
    assert ConfirmedRequirement.assess(reference, 3, SIGNAL, proof.packets).status == "insufficient"
    if condition == "indistinguishable":
        paired, truth, _ = fixed_measurements(inputs["measurements"][-1], contracts, actions, condition, True)
        target = next(case for variant, case in paired if variant == 0 and case.control == "valid")
        hidden = next(case for _, case in paired if case.id == f"{target.id}_absent")
        assert hidden.query == target.query and truth[target.id].query != target.query
        assert proof.withholds(dict(target.query, start_action=actions[0]))
