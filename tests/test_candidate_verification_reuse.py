from dataclasses import replace

from risa.core.models import Event, UnnamedConceptCandidate
from risa.core.state import RisaState
from risa.evaluation.candidate_verification_reuse import CandidateVerificationReuse


def test_verification_reuse_tracks_revisions_support_ancestry_and_panel():
    state = RisaState()
    state.events_by_id = {key: Event(key, index, "owner", "apply") for index, key in enumerate(("old", "new"))}
    state.unnamed_concept_candidates = {
        "parent": UnnamedConceptCandidate("parent", structural_schema={"target_role": "device"}),
        "child": UnnamedConceptCandidate("child", supporting_event_ids=["old"], parent_candidate_ids=["parent"]),
    }
    calls = []
    revisions = {"old": 1, "new": 1}
    cache = CandidateVerificationReuse()

    def verify(view):
        calls.append(1)
        view.unnamed_concept_candidates["child"].lifecycle_status = "adopted"
        return {"proof": ["heldout"]}

    overlay, receipt, hit = cache.verify("local", state, revisions, "initial-panel", verify)
    assert not hit and state.unnamed_concept_candidates["child"].lifecycle_status == "proposed"
    overlay.unnamed_concept_candidates["child"].lifecycle_status = "rejected"
    receipt["proof"].clear()
    overlay, receipt, hit = cache.verify("local", state, revisions, "initial-panel", verify)
    assert hit and receipt == {"proof": ["heldout"]}
    assert overlay.unnamed_concept_candidates["child"].lifecycle_status == "adopted"

    assert not cache.verify("other", state, revisions, "initial-panel", verify)[2]
    revisions["old"] = 2
    assert not cache.verify("local", state, revisions, "initial-panel", verify)[2]
    # An unversioned payload correction still changes the exact scope.
    state.events_by_id["old"] = replace(state.events_by_id["old"], source="corrected")
    assert not cache.verify("local", state, revisions, "initial-panel", verify)[2]
    state.unnamed_concept_candidates["child"].supporting_event_ids = ["new"]
    assert not cache.verify("local", state, revisions, "initial-panel", verify)[2]
    state.unnamed_concept_candidates["parent"].structural_schema["target_role"] = "workpiece"
    assert not cache.verify("local", state, revisions, "initial-panel", verify)[2]
    assert not cache.verify("local", state, revisions, "new-panel", verify)[2]
    assert cache.verify("local", state, revisions, "new-panel", verify)[2]
    assert not cache.verify("local", state, None, "new-panel", verify)[2]
    assert not cache.verify("local", state, revisions, "new-panel", verify)[2]
    assert len(calls) == 9
