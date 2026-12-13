"""Compare long-plan and table costs under fixed query and restore schedules."""
import argparse
from copy import deepcopy
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import process_time

from experiments.competing_signatures_evaluation import OPTIONS, make_panel, measure, validate
from experiments.discovered_plan_evaluation import chain_proposals, compare_roundtrip
from experiments.independent_growth_evaluation import factorized_table
from experiments.offline_rehearsal_evaluation import build_world
from risa.core.state import RisaState
from risa.engine.candidate_discovery import candidate_evaluation_view
from risa.engine.composer import compose_to_effect
from risa.engine.long_candidate_discovery import discover_long_candidates, select_rehearsed_candidates
from risa.engine.persistence import SnapshotValidationCache, load_state, save_state
from risa.engine.runtime import train_events

MANIFEST = Path(__file__).with_name("g3_plan_payback_manifest.json")


def panel(protocol, base, contracts, variants, world, partition, *, validation=False):
    repeats = protocol["positive_validation_repeats"] if validation else protocol["queries_per_signature_and_control"]
    cases = make_panel(dict(base, queries_per_signature_and_control=repeats), contracts, variants, world, partition)
    if not validation:
        return cases
    # Each signature has several positive instances and one of each negative control.
    seen = set()
    selected = []
    for variant, case in cases:
        key = variant, case.control
        if case.control == "valid" or key not in seen:
            selected.append((variant, case))
            seen.add(key)
    return selected


def planner_inputs(contracts, actions, cases):
    return [dict(case.query, start_action=actions[0], target_effect=contracts[variant]["goal"])
            for variant, case in cases]


def measure_schedule(model, inputs, expected, checkpoints, interval, *, enabled, verified_save=False):
    rows = []
    profile = {}
    query_cpu = save_cpu = restore_cpu = 0.0
    with TemporaryDirectory() as directory:
        snapshot = Path(directory) / "state.json"
        backup = Path(directory) / "state.json.bak"
        reference_bytes = None
        saves = 0
        cache = SnapshotValidationCache() if verified_save else None
        for completed in range(checkpoints[-1] + 1):
            # Record the cold start at zero and periodic checkpoints after
            # processing the interval, including at the last recorded round.
            if completed == 0 or (interval and completed % interval == 0):
                start = process_time()
                save_state(model, directory, validation_cache=cache, profile=profile)
                save_cpu += process_time() - start
                saved = snapshot.read_bytes()
                if reference_bytes is None:
                    reference_bytes = saved
                else:
                    assert saved == reference_bytes == backup.read_bytes()
                start = process_time()
                # Simulate a cold process with an empty validation cache.
                # The successful load verifies the text for the next save.
                cache = SnapshotValidationCache() if verified_save else None
                model = load_state(directory, validation_cache=cache, profile=profile)
                restore_cpu += process_time() - start
                # Audit even the restore at the final checkpoint. Audit CPU
                # is excluded from the measured workload.
                restored = [compose_to_effect(model, **kwargs, enable_candidate_concepts=enabled).to_dict()
                            for kwargs in inputs]
                assert restored == expected
                saves += 1
            if completed in checkpoints:
                rows.append(dict(rounds=completed, queries=completed * len(inputs), saves=saves,
                                 saved_bytes=len(reference_bytes), snapshot=sha256(reference_bytes).hexdigest(),
                                 query_cpu=query_cpu, save_cpu=save_cpu, restore_cpu=restore_cpu,
                                 phase_cpu={key: value["cpu"] for key, value in profile.items()}))
            if completed == checkpoints[-1]:
                break
            start = process_time()
            for kwargs in inputs:
                compose_to_effect(model, **kwargs, enable_candidate_concepts=enabled)
            query_cpu += process_time() - start
    return rows


def evaluate_world(protocol, base, family, seed, *, verified_save=False):
    world, actions, contracts, events, profiles, variants = build_world(protocol, base, family, seed)
    start = process_time()
    learned = train_events(RisaState(), events, OPTIONS)
    training_cpu = process_time() - start
    start = process_time()
    table = factorized_table(learned)
    table_cpu = process_time() - start
    learned.enable_long_candidate_discovery = True
    start = process_time()
    learned.unnamed_concept_candidates.update(discover_long_candidates(learned, {}))
    proposal_cpu = process_time() - start
    panels = {part: panel(protocol, base, contracts, variants, world, part, validation=True)
              for part in ("development", "final")}
    demands = dict(earlier=profiles["mixed"], partial=[variants[0], variants[3]], reversed=[variants[1], variants[3]])
    workloads = {part: panel(protocol, base, contracts, choices, world, part)
                 for part, choices in demands.items()}
    history = panel(protocol, base, contracts, demands["earlier"], world, "history")
    seen = {identity for event in events for identity in (event.id, event.actor, event.target)}
    for cases in [*panels.values(), *workloads.values(), history]:
        identities = {value for _, case in cases for value in (case.id, case.query["actor"], case.query["target"])}
        assert not seen.intersection(identities)
        seen.update(identities)

    inputs = planner_inputs(contracts, actions, history)
    ranked = chain_proposals(learned)
    results = []
    for mode in ("replay", "explore", "all_four", "table"):
        validation = []
        validation_cpu = selection_cpu = 0.0
        if mode == "table":
            model = table
            setup_cpu = training_cpu + table_cpu
        else:
            model = deepcopy(learned)
            start = process_time()
            if mode == "all_four":
                selected = ranked[:protocol["width"]]
            else:
                selected = select_rehearsed_candidates(
                    learned, inputs, slots=2, exploration_slots=int(mode == "explore"),
                )
            selection_cpu = process_time() - start
            config = dict(base, adoption=dict(base["adoption"], candidates_per_world=len(selected)))
            start = process_time()
            validation, _ = validate(
                model, [model.unnamed_concept_candidates[item.id] for item in selected],
                config, contracts, actions, panels, seed, candidate_evaluation_view,
            )
            validation_cpu = process_time() - start
            setup_cpu = training_cpu + proposal_cpu + selection_cpu + validation_cpu
        enabled = mode != "table"
        quality = {}
        for name, cases in workloads.items():
            run = partial(measure, contracts=contracts, actions=actions, panel=cases, enabled=enabled)
            quality[name] = compare_roundtrip(model, run)
            assert not any(quality[name][key] for key in ("false_accepts", "invalid_plans", "over_budget"))

        schedules = {}
        # Keep the timing data for every world. Compare payback only where
        # both arms solve the complete earlier workload.
        if mode in {"replay", "table"}:
            workload = planner_inputs(contracts, actions, workloads["earlier"])
            for interval in protocol["checkpoint_intervals"]:
                label = str(interval) if interval else "startup"
                schedules[label] = measure_schedule(
                    model, workload, quality["earlier"]["results"],
                    protocol["query_round_checkpoints"], interval, enabled=enabled,
                )
                if interval and verified_save:
                    schedules[f"{label}_verified"] = measure_schedule(
                        model, workload, quality["earlier"]["results"],
                        protocol["query_round_checkpoints"], interval, enabled=enabled, verified_save=True,
                    )
        results.append(dict(
            world=world, mode=mode, quality=quality, validation=validation, schedules=schedules,
            setup_cpu=setup_cpu, training_cpu=training_cpu, table_cpu=table_cpu if mode == "table" else 0,
            proposal_cpu=proposal_cpu if enabled else 0, selection_cpu=selection_cpu, validation_cpu=validation_cpu,
        ))
    return results


def evaluate(protocol, *, verified_save=False):
    raw = MANIFEST.with_name(protocol["base_manifest"]).read_bytes()
    if sha256(raw).hexdigest() != protocol["base_sha256"]:
        raise ValueError("Unexpected competing-signature protocol revision")
    base = json.loads(raw)
    return [row for family in base["families"] for seed in protocol["seeds"]
            for row in evaluate_world(protocol, base, family, seed, verified_save=verified_save)]


def comparable_payload(value):
    if isinstance(value, dict):
        return {key: comparable_payload(item) for key, item in value.items() if not key.endswith("_cpu")}
    if isinstance(value, list):
        return [comparable_payload(item) for item in value]
    return value


def summarize(rows):
    modes = {mode: {row["world"]: row for row in rows if row["mode"] == mode}
             for mode in ("replay", "explore", "all_four", "table")}
    for mode, worlds in modes.items():
        print(mode, {name: sum(row["quality"][name]["solved"] for row in worlds.values())
                     for name in ("earlier", "partial", "reversed")})
    matched = [world for world, row in modes["replay"].items()
               if row["quality"]["earlier"]["solved"] == modes["table"][world]["quality"]["earlier"]["solved"] == 2]
    print("Worlds with complete earlier coverage", len(matched))
    if not matched:
        return
    for mode in ("replay", "table"):
        group = [modes[mode][world] for world in matched]
        setup = sum(row["setup_cpu"] for row in group)
        for schedule in group[0]["schedules"]:
            for snapshots in zip(*(row["schedules"][schedule] for row in group)):
                cpu = setup + sum(row["query_cpu"] + row["save_cpu"] + row["restore_cpu"] for row in snapshots)
                print(mode, schedule, snapshots[0]["queries"], round(cpu * 1000, 2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--verified-save", action="store_true", help="Also measure the existing snapshot validation cache.")
    parser.add_argument("--compare", type=Path, help="Compare saved reports and summarize quality and total CPU.")
    args = parser.parse_args()
    if args.compare:
        reports = [json.loads(path.read_text()) for path in (args.output, args.compare)]
        if comparable_payload(reports[0]) != comparable_payload(reports[1]):
            raise ValueError("Complete results, evidence, work or snapshots differ")
        for report in reports:
            summarize(report)
    else:
        rows = evaluate(json.loads(MANIFEST.read_text()), verified_save=args.verified_save)
        args.output.write_text(json.dumps(rows, sort_keys=True) + "\n")
