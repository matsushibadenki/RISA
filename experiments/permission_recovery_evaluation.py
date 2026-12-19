"""Measure recovery from a false prerequisite using fresh transition observations."""
import argparse
from copy import deepcopy
from dataclasses import replace
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
from time import process_time

from experiments.competing_signatures_evaluation import OPTIONS, measure, validate
from experiments.discovered_plan_evaluation import chain_proposals, compare_roundtrip, training
from experiments.factorized_table import IncrementalFactorizedTable
from experiments.offline_rehearsal_evaluation import build_world
from experiments.plan_payback_evaluation import comparable_payload, measure_schedule, planner_inputs
from experiments.scene_views_evaluation import render_panel, use_proxy
from risa.core.state import RisaState
from risa.engine.candidate_discovery import candidate_evaluation_view
from risa.engine.runtime import train_events

MANIFEST = Path(__file__).with_name("g3_permission_recovery_manifest.json")


def read_protocol(path, expected_hash):
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != expected_hash:
        raise ValueError(f"unexpected protocol revision: {path.name}")
    return json.loads(raw)


def collect_observations(world, actions, contracts, external, step, start, *, correlated, both_edges):
    """Collect successful adjacent pairs and one blocked attempt per signature."""
    events = []
    for variant in external:
        token, lamp = f"token_{variant}", f"lamp_{variant}"
        contract = contracts[variant]
        fragments = [[step - 1, step]]
        if both_edges:
            fragments.append([step, step + 1])
        pairs = training(dict(contract, fragments=fragments), actions, f"{world}_followup_{variant}", 1)
        observed = []
        for event in pairs:
            if event.action == actions[step]:
                reading = [s for s in event.observed_states_before if s != token]
                reading.append(lamp if correlated else token)
                event = replace(event, preconditions=reading, observed_states_before=reading)
            observed.append(event)
        reference = observed[1]
        blocked_states = [s for s in reference.observed_states_before if s not in (token, lamp)]
        if not correlated:
            blocked_states.append(lamp)
        blocked = f"{world}_blocked_{variant}"
        observed.append(replace(
            reference, id=blocked, episode_id=blocked, actor=blocked, target=f"target_{blocked}",
            preconditions=[], observed_states_before=blocked_states, observed_effects=[],
            state_group_updates={}, consumed_states=[], state_variable_deltas={}, transition_succeeded=False,
        ))
        events.extend(observed)
    return [replace(event, timestamp=start + index + 1) for index, event in enumerate(events)]


def verify_disjoint(events, labeled_panels):
    seen = {value for event in events for value in (event.id, event.actor, event.target, event.episode_id)}
    for panel, origins in labeled_panels:
        identities = set(origins)
        identities.update(value for _, case in panel
                          for value in (case.id, case.query["actor"], case.query["target"]))
        if seen.intersection(identities):
            raise ValueError("training, adoption and measurement must have separate evidence")
        seen.update(identities)


def evaluate_world(protocol, scene, base, family, seed):
    world, actions, truth, events, profiles, variants = build_world(scene, base, family, seed)
    step = scene["required_from_step"]
    external = profiles["external"]
    nuisance = {f"lamp_{v}" for v in external}
    use_proxy(truth, events, external, step)
    # The experiment supplies an explicit correction list. Keep original records
    # available as a separate input and learn from an amended history.
    superseded = {event.id for event in events
                  if event.action == actions[step] and set(event.preconditions).intersection(nuisance)}
    start = process_time()
    base_model = train_events(RisaState(enable_long_candidate_discovery=True), events, OPTIONS)
    initial_cpu = process_time() - start
    start = process_time()
    base_table_source = train_events(RisaState(), events, OPTIONS)
    table_initial_cpu = process_time() - start
    render = partial(render_panel, scene, base, truth, actions, variants, world, mode="lamp_off_on")
    test, test_origins = render("measurement", protocol["measurement_repeats"])
    config = dict(base, adoption=dict(base["adoption"], candidates_per_world=2 * scene["width"]))
    rows = []
    for arm in protocol["arms"]:
        table_arm = arm.startswith("table")
        rebuild = arm in ("rebuild", "table_rebuild")
        start = process_time()
        fresh = [] if arm == "audit" else collect_observations(
            world, actions, truth, external, step, len(events),
            correlated=arm == "correlated", both_edges=arm != "one_edge",
        )
        acquisition_cpu = process_time() - start
        table_cpu = 0.0
        if rebuild:
            history = [event for event in events if event.id not in superseded] + fresh
            start = process_time()
            model = train_events(RisaState(enable_long_candidate_discovery=not table_arm), history, OPTIONS)
            update_cpu = process_time() - start
        else:
            model = deepcopy(base_table_source if table_arm else base_model)
            history = events + fresh
            if table_arm:
                tracker = IncrementalFactorizedTable()
                start = process_time()
                tracker.refresh(model, model.events_by_id)
                table_cpu = process_time() - start
            start = process_time()
            model = train_events(model, fresh, OPTIONS)
            update_cpu = process_time() - start
        validation, counts = [], {}
        label_cpu = validation_cpu = 0.0
        if table_arm:
            if rebuild:
                tracker = IncrementalFactorizedTable()
                changed_ids = model.events_by_id
            else:
                changed_ids = [event.id for event in fresh]
            start = process_time()
            model, _, _ = tracker.refresh(model, changed_ids)
            table_cpu += process_time() - start
            verify_disjoint(history, [(test, test_origins)])
        else:
            start = process_time()
            examples = {part: render(part, protocol["validation_positives"])
                        for part in ("development", "final")}
            label_cpu = process_time() - start
            verify_disjoint(history, [*examples.values(), (test, test_origins)])
            proposals = [c for c in chain_proposals(model)
                         if [s["action"] for s in c.structural_schema["steps"]] == actions]
            start = process_time()
            validation, _ = validate(
                model, proposals, config, truth, actions, {p: v[0] for p, v in examples.items()},
                seed, candidate_evaluation_view, scene_ids={p: v[1] for p, v in examples.items()},
                nuisance_states=nuisance, reuse_views=True, reuse_baseline=arm == "both_edges_cached",
                diagnostics=counts,
            )
            validation_cpu = process_time() - start
        quality = compare_roundtrip(model, partial(measure, contracts=truth, actions=actions, panel=test,
                                                    enabled=not table_arm))
        assert quality["over_budget"] == 0
        setup_cpu = ((table_initial_cpu if table_arm else initial_cpu) + acquisition_cpu
                     + update_cpu + label_cpu + validation_cpu + table_cpu)
        schedule = []
        if rebuild and protocol["query_rounds"]:
            schedule = measure_schedule(
                model, planner_inputs(truth, actions, test), quality["results"],
                protocol["query_rounds"], None, enabled=not table_arm,
            )
            assert all(sample["snapshot"] == quality["snapshot_sha256"] for sample in schedule)
        rows.append(dict(
            world=world, arm=arm, acquired=len(fresh), excluded=len(superseded) if rebuild else 0,
            adopted=sum(c.lifecycle_status == "adopted" for c in chain_proposals(model)),
            planner_calls=counts.get("planner_calls", 0), validation=validation, quality=quality,
            acquisition_cpu=acquisition_cpu, update_cpu=update_cpu, schedule=schedule,
            label_cpu=label_cpu, validation_cpu=validation_cpu, table_cpu=table_cpu,
            setup_cpu=setup_cpu,
            total_cpu=setup_cpu + sum(quality[k] for k in ("query_cpu", "save_cpu", "restore_cpu")),
        ))
    arms = {row["arm"]: row for row in rows}
    if "both_edges_cached" in arms:
        reference, cached = arms["both_edges"], arms["both_edges_cached"]
        assert reference["validation"] == cached["validation"]
        assert comparable_payload(reference["quality"]) == comparable_payload(cached["quality"])
        assert cached["planner_calls"] <= reference["planner_calls"]
    return rows


def evaluate(protocol):
    scene = read_protocol(MANIFEST.with_name(protocol["scene_manifest"]), protocol["scene_sha256"])
    base = read_protocol(MANIFEST.with_name(scene["base_manifest"]), scene["base_sha256"])
    return [row for family in base["families"] for seed in protocol["seeds"]
            for row in evaluate_world(protocol, scene, base, family, seed)]


def summarize(rows):
    for arm in dict.fromkeys(row["arm"] for row in rows):
        selected = [r for r in rows if r["arm"] == arm]
        quality = {k: sum(r["quality"][k] for r in selected)
                   for k in ("solved", "macro_solutions", "false_accepts", "invalid_plans", "saved_bytes")}
        work = {k: sum(r[k] for r in selected) for k in ("acquired", "excluded", "adopted", "planner_calls")}
        cpu = {k: round(sum(r[k] for r in selected) * 1000, 2)
               for k in ("acquisition_cpu", "update_cpu", "label_cpu", "validation_cpu", "table_cpu", "total_cpu")}
        print(arm, quality, work, cpu)
        for samples in zip(*(r["schedule"] for r in selected)):
            total = sum(r["setup_cpu"] + s["query_cpu"] + s["save_cpu"] + s["restore_cpu"]
                        for r, s in zip(selected, samples))
            print(" ", samples[0]["queries"], "queries per world, total CPU ms", round(total * 1000, 2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    if args.compare:
        rows = json.loads(args.output.read_text())
        if comparable_payload(rows) != comparable_payload(json.loads(args.compare.read_text())):
            raise SystemExit("non-timing results differ")
        print(len(rows), "snapshots and", sum(len(r["quality"]["results"]) for r in rows), "results match")
    else:
        rows = evaluate(json.loads(MANIFEST.read_text()))
        summarize(rows)
        args.output.write_text(json.dumps(rows, sort_keys=True) + "\n")
