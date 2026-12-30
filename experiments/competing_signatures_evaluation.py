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
from risa.engine.composer import _PrimitiveSearchMemo, compose_to_effect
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


def measure(model, contracts, actions, panel, *, enabled, _view_keys=None, audit_cases=None, primitive_searches=None):
    work = Counter()
    solved = false_accepts = invalid_plans = budget_returns = macro_solutions = 0
    correctness, results, false_flags = [], [], []
    query_cpu = 0.0
    # Reuse only within one baseline or one trial. Work in the audit digest
    # describes the logical panel, including its repeated views.
    readings = {}
    for index, (variant, case) in enumerate(panel):
        contract = contracts[variant]
        if _view_keys is not None and _view_keys[index] in readings:
            result, diagnostics = readings[_view_keys[index]]
        else:
            diagnostics = {}
            start = process_time()
            memo = primitive_searches[index] if primitive_searches is not None else None
            result = compose_to_effect(model, actions[0], contract["goal"], **case.query, _primitive_search_memo=memo,
                                       enable_candidate_concepts=enabled, search_diagnostics=diagnostics)
            query_cpu += process_time() - start
            if _view_keys is not None:
                readings[_view_keys[index]] = result, diagnostics
        work.update(diagnostics)
        accepted = bool(result.primitive_ids)
        audit_case = case if audit_cases is None else audit_cases.get(case.id, case)
        valid, macro = check_result(model, contract, actions, audit_case, result)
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


def validation_groups(model, panels, scene_ids, nuisance_states):
    """Group explicit views, allowing only declared nuisance states to vary."""
    seen = set(model.events_by_id)
    seen.update(event.episode_id for event in model.events_by_id.values())
    groups = {}
    for partition in ("development", "final"):
        panel = panels[partition]
        origins = scene_ids[partition]
        if len(origins) != len(panel) or not all(origins):
            raise ValueError("each view requires a scene ID")
        ids = [case.id for _, case in panel]
        if len(set(ids)) != len(ids) or not all(ids):
            raise ValueError("each view requires a distinct ID")
        evidence = set(ids).union(origins)
        if seen.intersection(evidence):
            raise ValueError("overlapping scene or view evidence")
        seen.update(evidence)
        signatures, indexes = {}, {}
        for index, ((variant, case), origin) in enumerate(zip(panel, origins)):
            query = dict(case.query)
            query["start_states"] = set(query["start_states"]) - nuisance_states
            signature = variant, case.control, query
            if signatures.setdefault(origin, signature) != signature:
                raise ValueError("views disagree on the underlying scene")
            indexes.setdefault(origin, []).append(index)
        groups[partition] = list(indexes.values())
    return groups


def scene_deltas(groups, trial, baseline):
    # A win requires a gain in every view. Never average away a regression.
    return [min(trial[i] - baseline[i] for i in group) for group in groups]


def validate(model, proposals, manifest, contracts, actions, panels, seed, make_trial, *,
             scene_ids=None, nuisance_states=frozenset(), reuse_views=False,
             reuse_baseline=False, diagnostics=None, reuse_primitive_search=False):
    policy = manifest["adoption"]
    groups = (validation_groups(model, panels, scene_ids, nuisance_states)
              if scene_ids is not None else None)
    keys = {}
    if reuse_views:
        if groups is None:
            raise ValueError("view reuse requires explicit scenes")
        # validation_groups checked all other fields. The planner reads
        # start_states as a set. Keep even the nuisance states in this key.
        for partition in groups:
            keys[partition] = [(origin, frozenset(case.query["start_states"]))
                               for origin, (_, case) in zip(scene_ids[partition], panels[partition])]
    if diagnostics is not None:
        diagnostics["planner_calls"] = 0
    validation = []
    trial_cpu = 0.0
    selected = proposals[:policy["candidates_per_world"]]
    # The trial view changes only adoption of the selected candidate. Long
    # sequences never enter the ordinary per-action candidate index.
    safe_reuse = (
        reuse_primitive_search and make_trial is candidate_evaluation_view and len(selected) > 1
        and all(model.unnamed_concept_candidates.get(item.id) is item
                and item.structural_schema.get("kind") in {"temporal_sequence", "relational_sequence"}
                for item in selected)
    )
    searches = {name: [_PrimitiveSearchMemo() for _ in panels[name]]
                for name in ("development", "final")} if safe_reuse else {}
    resamples = {} if len(selected) > 1 else None
    baselines = {}
    for proposal in selected:
        for index, partition in enumerate(("development", "final")):
            panel = panels[partition]
            start = process_time()
            probe = make_trial(model, proposal.id)
            trial_cpu += process_time() - start
            view_keys = keys.get(partition)
            memos = searches.get(partition)
            baseline = baselines.get(partition)
            calls = len(set(view_keys)) if reuse_views else len(panel)
            if baseline is None:
                baseline = measure(model, contracts, actions, panel, enabled=True, _view_keys=view_keys,
                                   primitive_searches=memos)
                if reuse_baseline:
                    baselines[partition] = baseline
                if diagnostics is not None:
                    diagnostics["planner_calls"] += calls
            if diagnostics is not None:
                diagnostics["planner_calls"] += calls
            trial = measure(probe, contracts, actions, panel, enabled=True, _view_keys=view_keys, primitive_searches=memos)
            after, before = trial["correctness"], baseline["correctness"]
            evidence = [case.id for _, case in panel]
            if groups is not None:
                after = scene_deltas(groups[partition], after, before)
                before = [0] * len(after)
                evidence.extend(scene_ids[partition])
            gain = sum(new - old for new, old in zip(after, before)) / len(after)
            lower, _ = _paired_bootstrap_interval(
                after, before, policy["bootstrap_samples"], seed + index,
                resamples=resamples,
            )
            added_errors = sum(new > old for new, old in zip(trial["false_flags"], baseline["false_flags"]))
            active = proposal.lifecycle_status == "adopted" and not proposal.dormant
            evaluate_unnamed_candidate(
                model, proposal.id, partition=partition, evaluation_event_ids=sorted(set(evidence)),
                prediction_delta=0, prediction_delta_ci_lower=0, composition_delta=gain,
                composition_delta_ci_lower=lower, minimum_gain=policy["minimum_gain"],
                false_generalization_delta=(added_errors + trial["invalid_plans"] + trial["over_budget"]) / len(panel),
            )
            # The planner's candidate index includes only active adopted plans.
            # An adoption or removal makes previous baseline results stale.
            if active != (proposal.lifecycle_status == "adopted" and not proposal.dormant):
                baselines.clear()
            payload = json.dumps([baseline["results"], trial["results"], baseline["work"], trial["work"]],
                                 sort_keys=True).encode()
            validation.append(dict(id=proposal.id, partition=partition, status=proposal.lifecycle_status,
                                   gain=gain, lower=lower, digest=sha256(payload).hexdigest()))
            if proposal.lifecycle_status == "rejected":
                break
    if diagnostics is not None:
        diagnostics["primitive_search_hits"] = sum(memo.hits for panel in searches.values() for memo in panel)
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
