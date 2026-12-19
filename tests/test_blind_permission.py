from dataclasses import replace
import json

import pytest

from experiments.blind_permission_evaluation import MANIFEST, run_world
from experiments.permission_inference import MatchedAttempts, infer_corrections
from experiments.permission_recovery_evaluation import read_protocol
from risa.core.models import Event


def test_inference_uses_complete_matched_independent_readings_only():
    original = Event("old", 0, "a", "run", target="b", actor_roles=["operator"],
                     target_roles=["device"], preconditions=["ready", "red"],
                     observed_effects=["done"], numeric_preconditions={"energy": 1},
                     before_state_observed=True)

    def matched(number):
        yes = replace(original, id=f"s{number}", episode_id=f"e{number}", actor=f"a{number}", target=f"b{number}",
                      preconditions=[], observed_states_before=["ready", "green"])
        no = replace(yes, id=f"f{number}", observed_states_before=["ready", "red"],
                     transition_succeeded=False, observed_effects=[])
        return MatchedAttempts(yes, no, {"energy": 2}, {"energy": 2})

    first, second = matched(1), matched(2)

    def resolve(*pairs):
        return next(iter(infer_corrections([original], pairs, minimum_pairs=2).values()))

    assert resolve(first, first).status == "insufficient"
    assert resolve(first, replace(second, blocked_variables={"energy": 1})).status == "insufficient"
    assert resolve(first, replace(second, blocked=replace(second.blocked, before_state_observed=False))).status == "insufficient"
    assert resolve(first, replace(second, blocked=replace(second.blocked, target=second.blocked.actor))).status == "insufficient"
    with pytest.raises(ValueError, match="IDs"):
        resolve(first, replace(first, success=replace(first.success, observed_states_before=["ready"])))
    inferred = resolve(first, second)
    assert inferred.hypotheses == ("green",)
    assert inferred.excluded == ("old",)
    assert [event.preconditions for event in inferred.replacements] == [["green", "ready"]] * 2


def test_blind_repair_and_ambiguity_roundtrip():
    protocol = json.loads(MANIFEST.read_text())
    base = read_protocol(MANIFEST.with_name(protocol["base_manifest"]), protocol["base_sha256"])
    cases = {
        "clear": ([24], [8], "resolved"),
        "resolves": ([8, 24], [8, 16], "resolved"),
        "ambiguous": ([8, 8], [8, 16], "ambiguous"),
        "conflict": ([8, 8], [8, 16], "conflict"),
    }
    for scenario, (correct, observed, status) in cases.items():
        result = run_world(protocol, base, "permit", scenario, protocol["scenarios"][scenario][0], 0)
        assert result["baseline"]["false_accepts"] == 8
        stages = result["stages"]
        assert [s["metrics"]["partial"]["quality"]["solved"] for s in stages] == correct
        assert [s["observations"] for s in stages] == observed
        for stage in stages:
            delta, full = [stage["metrics"][name] for name in ("partial", "full")]
            if full["visited"]:
                assert delta["visited"] < full["visited"]
            else:
                assert delta["visited"] == 0
            assert delta["quality"]["snapshot_sha256"] == full["quality"]["snapshot_sha256"]
            assert delta["quality"]["false_accepts"] == 0
        assert {item["status"] for item in stages[-1]["correction"]} == {status}
        assert sum(len(item["invalidated_ids"]) for item in stages[-1]["correction"]) == 4
