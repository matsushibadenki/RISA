"""Compare learned temporal proposals against independent no-discovery and table arms."""
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
import random
from tempfile import TemporaryDirectory
from time import process_time

from experiments.independent_growth_evaluation import factorized_table
from experiments.temporal_candidate_evaluation import _paired_bootstrap_interval
from risa.core.models import Event, StateVariableSpec
from risa.core.state import RisaState
from risa.engine.candidate_discovery import (
    OBSERVED_TRANSITION_CHAIN, evaluate_unnamed_candidate, rebuild_candidate_inference_index,
)
from risa.engine.composer import compose_to_effect
from risa.engine.long_candidate_discovery import (
    MAX_EXPANDED_PREFIXES, MAX_PROPOSALS, MAX_STEPS, MIN_STEPS,
)
from risa.engine.persistence import load_state, save_state
from risa.engine.runtime import TrainingOptions, train_events

MANIFEST = Path(__file__).with_name("g3_discovered_plans_manifest.json")


@dataclass
class Case:
    id: str
    control: str
    query: dict


def training(contract, actions, world_id, repeats):
    events = []
    for edge, fragment in enumerate(contract["fragments"]):
        for repeat in range(repeats):
            actor = f"train_{world_id}_{edge}_{repeat}"
            for index in fragment:
                step = contract["steps"][index]
                events.append(Event(
                    id=f"{actor}_{index}", timestamp=len(events) + 1, episode_id=actor,
                    source=f"source_{(edge + repeat) % 2}",
                    actor=actor, target=f"target_{actor}", actor_roles=["operator"], target_roles=["device"],
                    action=actions[index], preconditions=step["requires"],
                    observed_states_before=step["requires"], before_state_observed=True,
                    observed_effects=step["effects"], consumed_states=step.get("consumes", []),
                    state_group_updates=step.get("updates", {}),
                    numeric_preconditions={"energy": step["energy_min"]},
                    state_variable_deltas={"energy": step["delta"]} if step["delta"] else {},
                    state_variable_specs={"energy": StateVariableSpec("unit", 0, contract["max_energy"])},
                ))
    return events


def panel(manifest, contract, world_id, partition):
    cases = []
    for repeat in range(manifest["partition_repeats"]):
        for control in manifest["controls"]:
            actor = f"{partition}_{world_id}_{repeat}_{control}"
            cases.append(Case(f"label_{actor}", control, dict(
                actor=actor, target=actor if control == "identity" else f"target_{actor}",
                actor_roles=["observer" if control == "role" else "operator"], target_roles=["device"],
                start_states=[] if control == "state" else contract["start_states"],
                start_variables={"energy": contract["low_energy"] if control == "energy" else
                                 contract["valid_energy"] + repeat % 2},
                max_steps=len(contract["steps"]) - (control == "budget"),
            )))
    return cases


def replay_valid(contract, actions, query, order):
    """Check a concrete path against the fixed rule contract independently."""
    if (not order or order[0] != actions[0] or query["actor"] == query["target"]
            or query["actor_roles"] != ["operator"] or query["target_roles"] != ["device"]
            or len(order) > query["max_steps"] or len(order) != len(set(order))):
        return None
    steps = contract["steps"]
    groups = {}
    for step in steps:
        for group, value in step.get("updates", {}).items():
            groups.setdefault(group, set()).add(value)
    edges = {(actions[i], actions[j]) for i, j in contract["fragments"]}
    state, energy = set(query["start_states"]), query["start_variables"]["energy"]
    removed_all = set()
    for position, action in enumerate(order):
        if action not in actions or (position and (order[position - 1], action) not in edges):
            return None
        step = steps[actions.index(action)]
        if not set(step["requires"]).issubset(state) or energy < step["energy_min"]:
            return None
        energy += step["delta"]
        if not 0 <= energy <= contract["max_energy"]:
            return None
        removed = set(step.get("consumes", []))
        for group, value in step.get("updates", {}).items():
            removed |= groups[group] - {value}
        state.difference_update(removed)
        state.update(step["effects"])
        removed_all.update(removed)
    if contract["goal"] not in step["effects"]:
        return None
    return state, energy, removed_all, step, removed


def chain_proposals(model):
    return [candidate for candidate in model.unnamed_concept_candidates.values()
            if candidate.derivation_type == OBSERVED_TRANSITION_CHAIN]


def check_result(model, contract, actions, case, result):
    if not result.primitive_ids:
        return False, False
    action_paths = [path for path in result.supporting_paths if "precedes" not in path]
    order = [part.removeprefix("process:") for path in action_paths for part in path
             if part.startswith("process:")]
    replay = replay_valid(contract, actions, case.query, order)
    if replay is None or len(order) != len(result.primitive_ids):
        return False, False
    state, energy, removed_all, final_step, removed = replay
    macro = result.primitive_ids[0].startswith("derived:")
    candidates = model.unnamed_concept_candidates
    if macro:
        candidate = candidates.get(action_paths[0][0])
        if candidate is None:
            return False, False
        events = [model.events_by_id[event_id] for event_id in candidate.supporting_event_ids]
        by_episode = {}
        for event in events:
            by_episode.setdefault(event.episode_id, []).append(event)
        observed_edges = set()
        for episode in by_episode.values():
            ordered = sorted(episode, key=lambda event: (event.timestamp, event.id))
            observed_edges.update((first.action, second.action) for first, second in zip(ordered, ordered[1:]))
        if not set(zip(order, order[1:])).issubset(observed_edges):
            return False, False
        expected_added = state - set(case.query["start_states"])
        expected_removed = removed_all
        delta = energy - case.query["start_variables"]["energy"]
    else:
        for action, primitive_id in zip(order, result.primitive_ids):
            primitive = model.structural_primitives.get(primitive_id)
            if primitive is None or not any(
                model.events_by_id[event_id].action == action for event_id in primitive.evidence_event_ids
            ):
                return False, False
        expected_added = set(final_step["effects"])
        expected_removed = removed
        delta = final_step["delta"]
    exact = (
        result.target_effect == contract["goal"]
        and result.resulting_variables == {"energy": energy}
        and result.variable_deltas == ({"energy": delta} if delta else {})
        and result.added_states == sorted(expected_added)
        and result.removed_states == sorted(expected_removed)
    )
    return exact, macro and exact


def measure(model, contract, actions, cases, *, enabled):
    work = Counter()
    results, correctness, false_accepts = [], [], []
    solved = macro_solutions = invalid_plans = over_budget = 0
    query_cpu = 0.0
    for case in cases:
        diagnostics = {}
        start = process_time()
        result = compose_to_effect(model, actions[0], contract["goal"], **case.query,
                                   enable_candidate_concepts=enabled, search_diagnostics=diagnostics)
        query_cpu += process_time() - start
        work.update(diagnostics)
        valid, macro = check_result(model, contract, actions, case, result)
        accepted = bool(result.primitive_ids)
        invalid_plans += accepted and not valid
        if case.control == "valid":
            solved += valid
            macro_solutions += macro
            correctness.append(int(valid))
        else:
            correctness.append(int(not accepted))
            if case.control == "budget":
                over_budget += accepted
            else:
                false_accepts.append(int(accepted))
        results.append(result.to_dict())
    return dict(solved=solved, macro_solutions=macro_solutions, correctness=correctness,
                false_accepts=false_accepts, invalid_plans=invalid_plans, over_budget=over_budget,
                query_cpu=query_cpu, work=dict(work), results=results)


def compare_roundtrip(model, run):
    metrics = run(model)
    with TemporaryDirectory() as directory:
        path = Path(directory) / "state.json"
        start = process_time()
        save_state(model, directory)
        save_cpu = process_time() - start
        before = path.read_bytes()
        start = process_time()
        restored = load_state(directory)
        restore_cpu = process_time() - start
        cold = run(restored)
        assert metrics["results"] == cold["results"] and metrics["work"] == cold["work"]
        assert [candidate.to_dict() for candidate in chain_proposals(model)] == [
            candidate.to_dict() for candidate in chain_proposals(restored)
        ]
        save_state(restored, directory)
        assert before == path.read_bytes()
    return dict(metrics, save_cpu=save_cpu, restore_cpu=restore_cpu, saved_bytes=len(before),
                snapshot_sha256=sha256(before).hexdigest())


def evaluate_world(manifest, family, contract, seed, repeats):
    world_id = f"{family}_{seed}_{repeats}"
    labels = random.Random(seed).sample(range(100, 1000), len(contract["steps"]))
    actions = [f"{family}_{label}" for label in labels]
    options = TrainingOptions(enable_metabolism=False, enable_replay=False)
    events = training(contract, actions, world_id, repeats)
    on_events = deepcopy(events)
    start = process_time()
    off = train_events(RisaState(), events, options)
    off_training_cpu = process_time() - start
    start = process_time()
    table = factorized_table(off)
    table_build_cpu = process_time() - start
    start = process_time()
    on = train_events(RisaState(enable_long_candidate_discovery=True), on_events, options)
    on_training_cpu = process_time() - start
    proposals = chain_proposals(on)
    coverage = any(
        [step["action"] for step in candidate.structural_schema["steps"]] == actions
        for candidate in proposals
    )
    # Selection uses only the discovery order (length, support, stable signature).
    # Compute coverage separately so the reference answer cannot choose a candidate.
    selected = proposals[:manifest["candidates_per_world"]]
    partitions = {name: panel(manifest, contract, world_id, name)
                  for name in ("development", "final", "measurement")}
    seen = {item for event in events for item in (event.id, event.actor, event.target)}
    for cases in partitions.values():
        identities = {value for case in cases for value in (case.id, case.query["actor"], case.query["target"])}
        assert not seen & identities
        seen.update(identities)

    validation = []
    start = process_time()
    for proposal in selected:
        for index, name in enumerate(("development", "final")):
            cases = partitions[name]
            probe = deepcopy(on)
            probe.unnamed_concept_candidates[proposal.id].lifecycle_status = "adopted"
            rebuild_candidate_inference_index(probe)
            control = measure(on, contract, actions, cases, enabled=False)
            trial = measure(probe, contract, actions, cases, enabled=True)
            low, _ = _paired_bootstrap_interval(trial["correctness"], control["correctness"],
                                               manifest["bootstrap_samples"], seed + index)
            differences = [new - old for new, old in zip(trial["correctness"], control["correctness"])]
            negatives = list(zip(trial["false_accepts"], control["false_accepts"]))
            added_errors = sum(new > old for new, old in negatives)
            evaluate_unnamed_candidate(
                on, proposal.id, partition=name, evaluation_event_ids=[case.id for case in cases],
                prediction_delta=0, prediction_delta_ci_lower=0,
                composition_delta=sum(differences) / len(cases), composition_delta_ci_lower=low,
                false_generalization_delta=(added_errors + trial["over_budget"] + trial["invalid_plans"]) / len(cases),
                minimum_gain=manifest["minimum_gain"],
            )
            validation.append(dict(partition=name, status=proposal.lifecycle_status,
                                   gain=sum(differences) / len(cases), lower=low))
            if proposal.lifecycle_status == "rejected":
                break
    validation_cpu = process_time() - start
    arms = {}
    for name, model in (("on", on), ("off", off), ("execution_off", on), ("table", table)):
        arms[name] = compare_roundtrip(model, partial(
            measure, contract=contract, actions=actions, cases=partitions["measurement"],
            enabled=name == "on",
        ))
    assert arms["off"]["results"] == arms["execution_off"]["results"]
    return dict(family=family, seed=seed, repeats=repeats, training_events=len(events),
                coverage=coverage, proposal_count=len(proposals),
                selected_lengths=[len(candidate.structural_schema["steps"]) for candidate in selected],
                validation=validation, on_training_cpu=on_training_cpu, off_training_cpu=off_training_cpu,
                table_build_cpu=table_build_cpu, validation_cpu=validation_cpu, arms=arms)


def evaluate(manifest):
    assert (manifest["max_expanded_prefixes"], manifest["max_proposals"], manifest["min_steps"],
            manifest["max_steps"]) == (MAX_EXPANDED_PREFIXES, MAX_PROPOSALS, MIN_STEPS, MAX_STEPS)
    return [
        evaluate_world(manifest, family, contract, seed, repeats)
        for family, contract in manifest["families"].items()
        for seed in manifest["seeds"]
        for repeats in manifest["training_repeats"]
    ]


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(evaluate(json.loads(MANIFEST.read_text())), sort_keys=True) + "\n")
