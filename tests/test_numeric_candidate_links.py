import json

from experiments.competing_signatures_evaluation import OPTIONS
from experiments.discovered_plan_evaluation import training
from experiments.numeric_candidate_links_evaluation import MANIFEST, contract_for_condition, evaluate
from risa.core.state import RisaState
from risa.engine.long_candidate_discovery import discover_long_candidates
from risa.engine.runtime import train_events


def test_resource_links_recover_observed_chains_and_survive_restore():
    protocol = json.loads(MANIFEST.read_text())
    protocol["seeds"] = protocol["seeds"][:1]
    for row in evaluate(protocol):
        arms = row["arms"]
        assert arms["table"]["solved"] == 8
        assert all(result["false_accepts"] == 0 for result in arms.values())
        condition = row["condition"]
        assert arms["numeric"]["solved"] == (0 if condition == "no_net_gain" else 8)
        assert arms["existing"]["solved"] == (8 if condition == "state_and_resource" else 0)
        numeric, existing = arms["numeric"]["diagnostics"], arms["existing"]["diagnostics"]
        assert numeric["observed_edges"] == existing["observed_edges"]
        assert bool(numeric["numeric_link_extensions"]) == (condition == "resource_only")


def test_numeric_links_require_net_gain_after_consumption():
    protocol = json.loads(MANIFEST.read_text())
    contract = contract_for_condition(protocol["families"]["key"], "resource_only")
    contract["steps"][1]["delta"] = -contract["steps"][0]["delta"]
    actions = [f"action_{index}" for index in range(len(contract["steps"]))]
    events = training(contract, actions, "canceled", 1)
    state = train_events(RisaState(enable_numeric_candidate_links=True), events, OPTIONS)
    proposals = discover_long_candidates(state, {})
    assert not any(
        [step["action"] for step in candidate.structural_schema["steps"]] == actions
        for candidate in proposals.values()
    )
