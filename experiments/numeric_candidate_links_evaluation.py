"""Locate dependencies lost between observed pairs, long-chain discovery and adoption."""
import argparse
from copy import deepcopy
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
import random
from time import process_time

from experiments.competing_signatures_evaluation import OPTIONS, make_panel, measure, validate
from experiments.discovered_plan_evaluation import chain_proposals, compare_roundtrip, training
from experiments.independent_growth_evaluation import factorized_table
from experiments.plan_payback_evaluation import comparable_payload
from risa.core.state import RisaState
from risa.engine.candidate_discovery import candidate_evaluation_view
from risa.engine.long_candidate_discovery import discover_long_candidates
from risa.engine.runtime import train_events

MANIFEST = Path(__file__).with_name("g3_numeric_candidate_links_manifest.json")


def contract_for_condition(template, condition):
    contract = deepcopy(template)
    steps = contract["steps"]
    link = contract["resource_link_step"]
    contract["fragments"] = [[i, i + 1] for i in range(len(steps) - 1)]
    for step in steps:
        step.setdefault("updates", {})
        step.setdefault("consumes", [])
    if condition == "state_and_resource":
        steps[link]["requires"].append(template["preceding_effect"])
    elif condition == "no_net_gain":
        for step in steps[:link]:
            step["delta"] = 0
    elif condition != "resource_only":
        raise ValueError(condition)
    return contract


def evaluate_world(protocol, config, family, template, seed, condition):
    world = f"numeric_{family}_{seed}_{condition}"
    contract = contract_for_condition(template, condition)
    actions = [f"{family}_{label}" for label in random.Random(seed).sample(range(100, 1000), len(contract["steps"]))]
    events = training(contract, actions, world, protocol["observations_per_pair"])
    model = train_events(RisaState(), events, OPTIONS)
    table = factorized_table(model)
    panels = {name: make_panel(config, [contract], [0], world, name)
              for name in ("development", "final", "measurement")}
    seen = {item for event in events for item in (event.id, event.actor, event.target)}
    for cases in panels.values():
        identities = {item for _, case in cases for item in (case.id, case.query["actor"], case.query["target"])}
        assert not seen.intersection(identities)
        seen.update(identities)

    arms = {}
    for arm in ("existing", "numeric", "table"):
        state = table if arm == "table" else deepcopy(model)
        discovery_cpu = validation_cpu = 0.0
        diagnostics, validation, complete = {}, [], []
        if arm != "table":
            state.enable_long_candidate_discovery = True
            state.enable_numeric_candidate_links = arm == "numeric"
            start = process_time()
            proposals = discover_long_candidates(state, {}, diagnostics=diagnostics)
            discovery_cpu = process_time() - start
            state.unnamed_concept_candidates.update(proposals)
            complete = [
                candidate.id for candidate in chain_proposals(state)
                if [step["action"] for step in candidate.structural_schema["steps"]] == actions
            ]
            # Rank exactly as in earlier studies. Complete-path coverage is
            # scored separately and never determines which candidate to test.
            start = process_time()
            validation, _ = validate(
                state, chain_proposals(state), config, [contract], actions, panels,
                seed, candidate_evaluation_view,
            )
            validation_cpu = process_time() - start
        metrics = compare_roundtrip(state, partial(
            measure, contracts=[contract], actions=actions, panel=panels["measurement"], enabled=arm != "table",
        ))
        assert not any(metrics[key] for key in ("false_accepts", "over_budget", "invalid_plans"))
        arms[arm] = dict(
            diagnostics=diagnostics, complete=complete, validation=validation,
            discovery_cpu=discovery_cpu, validation_cpu=validation_cpu, **metrics,
        )
    return dict(family=family, seed=seed, condition=condition, arms=arms)


def evaluate(protocol):
    raw = MANIFEST.with_name(protocol["base_manifest"]).read_bytes()
    if sha256(raw).hexdigest() != protocol["base_sha256"]:
        raise ValueError("Unexpected competing-signature protocol revision")
    config = json.loads(raw)
    config["adoption"] = protocol["adoption"]
    config["queries_per_signature_and_control"] = protocol["queries_per_signature_and_control"]
    config["controls"].remove("signature_conflict")
    return [
        evaluate_world(protocol, config, family, template, seed, condition)
        for family, template in protocol["families"].items()
        for seed in protocol["seeds"]
        for condition in protocol["conditions"]
    ]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    if args.compare:
        first, second = [json.loads(path.read_text()) for path in (args.report, args.compare)]
        if comparable_payload(first) != comparable_payload(second):
            raise ValueError("Reports differ in results, work or snapshots")
        print("Complete results, evidence, work and snapshot digests match.")
    else:
        rows = evaluate(json.loads(MANIFEST.read_text()))
        args.report.write_text(json.dumps(rows, sort_keys=True) + "\n")
