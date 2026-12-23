"""Measure matched-quality payback with changing snapshots and query mixes."""
import argparse
from copy import deepcopy
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
import random
from tempfile import TemporaryDirectory
from time import process_time

from experiments.competing_signatures_evaluation import OPTIONS, MANIFEST as BASE
from experiments.competing_signatures_evaluation import contract_for_variant, measure, validate
from experiments.discovered_plan_evaluation import chain_proposals, training
from experiments.factorized_table import IncrementalFactorizedTable, add_factorized_rows, factorized_planner_view
from experiments.independent_growth_evaluation import factorized_table
from experiments.numeric_candidate_links_evaluation import MANIFEST as TEMPLATES, contract_for_condition
from experiments.plan_payback_evaluation import comparable_payload, panel
from experiments.snapshot_storage import compact_snapshot_breakdown
from risa.core.models import Event
from risa.core.state import RisaState
from risa.engine.candidate_discovery import candidate_evaluation_view
from risa.engine.composer import compose_to_effect
from risa.engine.persistence import SnapshotValidationCache, load_state, save_state
from risa.engine.runtime import train_events

MANIFEST = Path(__file__).with_name("g3_mixed_numeric_payback_manifest.json")
MODES = ("numeric", "state", "table")


def fixed_input(path, digest):
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != digest:
        raise ValueError(f"Unexpected revision of {path.name}")
    return json.loads(raw)


def build_updates(protocol, template, actions, world):
    rule = dict(local_intermediate_states=True, first_step_energy_increment_per_variant=0)
    contracts = [
        contract_for_variant(contract_for_condition(template, condition), index, True, rule)
        for index, condition in enumerate(protocol["signatures"])
    ]
    if protocol["preserve_initial_badge"]:
        for variant, contract in enumerate(contracts):
            for step in contract["steps"][1:]:
                step["requires"].append(f"badge_{variant}")
    episodes = []
    timestamp = 0
    for epoch, config in enumerate(protocol["epochs"]):
        variants = range(len(contracts)) if epoch == 0 else config["support_extensions"]
        updates = []
        for variant in variants:
            contract = contracts[variant]
            if epoch:
                contract = dict(contract, fragments=contract["fragments"][:1])
            updates.extend(training(contract, actions, f"{world}_{epoch}_{variant}", 1))
        for index in range(config["telemetry_events"]):
            entity = f"telemetry_{world}_{epoch}_{index}"
            updates.append(Event(id=entity, timestamp=0, actor=entity, action="log",
                                 target=entity, episode_id=entity, observed_effects=["recorded"]))
        for event in updates:
            timestamp += 1
            event.timestamp = timestamp
        episodes.append(updates)
    return contracts, episodes


def query_batches(protocol, base, contracts, actions, world, updates):
    settings = dict(queries_per_signature_and_control=1,
                    positive_validation_repeats=protocol["positive_validation_repeats"])
    variants = list(range(len(contracts)))
    seen = {identity for events in updates for e in events for identity in (e.id, e.actor, e.target)}
    batches = []
    for epoch, config in enumerate(protocol["epochs"]):
        name = f"{world}_{epoch}"
        panels = {part: panel(settings, base, contracts, variants, name, part, validation=True)
                  for part in ("development", "final")}
        cases = panel(settings, base, contracts, variants, name, "measurement")
        for group in [*panels.values(), cases]:
            identities = {item for _, case in group for item in (case.id, case.query["actor"], case.query["target"])}
            assert not seen.intersection(identities)
            seen.update(identities)
        # Warm queries retain the same rule semantics while the relative
        # demand for signatures and the ratio of controls change.
        requests = []
        for variant, case in cases:
            count = (config["query_weights"][variant] if case.control == "valid"
                     else config["negative_repeats"])
            requests.extend([dict(case.query, start_action=actions[0], target_effect=contracts[variant]["goal"])] * count)
        random.Random(name).shuffle(requests)
        batches.append((panels, cases, requests))
    return batches


class CheckpointSeries:
    """Keep real primary and backup files across successive model revisions."""

    def __init__(self, directory):
        self.directory = Path(directory)
        self.primary = self.directory / "state.json"
        self.cache = SnapshotValidationCache()
        self.previous_bytes = None
        self.cpu = {"save_cpu": 0.0, "restore_cpu": 0.0}
        self.profile = {}

    def roundtrip(self, state, audit, expected):
        before = state.to_dict()
        started = process_time()
        save_state(state, self.directory, validation_cache=self.cache, profile=self.profile)
        self.cpu["save_cpu"] += process_time() - started
        saved = self.primary.read_bytes()
        if self.previous_bytes is not None:
            assert (self.directory / "state.json.bak").read_bytes() == self.previous_bytes
        self.previous_bytes = saved

        # Empty cache on process restart. Load verifies primary text for the next save.
        self.cache = SnapshotValidationCache()
        started = process_time()
        restored = load_state(self.directory, validation_cache=self.cache, profile=self.profile)
        self.cpu["restore_cpu"] += process_time() - started
        assert restored.to_dict() == before
        assert json.dumps(restored.to_dict(), sort_keys=True, separators=(",", ":")).encode() == saved
        checked = audit(restored)
        assert checked["results"] == expected["results"] and checked["work"] == expected["work"]
        return restored

    def counters(self):
        return {name: phase["calls"] for name, phase in self.profile.items()}


def run_epoch(state, audit, expected, requests, protocol, paths, enabled):
    previous_costs = {name: dict(path.cpu) for name, path in paths.items()}
    paths["updates"].roundtrip(state, audit, expected)
    restored = paths["periodic"].roundtrip(state, audit, expected)
    # Record costs from the start of each epoch. Search uses the same
    # restored state for both and is measured once on the actual query stream.
    query_cpu = 0.0
    rows = []
    for completed in range(1, protocol["round_checkpoints_per_epoch"][-1] + 1):
        started = process_time()
        for query in requests:
            compose_to_effect(restored, **query, enable_candidate_concepts=enabled)
        query_cpu += process_time() - started
        if completed % protocol["periodic_save_every_rounds"] == 0:
            restored = paths["periodic"].roundtrip(restored, audit, expected)
        if completed in protocol["round_checkpoints_per_epoch"]:
            rows.append(dict(rounds=completed, queries=completed * len(requests), query_cpu=query_cpu,
                             persistence_cpu={
                                 name: {phase: value - previous_costs[name][phase] for phase, value in path.cpu.items()}
                                 for name, path in paths.items()
                             }))
    # Carry the restored model into the following update. Both schedules
    # have the same bytes for this version.
    assert paths["updates"].previous_bytes == paths["periodic"].previous_bytes
    return restored, rows


def run_arm(protocol, base, world, seed, contracts, actions, updates, batches, mode, *, compare_table=False):
    learner = state = RisaState(enable_long_candidate_discovery=mode != "table",
                                enable_numeric_candidate_links=mode == "numeric")
    setup_cpu = 0.0
    rows = []
    tracker = IncrementalFactorizedTable() if compare_table and mode == "table" else None
    with TemporaryDirectory() as directory:
        paths = {name: CheckpointSeries(Path(directory) / name) for name in ("updates", "periodic")}
        for events, (panels, cases, requests) in zip(updates, batches):
            start = process_time()
            learner = train_events(learner, deepcopy(events), OPTIONS)
            training_cpu = process_time() - start
            validation_cpu = table_cpu = 0.0
            adopted = []
            retention = 0
            comparison = {}
            if mode == "table":
                start = process_time()
                state = factorized_table(learner)
                table_cpu = process_time() - start
                if tracker is not None:
                    start = process_time()
                    rebuilt_rows = {}
                    add_factorized_rows(rebuilt_rows, learner.events_by_id.values())
                    rebuilt_view = factorized_planner_view(learner, rebuilt_rows)
                    view_cpu = process_time() - start
                    start = process_time()
                    view, count, did_rebuild = tracker.refresh(learner, (event.id for event in events))
                    delta_cpu = process_time() - start
                    payloads = [
                        json.dumps(candidate.to_dict(), sort_keys=True, separators=(",", ":"))
                        for candidate in (state, rebuilt_view, view)
                    ]
                    assert payloads[0] == payloads[1] == payloads[2]
                    comparison = dict(table_build_cpu={"full": table_cpu, "view": view_cpu, "delta": delta_cpu},
                                      table_build_events={"full": len(learner.events_by_id), "delta": count},
                                      table_rebuilt=did_rebuild)
            else:
                state = learner
                relevant = [
                    item for item in chain_proposals(state)
                    if item.structural_schema["steps"][0]["action"] == actions[0]
                    and contracts[0]["goal"] in item.structural_schema["goal_effects"]
                ]
                retention = sum(item.lifecycle_status == "adopted" for item in relevant)
                proposed = [item for item in relevant if item.lifecycle_status == "proposed"]
                start = process_time()
                adopted, _ = validate(state, proposed, base, contracts, actions, panels, seed,
                                      candidate_evaluation_view)
                validation_cpu = process_time() - start
            setup_cpu += training_cpu + validation_cpu + table_cpu

            audit = partial(measure, contracts=contracts, actions=actions, panel=cases, enabled=mode != "table")
            expected = audit(state)
            if tracker is not None:
                for trial in (rebuilt_view, view):
                    observed = audit(trial)
                    assert observed["results"] == expected["results"] and observed["work"] == expected["work"]
                state = view
            assert not any(expected[key] for key in ("false_accepts", "invalid_plans", "over_budget"))
            prior_bytes = paths["updates"].previous_bytes
            restored, timings = run_epoch(state, audit, expected, requests, protocol, paths, mode != "table")
            if mode != "table":
                learner = restored
            saved = paths["updates"].previous_bytes
            assert saved != prior_bytes
            rows.append(dict(
                events=len(learner.events_by_id), setup_cpu=setup_cpu, training_cpu=training_cpu,
                table_cpu=table_cpu, validation_cpu=validation_cpu, validation=adopted, retained=retention,
                expected=expected, saved_bytes=len(saved), snapshot=sha256(saved).hexdigest(),
                snapshot_breakdown=compact_snapshot_breakdown(saved),
                backup_bytes={
                    name: backup.stat().st_size if (backup := path.directory / "state.json.bak").exists() else 0
                    for name, path in paths.items()
                },
                persistence_work={name: path.counters() for name, path in paths.items()},
                phase_cpu={name: {key: v["cpu"] for key, v in path.profile.items()} for name, path in paths.items()},
                timings=timings,
                **comparison,
            ))
    return dict(world=world, mode=mode, epochs=rows)


def evaluate(protocol, *, compare_table=False, modes=MODES):
    base = fixed_input(BASE, protocol["base_sha256"])
    templates = fixed_input(TEMPLATES, protocol["templates_sha256"])
    base["adoption"] = dict(base["adoption"], candidates_per_world=protocol["adoption_slots"])
    rows = []
    for family, template in templates["families"].items():
        for seed in protocol["seeds"]:
            world = f"mixed_{family}_{seed}"
            actions = [f"{family}_{label}" for label in
                       random.Random(seed).sample(range(100, 1000), len(template["steps"]))]
            contracts, updates = build_updates(protocol, template, actions, world)
            batches = query_batches(protocol, base, contracts, actions, world, updates)
            for mode in modes:
                rows.append(run_arm(protocol, base, world, seed, contracts, actions, updates, batches, mode,
                                    compare_table=compare_table))
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    if args.compare:
        first, second = [json.loads(path.read_text()) for path in (args.report, args.compare)]
        if comparable_payload(first) != comparable_payload(second):
            raise ValueError("Results, evidence, work or snapshot bytes differ")
        print("Matched results, evidence, work counts and snapshots.")
    else:
        rows = evaluate(json.loads(MANIFEST.read_text()))
        args.report.write_text(json.dumps(rows, sort_keys=True) + "\n")
