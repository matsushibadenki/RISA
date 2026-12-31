from dataclasses import replace

import pytest

from experiments.prerequisite_selection_evaluation import contrasts, derive, make_world, protocol, select


@pytest.mark.parametrize("hidden", [False, True])
def test_guided_deletion_requires_independent_confirmation_at_each_revision(hidden):
    study, corrections, base = protocol()
    seed = study["seeds"]["resource_chain"][0]
    group, _, contracts = make_world(corrections, base, "resource_chain", seed)
    source = group["north"]["corrected"]
    signals = ("reading_a", "reading_b", "reading_c")
    optional = signals[1]
    source = replace(source, observed_states_before=[*source.observed_states_before, *signals])
    energy = contracts[0]["valid_energy"]
    diagnoses = [contrasts(source, 2, signal, optional, hidden, energy, "diagnosis", 2) for signal in signals]
    assert select(seed, 2, 2, "guided", diagnoses) == (None if hidden else optional)
    assert select(seed, 2, 2, "random", diagnoses) in signals
    samples = [contrasts(source, 2, signal, optional, hidden, energy, "confirmation", 2) for signal in signals]
    assert [sample.status for sample in samples] == ["required", "insufficient" if hidden else "irrelevant", "required"]
    assert all(first.packets[0].origin != second.packets[0].origin for first, second in zip(diagnoses, samples, strict=True))
    assert samples[1].assess(source, 3, optional, samples[1].packets).status == "insufficient"
    deletion = optional if samples[1].status == "irrelevant" else None
    projection = derive(source, source, signals, deletion)
    assert set(projection.preconditions) == set(source.preconditions) | (set(signals) - {deletion})
    outsider = replace(source, target_roles=["other_role"])
    assert derive(outsider, source, signals, deletion) == outsider
