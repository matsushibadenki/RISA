from dataclasses import replace
import json

from experiments.conjunctive_permission import ConjunctionOffer, choose_conjunction_offer, relearn_conjunction
from experiments.conjunctive_permission_evaluation import MANIFEST, prepare_world, run_world
from experiments.permission_inference import infer_corrections
from experiments.permission_recovery_evaluation import read_protocol


def load_protocol():
    protocol = json.loads(MANIFEST.read_text())
    blind = read_protocol(MANIFEST.with_name(protocol["blind_manifest"]), protocol["blind_sha256"])
    base = read_protocol(MANIFEST.with_name(blind["base_manifest"]), blind["base_sha256"])
    return protocol, blind, base


def test_observation_choice_tests_the_entire_conjunction():
    hypotheses = [("permission", "a"), ("permission", "b"), ("permission", "c")]
    missing_permission = ConjunctionOffer(0, frozenset(("a", "b")), frozenset(("c",)), 1)
    expensive = ConjunctionOffer(1, frozenset(("permission", "a", "b")),
                                  frozenset(("permission", "c")), 2)
    cheap = ConjunctionOffer(2, frozenset(("permission", "a")),
                             frozenset(("permission", "b", "c")), 1)
    offers = [missing_permission, expensive, cheap]
    assert choose_conjunction_offer(offers, hypotheses, budget=2, targeted=False) == missing_permission
    assert choose_conjunction_offer(offers, hypotheses, budget=2, targeted=True) == cheap
    assert choose_conjunction_offer(offers[:1], hypotheses, budget=2, targeted=True) is None


def test_conjunction_remains_unresolved_without_a_comparable_contrast():
    protocol, blind, base = load_protocol()
    result = prepare_world(protocol, blind, base, "permit", "informative", 99233, 0)
    _, _, _, history, scope, guard, permission, _, initial, late, menu, outcomes, _, _ = result
    withdrawn = infer_corrections(history, [*initial, late], minimum_pairs=2)[scope]
    limits = dict(minimum_pairs=2, maximum_width=2, maximum_predicates=12)
    prior = relearn_conjunction(history, [*initial, late], scope, withdrawn, **limits)
    assert prior.status == "ambiguous" and len(prior.hypotheses) == 3
    chosen = next(offer for offer in menu if offer.left == {permission, guard})
    trial = outcomes[chosen.id]
    invalid = replace(trial, blocked_variables={"energy": -1})
    assert relearn_conjunction(history, [*initial, late, invalid], scope, withdrawn, **limits) == prior
    after = relearn_conjunction(history, [*initial, late, trial], scope, withdrawn, **limits)
    assert after.hypotheses == (tuple(sorted((permission, guard))),)
    assert after.status == "resolved" and after.excluded == withdrawn.excluded
    assert all(event.numeric_preconditions == {"energy": 5} and event.actor != event.target
               for event in after.replacements)
    assert all(event.actor_roles == ["operator"] and event.target_roles == ["device"]
               for event in after.replacements)


def test_conjunctive_recovery_restores_guarded_plans_in_both_builders():
    protocol, blind, base = load_protocol()
    world = run_world(protocol, blind, base, "key", "mixed", protocol["seeds"]["mixed"][0], 0)
    fixed, targeted = world["policies"]
    for policy in (fixed, targeted):
        revoked = policy["stages"][1]
        final = policy["stages"][-1]
        assert revoked["metrics"]["partial"]["quality"]["solved"] == 16
        delta, reference = [final["metrics"][arm]["quality"] for arm in ("partial", "full")]
        assert delta["snapshot_sha256"] == reference["snapshot_sha256"]
        assert delta["results"] == reference["results"]
        assert not (delta["false_accepts"] or delta["invalid_plans"] or delta["over_budget"])
    assert fixed["stages"][-1]["metrics"]["partial"]["quality"]["solved"] == 16
    assert targeted["stages"][-1]["metrics"]["partial"]["quality"]["solved"] == 24
    assert world["controls"]["late_resource"] == world["controls"]["target_role"] == 8
