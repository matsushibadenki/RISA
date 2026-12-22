import json

from experiments.hidden_prerequisite_probe import MANIFEST, evaluate


def test_independent_intervention_exposes_hidden_prerequisite():
    protocol = json.loads(MANIFEST.read_text())
    protocol["seeds"] = protocol["seeds"][:1]
    protocol["guard_position"] = protocol["guard_position"][:1]
    for row in evaluate(protocol):
        unconfirmed, repeated, intervention = row["variants"]
        assert unconfirmed["hypotheses"] == repeated["hypotheses"]
        assert len(intervention["hypotheses"][0]) == len(unconfirmed["hypotheses"][0]) + 1
        assert repeated["extra_pairs"] == intervention["extra_pairs"] == 1
        assert unconfirmed["quality"]["false_accepts"] == repeated["quality"]["false_accepts"] == 8
        assert intervention["quality"]["false_accepts"] == intervention["quality"]["invalid_plans"] == 0
        assert intervention["quality"]["solved"] == 24
