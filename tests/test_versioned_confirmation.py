from dataclasses import replace
import json

from experiments.confirmation_policy_evaluation import build_world
from experiments.permission_recovery_evaluation import read_protocol
from experiments.versioned_confirmation_evaluation import MANIFEST, build_stream, evaluate_world
from experiments.versioned_confirmation import ConfirmationLedger


def protocols():
    protocol = json.loads(MANIFEST.read_text())
    prior = read_protocol(MANIFEST.with_name(protocol["confirmation_manifest"]), protocol["confirmation_sha256"])
    probe = read_protocol(MANIFEST.with_name(prior["probe_manifest"]), prior["probe_sha256"])
    wide = read_protocol(MANIFEST.with_name(probe["wide_manifest"]), probe["wide_sha256"])
    previous = read_protocol(MANIFEST.with_name(wide["previous_manifest"]), wide["previous_sha256"])
    blind = read_protocol(MANIFEST.with_name(previous["blind_manifest"]), previous["blind_sha256"])
    base = read_protocol(MANIFEST.with_name(blind["base_manifest"]), blind["base_sha256"])
    return protocol, prior, wide, blind, base


def test_known_stale_and_conflicting_versions_cannot_vote():
    protocol, prior, wide, blind, base = protocols()
    scene = build_world(prior, wide, blind, base, "permit", dict(
        condition="required", seed=protocol["seeds"]["stale"]["required"], guard_position=1,
        reservation="suspect",
    ))
    offer, requests, _ = build_stream(scene, "stale", "required")
    old, = requests["first"]
    current, independent, duplicate = requests["second"]
    ledger = ConfirmationLedger(offer, scene.scope)
    assert ledger.ingest(old) == "stale"
    assert not ledger.decide(1).proof
    assert ledger.ingest(current) == "current"
    assert ledger.ingest(duplicate) == "stale"
    assert ledger.ingest(current) == "duplicate"
    assert not ledger.decide(2).proof
    clash = replace(current, pair=old.pair)
    assert ledger.ingest(clash) == "conflict"
    assert not ledger.decide(1).proof
    assert ledger.ingest(replace(current, revision=3)) == "current"
    assert ledger.ingest(independent) == "current"
    assert ledger.decide(2).status == "required"


def test_same_origin_cannot_satisfy_independent_confirmation():
    protocol, prior, wide, blind, base = protocols()
    scene = build_world(prior, wide, blind, base, "key", dict(
        condition="required", seed=protocol["seeds"]["shared"]["required"], guard_position=1,
        reservation="suspect",
    ))
    offer, requests, _ = build_stream(scene, "shared", "required")
    ledger = ConfirmationLedger(offer, scene.scope)
    for name in ("first", "second", "fresh"):
        for packet in requests[name]:
            ledger.ingest(packet)
    assert ledger.decide(1).status == "irrelevant"
    assert ledger.decide(2).status == "conflict"
    assert not ledger.decide(2).proof


def test_incomplete_correction_revokes_old_support_through_cold_restore():
    protocol, prior, wide, blind, base = protocols()
    result = evaluate_world(protocol, prior, wide, blind, base, "permit", "revised", "required",
                            protocol["seeds"]["revised"]["required"], 4)
    for arm in result["arms"]:
        before, revised, final = arm["stages"]
        assert ("a", 1, "origin_a") in before["proof"]
        assert revised["intake"] == ["current", "stale"]
        assert revised["proof"] == [] and revised["wrong_holds"] == 8
        assert ("a", 1, "origin_a") not in final["proof"]
        assert final["quality"]["solved"] == 24 and final["wrong_holds"] == 0
        assert final["fresh_purchased"] == (arm["policy"] == "independent")
