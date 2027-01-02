import json

import pytest

from experiments.active_refutation_evaluation import (
    ALTERNATIVE, MANIFEST, Probe, Review, acquire, fixture, result_panel, select_probe, train, views,
)
from experiments.candidate_value_evaluation import compact


@pytest.mark.parametrize("profile, first, final", (
    ("delayed", "review", ALTERNATIVE),
    ("compensating", "incumbent", "incumbent"),
    ("noisy", "review", "incumbent"),
))
def test_contrast_needs_independent_evidence_to_replace_the_rule(profile, first, final):
    protocol = json.loads(MANIFEST.read_bytes())
    action, finish, other, reference_id, events = fixture(61231)
    state = train(events)
    models = views(state, action, finish)
    reference = state.events_by_id[reference_id]
    review = Review(reference, 2)
    menu = (Probe("ambient", False), Probe("contrast", True))
    selected, trace, calls = select_probe(models, action, 61231, 1, menu, guided=True)
    assert selected == menu[1] and calls == 8
    assert trace[1]["predicts"] == {ALTERNATIVE: [True, False], "incumbent": [True, True]}
    assert any(eid.endswith("_finish") for eid in trace[1]["support"][ALTERNATIVE])

    # The first two readings share their origin and cannot approve a change.
    for tick in (1, 2):
        review.observe(tick, acquire(profile, protocol, reference, tick, selected), paid=True)
    assert review.decision() == (first, ())
    assert review.settled is None
    saved = compact(review.snapshot())
    review = Review.restore(reference, 2, json.loads(saved))
    assert compact(review.snapshot()) == saved
    assert review.spent == 2

    for tick in (3, 4):
        review.observe(tick, acquire(profile, protocol, reference, tick, selected), paid=True)
    result, receipts = review.decision()
    assert result == final
    assert len({packet.origin for packet in receipts}) == 2
    quality, panel = result_panel(models, state, review, profile, 4, action, other, 61231)
    assert quality["false_accepts"] == quality["holds"] == 0
    assert panel["disputed"]["decision_version"] == (2 if profile == "delayed" else 1)
    assert panel["unaffected"]["status"] == "accept"
