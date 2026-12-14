"""Evaluate sparsely observed, competing signatures with the same action names."""
from collections import Counter
from copy import deepcopy
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
import random
from time import process_time

from experiments.discovered_plan_evaluation import (
    Case, chain_proposals, check_result, compare_roundtrip, training,
)
from experiments.independent_growth_evaluation import factorized_table
from experiments.temporal_candidate_evaluation import _paired_bootstrap_interval
from risa.core.state import RisaState
from risa.engine.candidate_discovery import (
    candidate_evaluation_view, evaluate_unnamed_candidate, rebuild_candidate_inference_index,
)
from risa.engine.composer import compose_to_effect
from risa.engine.long_candidate_discovery import discover_long_candidates
from risa.engine.runtime import TrainingOptions, train_events

MANIFEST = Path(__file__).with_name("g3_competing_signatures_manifest.json")
OPTIONS = TrainingOptions(enable_metabolism=False, enable_replay=False, enable_adaptation=False)


def contract_for_variant(base, variant, viable, rule):
    def local(state):
        return state if state == base["goal"] or not rule["local_intermediate_states"] else f"v{variant}_{state}"

    steps = [
        {
            **step,
            "requires": [local(state) for state in step["requires"]],
            "effects": [local(state) for state in step["effects"]],
            "consumes": [local(state) for state in step.get("consumes", [])],
            "updates": {name: local(state) for name, state in step.get("updates", {}).items()},
        }
        for step in base["steps"]
    ]
    # Group membership remains local to the signature, while action IDs,
    # role pairs and the ultimate goal are shared across competing variants.
    for step in steps:
        step["updates"] = {f"v{variant}_{name}": value for name, value in step["updates"].items()}
    steps[0]["requires"].append(f"badge_{variant}")
    surcharge = variant * rule["first_step_energy_increment_per_variant"]
    steps[0]["energy_min"] += surcharge
    steps[0]["delta"] -= surcharge
    return {
        **base,
        "steps": steps,
        "start_states": steps[0]["requires"],
        "fragments": [[i, i + 1] for i in range(len(steps) - 1)
                      if viable or i != rule["nonviable_missing_edge"]],
    }


def make_panel(manifest, contracts, viable_variants, world, partition):
    panel = []
    for offset, variant in enumerate(viable_variants):
        contract = contracts[variant]
        for repeat in range(manifest["queries_per_signature_and_control"]):
            for control in manifest["controls"]:
                actor = f"{partition}_{world}_{variant}_{repeat}_{control}"
                states = list(contract["start_states"])
                if control == "lost_state":
                    states.pop()
                elif control == "signature_conflict":
                    other = viable_variants[(offset + 1) % len(viable_variants)]
                    states[-1] = f"badge_{other}"
                panel.append((variant, Case(f"label_{actor}", control, dict(
                    actor=actor, target=actor if control == "identity" else f"target_{actor}",
                    actor_roles=["visitor" if control == "role" else "operator"],
                    target_roles=["device"], start_states=states,
                    start_variables={"energy": 0 if control == "energy" else contract["valid_energy"] + repeat % 2},
                    max_steps=len(contract["steps"]) - (control == "budget"),
                ))))
    return panel


def measure(model, contracts, actions, panel, *, enabled):
    work = Counter()
    solved = false_accepts = invalid_plans = budget_returns = macro_solutions = 0
    correctness, results, false_flags = [], [], []
    query_cpu = 0.0
    for variant, case in panel:
        contract = contracts[variant]
        diagnostics = {}
        start = process_time()
        result = compose_to_effect(model, actions[0], contract["goal"], **case.query,
                                   enable_candidate_concepts=enabled, search_diagnostics=diagnostics)
        query_cpu += process_time() - start
        work.update(diagnostics)
        accepted = bool(result.primitive_ids)
        valid, macro = check_result(model, contract, actions, case, result)
        if accepted and case.control == "valid" and valid:
            # The independent replay verifies state/energy and path. Check the
            # actual witness at every step against this variant's full signature.
            candidate = model.unnamed_concept_candidates[result.supporting_paths[0][0]] if macro else None
            for action, step, primitive_id in zip(actions, contract["steps"], result.primitive_ids):
                ids = (candidate.supporting_event_ids if macro
                       else model.structural_primitives[primitive_id].evidence_event_ids)
                if not any(
                    event.action == action
                    and set(event.preconditions) == set(step["requires"])
                    and set(event.observed_effects) == set(step["effects"])
                    and set(event.consumed_states) == set(step["consumes"])
                    and event.state_group_updates == step["updates"]
                    and event.numeric_preconditions == {"energy": step["energy_min"]}
                    and event.state_variable_deltas.get("energy", 0) == step["delta"]
                    for event in (model.events_by_id[event_id] for event_id in ids)
                ):
                    valid = False
                    break
        positive = case.control == "valid"
        solved += positive and valid
        macro_solutions += positive and valid and macro
        invalid_plans += positive and accepted and not valid
        wrong_accept = not positive and case.control != "budget" and accepted
        false_accepts += wrong_accept
        budget_returns += case.control == "budget" and accepted
        false_flags.append(int(wrong_accept))
        correctness.append(int(valid if positive else not accepted))
        results.append(result.to_dict())
    return dict(solved=solved, macro_solutions=macro_solutions, correctness=correctness,
                false_accepts=false_accepts, false_flags=false_flags, invalid_plans=invalid_plans,
                over_budget=budget_returns, query_cpu=query_cpu, work=dict(work), results=results)


def full_copy_trial(model, candidate_id):
    trial = deepcopy(model)
    trial.unnamed_concept_candidates[candidate_id].lifecycle_status = "adopted"
    rebuild_candidate_inference_index(trial)
    return trial


def validate(model, proposals, manifest, contracts, actions, panels, seed, make_trial):
    policy = manifest["adoption"]
    validation = []
    trial_cpu = 0.0
    selected = proposals[:policy["candidates_per_world"]]
    resamples = {} if len(selected) > 1 else None
    for proposal in selected:
        for index, partition in enumerate(("development", "final")):
            panel = panels[partition]
            start = process_time()
            probe = make_trial(model, proposal.id)
            trial_cpu += process_time() - start
            baseline = measure(model, contracts, actions, panel, enabled=True)
            trial = measure(probe, contracts, actions, panel, enabled=True)
            gain = sum(new - old for new, old in zip(trial["correctness"], baseline["correctness"])) / len(panel)
            lower, _ = _paired_bootstrap_interval(
                trial["correctness"], baseline["correctness"], policy["bootstrap_samples"], seed + index,
                resamples=resamples,
            )
            added_errors = sum(new > old for new, old in zip(trial["false_flags"], baseline["false_flags"]))
            evaluate_unnamed_candidate(
                model, proposal.id, partition=partition, evaluation_event_ids=[case.id for _, case in panel],
                prediction_delta=0, prediction_delta_ci_lower=0, composition_delta=gain,
                composition_delta_ci_lower=lower, minimum_gain=policy["minimum_gain"],
                false_generalization_delta=(added_errors + trial["invalid_plans"] + trial["over_budget"]) / len(panel),
            )
            payload = json.dumps([baseline["results"], trial["results"], baseline["work"], trial["work"]],
                                 sort_keys=True).encode()
            validation.append(dict(id=proposal.id, partition=partition, status=proposal.lifecycle_status,
                                   gain=gain, lower=lower, digest=sha256(payload).hexdigest()))
            if proposal.lifecycle_status == "rejected":
                break
    return validation, trial_cpu


def evaluate_world(manifest, family, base, seed, width, make_trial):
    world = f"{family}_{seed}_{width}"
    rng = random.Random(seed)
    actions = [f"{family}_{label}" for label in rng.sample(range(100, 1000), len(base["steps"]))]
    viable = sorted(rng.sample(range(width), manifest["viable_signatures"]))
    contracts = [contract_for_variant(base, variant, variant in viable, manifest["variant_rule"])
                 for variant in range(width)]
    events = []
    for variant, contract in enumerate(contracts):
        for event in training(contract, actions, f"{world}_{variant}", manifest["observations_per_pair"]):
            event.timestamp = len(events) + 1
            events.append(event)
    off = train_events(RisaState(), events, OPTIONS)
    table = factorized_table(off)
    on = train_events(RisaState(), deepcopy(events), OPTIONS)
    on.enable_long_candidate_discovery = True
    start = process_time()
    discovered = discover_long_candidates(on, {})
    discovery_cpu = process_time() - start
    on.unnamed_concept_candidates.update(discovered)
    proposals = chain_proposals(on)
    panels = {partition: make_panel(manifest, contracts, viable, world, partition)
              for partition in ("development", "final", "measurement")}
    seen = {item for event in events for item in (event.id, event.actor, event.target)}
    for cases in panels.values():
        identities = {item for _, case in cases for item in (case.id, case.query["actor"], case.query["target"])}
        assert not seen & identities
        seen.update(identities)
    start = process_time()
    validation, trial_cpu = validate(on, proposals, manifest, contracts, actions, panels, seed, make_trial)
    validation_cpu = process_time() - start
    arms = {}
    for name, model in (("on", on), ("off", off), ("execution_off", on), ("table", table)):
        arms[name] = compare_roundtrip(model, partial(
            measure, contracts=contracts, actions=actions, panel=panels["measurement"],
            enabled=name == "on",
        ))
    assert arms["off"]["results"] == arms["execution_off"]["results"]
    return dict(family=family, seed=seed, width=width, training_events=len(events),
                proposals=len(proposals), adopted=sum(item.lifecycle_status == "adopted" for item in proposals),
                discovery_cpu=discovery_cpu, validation_cpu=validation_cpu, trial_cpu=trial_cpu,
                validation=validation, arms=arms)


def evaluate(manifest, make_trial=candidate_evaluation_view):
    return [
        evaluate_world(manifest, family, base, seed, width, make_trial)
        for family, base in manifest["families"].items()
        for seed in manifest["seed_worlds"]
        for width in manifest["world_widths"]
    ]


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--full-copy", action="store_true", help="Copy the full state for each adoption trial.")
    args = parser.parse_args()
    manifest = json.loads(MANIFEST.read_text())
    trial = full_copy_trial if args.full_copy else candidate_evaluation_view
    args.output.write_text(json.dumps(evaluate(manifest, trial), sort_keys=True) + "\n")
