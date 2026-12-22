from dataclasses import replace
import json

from experiments.confirmation_policy_evaluation import MANIFEST, build_world, evaluate_world
from experiments.permission_recovery_evaluation import read_protocol
from experiments.prerequisite_confirmation import (
    ConfirmationOffer, choose_confirmation, classify_confirmation, outstanding_conditions,
)


def protocols():
    protocol = json.loads(MANIFEST.read_text())
    probe = read_protocol(MANIFEST.with_name(protocol["probe_manifest"]), protocol["probe_sha256"])
    wide = read_protocol(MANIFEST.with_name(probe["wide_manifest"]), probe["wide_sha256"])
    previous = read_protocol(MANIFEST.with_name(wide["previous_manifest"]), wide["previous_sha256"])
    blind = read_protocol(MANIFEST.with_name(previous["blind_manifest"]), previous["blind_sha256"])
    base = read_protocol(MANIFEST.with_name(blind["base_manifest"]), blind["base_sha256"])
    return protocol, wide, blind, base


def test_confirmation_respects_observability_and_rejects_mismatched_pairs():
    protocol, wide, blind, base = protocols()
    scene = build_world(protocol, wide, blind, base, "permit", protocol["worlds"][0])
    distractor, suspect = scene.offers
    original = scene.discovery[0][0].success
    assert outstanding_conditions(scene.offers, [original]) == {"suspect"}
    assert choose_confirmation(scene.offers, {"suspect"}, 1) == suspect
    hidden = ConfirmationOffer("suspect", suspect.signal, False, 1)
    assert outstanding_conditions((hidden,), [replace(original, observed_states_before=[])]) == {"suspect"}
    assert choose_confirmation((hidden, distractor), {"suspect"}, 2) is None
    assert classify_confirmation(distractor, scene.observations["distractor"], scene.scope) == "irrelevant"
    pair = scene.observations["suspect"]
    assert classify_confirmation(suspect, pair, scene.scope) == "required"
    changed = replace(pair, blocked_variables={"energy": 0})
    assert classify_confirmation(suspect, changed, scene.scope) == "inconclusive"


def test_automatic_confirmation_separates_learned_rules_from_fixed_rules():
    protocol, wide, blind, base = protocols()
    report = evaluate_world(protocol, wide, blind, base, "permit", protocol["worlds"][0])
    by_mode = {(row["source"], row["policy"]): row for row in report["arms"]}
    learned = by_mode["learned", "automatic"]
    authored = by_mode["authored", "automatic"]
    unsafe = by_mode["learned", "none"]
    assert learned["status"] == "resolved" and learned["quality"]["solved"] == 24
    assert authored["status"] == "withheld" and authored["quality"]["solved"] == 16
    assert unsafe["quality"]["false_accepts"] == 8
    assert learned["quality"]["false_accepts"] == authored["quality"]["false_accepts"] == 0
    assert learned["followup_units"] == 1 < unsafe["followup_units"]


def test_unobservable_condition_withholds_under_the_same_visible_query():
    protocol, wide, blind, base = protocols()
    case = next(case for case in protocol["worlds"] if case["condition"] == "unobservable")
    report = evaluate_world(protocol, wide, blind, base, "key", case)
    for arm in report["arms"]:
        if arm["policy"] == "none":
            assert arm["quality"]["false_accepts"] == 8
        else:
            assert arm["quality"]["false_accepts"] == 0 and arm["status"] == "withheld"
    assert all(row["followup_units"] == 0 for row in report["arms"] if row["policy"] == "automatic")
