import json

import pytest

from experiments.local_rule_ranking_evaluation import MANIFEST, run
from risa.evaluation.local_rule_ranking import LocalRuleRanking


def test_local_ranking_deduplicates_origins_and_decays_old_support():
    ranking = LocalRuleRanking(max_origins=2)
    for _ in range(10):
        ranking.observe("copied", "shared_origin", supported=True)
    ranking.observe("two_origins", "north", supported=True)
    ranking.observe("two_origins", "south", supported=True)
    ranking.observe("two_origins", "out_of_budget", supported=False)
    assert ranking.score("copied") == 1
    assert ranking.order(["copied", "two_origins", "unseen"]) == ["two_origins", "copied", "unseen"]

    ranking.observe("copied", "shared_origin", supported=False)
    ranking.observe("copied", "shared_origin", supported=True)
    assert ranking.score("copied") == 0
    ranking.advance(1)
    assert ranking.score("two_origins") == 1
    ranking.observe("copied", "shared_origin", supported=True)
    restored = LocalRuleRanking.from_dict(json.loads(json.dumps(ranking.to_dict())))
    assert restored.order(["two_origins", "copied"]) == ["two_origins", "copied"]
    restored.advance(20)
    assert restored.score("copied") == restored.score("two_origins") == 0
    with pytest.raises(ValueError):
        restored.advance(19)


def test_aliased_world_uses_a_matched_verification_budget():
    manifest = json.loads(MANIFEST.read_bytes())
    manifest["seeds"] = manifest["seeds"][:1]
    manifest["families"] = {"consume": manifest["families"]["consume"]}
    manifest["profiles"] = {"aliased": manifest["profiles"]["aliased"]}
    manifest["budgets"] = [2]
    arms = {row["policy"]: row["intervals"] for row in run(manifest)}
    assert all(phase["verification_labels"] == 14 for phases in arms.values() for phase in phases)
    assert [phase["counts"]["correct"] for phase in arms["local"]] == [6, 6, 6]
