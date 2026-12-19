import json

from experiments.conjunctive_permission import (
    ConjunctionOffer, choose_conjunction_lookahead, choose_conjunction_offer, relearn_conjunction,
)
from experiments.permission_inference import infer_corrections
from experiments.permission_recovery_evaluation import read_protocol
from experiments.wide_permission_evaluation import MANIFEST, build_workload, run_world


def protocol_data():
    protocol = json.loads(MANIFEST.read_text())
    previous = read_protocol(MANIFEST.with_name(protocol["previous_manifest"]), protocol["previous_sha256"])
    blind = read_protocol(MANIFEST.with_name(previous["blind_manifest"]), previous["blind_sha256"])
    base = read_protocol(MANIFEST.with_name(blind["base_manifest"]), blind["base_sha256"])
    return protocol, blind, base


def test_two_steps_avoid_affordable_first_probe_that_cannot_finish():
    fixed = frozenset({"permission", "anchor"})
    guards = frozenset("abcd")
    hypotheses = [tuple(sorted(fixed | {guard})) for guard in sorted(guards)]
    offers = [ConjunctionOffer(i, fixed | set(left), fixed | (guards - set(left)), price)
              for i, (left, price) in enumerate([("a", 1), ("ab", 2), ("b", 2), ("d", 2)])]
    assert choose_conjunction_offer(offers, hypotheses, budget=4, targeted=True) == offers[0]
    assert choose_conjunction_lookahead(offers, hypotheses, budget=4, depth=2, max_offers=8) == offers[1]
    assert choose_conjunction_lookahead(offers, hypotheses, budget=4, depth=2, max_offers=3) == offers[0]
    assert choose_conjunction_lookahead(offers, hypotheses, budget=1, depth=2, max_offers=8) == offers[0]


def test_lower_width_withholds_even_when_given_the_resolving_observation():
    protocol, blind, base = protocol_data()
    case = protocol["worlds"][1]
    (_, _, _, _, _, _, history, scope, _, expected, initial, late, offers, outcomes) = build_workload(
        protocol, blind, base, "permit", case,
    )
    withdrawn = infer_corrections(history, [*initial, *late], minimum_pairs=2)[scope]
    limits = dict(minimum_pairs=2, maximum_predicates=12, inclusion_minimal=True)
    hypotheses = relearn_conjunction(history, [*initial, *late], scope, withdrawn, maximum_width=4, **limits)
    assert len(hypotheses.hypotheses) == 4
    assert {len(candidate) for candidate in hypotheses.hypotheses} == {4}
    evidence = [*initial, *late, *outcomes.values()]
    for offer in offers:
        assert outcomes[offer.id].comparable()
    decision = relearn_conjunction(history, evidence, scope, withdrawn, maximum_width=4, **limits)
    assert decision.hypotheses == (expected,)
    assert all(event.numeric_preconditions == {"energy": 5} and event.actor != event.target
               and event.actor_roles == ["operator"] and event.target_roles == ["device"]
               for event in decision.replacements)
    bounded = relearn_conjunction(history, evidence, scope, withdrawn, maximum_width=2, **limits)
    assert bounded.status == "conflict" and not bounded.replacements


def test_lookahead_recovers_and_serializes_three_condition_rule():
    protocol, blind, base = protocol_data()
    row = run_world(protocol, blind, base, "permit", protocol["worlds"][0])
    policies = {arm["policy"]: arm for arm in row["policies"]}
    lookup = policies["lookahead"]["stages"][-1]["metrics"]
    assert lookup["partial"]["quality"]["solved"] == 24
    assert policies["targeted"]["stages"][-1]["metrics"]["partial"]["quality"]["solved"] == 16
    assert policies["width_two"]["stages"][-1]["metrics"]["partial"]["quality"]["solved"] == 16
    assert policies["lookahead"]["observations"] == policies["width_two"]["observations"]
    assert lookup["partial"]["quality"]["snapshot_sha256"] == lookup["full"]["quality"]["snapshot_sha256"]
    assert not lookup["partial"]["quality"]["false_accepts"]
