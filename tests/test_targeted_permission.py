import json

from experiments.permission_acquisition import ObservationOffer, choose_observation
from experiments.permission_recovery_evaluation import read_protocol
from experiments.targeted_permission_evaluation import MANIFEST, run_world


def test_followup_uses_separation_per_cost_and_preserves_fixed_order():
    offers = [
        ObservationOffer(0, frozenset(("a", "b", "c")), 1),
        ObservationOffer(1, frozenset(("a",)), 2),
        ObservationOffer(2, frozenset(("b",)), 1),
        ObservationOffer(3, frozenset(("c",)), 1),
    ]
    assert choose_observation(offers, ("a", "b", "c"), budget=2, targeted=False) == offers[0]
    assert choose_observation(offers, ("a", "b", "c"), budget=2, targeted=True) == offers[2]
    assert choose_observation(offers, ("a", "c"), budget=1, targeted=True) == offers[3]
    assert choose_observation(offers[:2], ("a", "b"), budget=1, targeted=True) is None


def test_delayed_counterexample_revokes_only_dependent_repair_and_survives_reload():
    protocol = json.loads(MANIFEST.read_text())
    blind = read_protocol(MANIFEST.with_name(protocol["blind_manifest"]), protocol["blind_sha256"])
    base = read_protocol(MANIFEST.with_name(blind["base_manifest"]), blind["base_sha256"])
    result = run_world(protocol, blind, base, "permit", "informative",
                       protocol["seeds"]["informative"][0], 0)
    targeted = result["policies"][1]
    paid, before, after = targeted["stages"][-3:]
    assert paid["metrics"]["partial"]["quality"]["solved"] == 24
    assert before["metrics"]["partial"]["quality"]["false_accepts"] == 8
    assert after["metrics"]["partial"]["quality"]["false_accepts"] == 0
    assert after["metrics"]["partial"]["quality"]["solved"] == 16
    assert len(targeted["revoked_ids"]) >= 3
    assert set(after["excluded_ids"]) - set(before["excluded_ids"]) == set(targeted["revoked_ids"])
    assert sum(bool(d["witness_ids"]) for d in after["decisions"]) == 1
    assert after["metrics"]["partial"]["scopes"] == 1
    assert after["metrics"]["full"]["scopes"] == 2
    assert after["metrics"]["partial"]["visited"] < after["metrics"]["full"]["visited"]
    assert after["metrics"]["partial"]["quality"]["snapshot_sha256"] == after["metrics"]["full"]["quality"]["snapshot_sha256"]


def test_correlated_offers_spend_no_adaptive_budget():
    protocol = json.loads(MANIFEST.read_text())
    blind = read_protocol(MANIFEST.with_name(protocol["blind_manifest"]), protocol["blind_sha256"])
    base = read_protocol(MANIFEST.with_name(blind["base_manifest"]), blind["base_sha256"])
    result = run_world(protocol, blind, base, "key", "correlated",
                       protocol["seeds"]["correlated"][0], 0)
    fixed, targeted = result["policies"]
    assert targeted["acquisition_cost"] == 0
    assert fixed["acquisition_cost"] == 8
    assert len(fixed["stages"]) == len(targeted["stages"]) == 7
    for policy in (fixed, targeted):
        assert not policy["revoked_ids"]
        assert policy["stages"][-1]["metrics"]["partial"]["quality"]["solved"] == 8
