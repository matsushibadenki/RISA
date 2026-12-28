from dataclasses import replace

import pytest

from risa.engine.episode_evidence import EpisodeEvidence, EpisodeEvidenceRecord, EvidenceLocation
from risa.engine.episode_observation import IntermediateObservation


def observation(key, location, states=("ticket_a",), revision=1, complete=True):
    return EpisodeEvidenceRecord(key, location, IntermediateObservation(states, complete, revision))


@pytest.mark.parametrize("direct, near", ((False, None), (False, 64), (True, None)))
def test_episode_evidence_rejects_same_name_and_preserves_delayed_versions(direct, near):
    scope = EvidenceLocation("main", "owner", "device", "ticket", 0)
    initial = observation("far", scope, ("ticket_b",))
    alias = observation("alias", replace(scope, episode="other"))
    near_record = observation("near", replace(scope, position=63))
    store = EpisodeEvidence((alias, near_record, initial), direct=direct)
    assert store.lookup(scope, minimum_revision=1, budget=8, near=near).record == initial
    notice = store.lookup(scope, minimum_revision=2, budget=8, near=near)
    assert notice.status == "stale" and notice.record == initial
    assert notice.fallback is direct
    corrected = observation("far", scope, revision=2)
    assert store.submit(corrected)
    assert not store.submit(initial) and not store.submit(corrected)
    with pytest.raises(ValueError, match="conflicting"):
        store.submit(replace(corrected, location=alias.location))
    cold = EpisodeEvidence.from_dict(store.to_dict(), direct=direct)
    assert cold.lookup(scope, minimum_revision=2, budget=8, near=near).record == corrected
    assert cold.to_dict() == store.to_dict()


def test_direct_lookup_respects_the_budget_and_never_picks_an_ambiguous_match():
    scope = EvidenceLocation("main", "owner", "device", "ticket", 0)
    first, second = observation("a", scope), observation("b", scope, ("ticket_b",))
    store = EpisodeEvidence((first, second), direct=True)
    assert store.lookup(scope, minimum_revision=1, budget=1).status == "budget"
    result = store.lookup(scope, minimum_revision=1, budget=2)
    assert result.status == "ambiguous" and result.record is None and result.reads == 2
    assert store.lookup(replace(scope, episode="missing"), minimum_revision=1, budget=2).status == "missing"
    incomplete = observation("a", scope, (), revision=2, complete=False)
    assert EpisodeEvidence((incomplete,), direct=True).lookup(scope, minimum_revision=2, budget=1).status == "incomplete"
    for invalid in (0.5, True, -1):
        with pytest.raises(ValueError, match="budget"):
            store.lookup(scope, minimum_revision=1, budget=invalid)
