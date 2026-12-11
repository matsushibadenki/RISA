"""Compare single-execution precheck selection with fixed modes."""
import argparse
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from time import process_time_ns
from unittest.mock import patch

from experiments.adaptive_precheck import no_precheck
from experiments.candidate_order_evaluation import fixture, seeded_candidate
from risa.core.state import RisaState
from risa.engine import composer
from risa.engine.candidate_discovery import rebuild_candidate_inference_index
from risa.engine.persistence import load_state, save_state
from risa.engine.runtime import TrainingOptions, train_events

MANIFEST = Path(__file__).with_name("g3_single_execution_precheck_manifest.json")


def world(seed, depth, positions):
    order = [0, 2, 1, *range(3, depth)]
    markers = {f"run{order[step - 1]}": step for step in positions}
    events = []
    for event in fixture(seed, depth):
        if event.action in markers:
            step = markers[event.action]
            auth = f"authorization_{step}"
            event = replace(event, preconditions=[*event.preconditions, auth],
                            observed_states_before=[*event.observed_states_before, auth],
                            numeric_preconditions={**event.numeric_preconditions, f"permit_{step}": 1})
        events.append(event)
    state = train_events(RisaState(), events, TrainingOptions(enable_metabolism=False, enable_replay=False))
    candidate = seeded_candidate(events, order, "permit")
    state.unnamed_concept_candidates[candidate.id] = candidate
    rebuild_candidate_inference_index(state)
    return state


class Selector:
    """Use only earlier randomized samples, with one execution per query."""

    def __init__(self, manifest, seed):
        self.random = Random(seed)
        self.window = manifest["window"]
        self.probes = manifest["forced_per_arm"]
        self.margin = manifest["relative_margin"]
        self.enabled = True
        self.totals = [0, 0]
        self.forced = {}
        self.switches = 0

    def choose(self, index):
        offset = index % self.window
        if offset == 0:
            if index:
                alternative = not self.enabled
                if self.totals[alternative] < self.totals[self.enabled] * (1 - self.margin):
                    self.enabled = alternative
                    self.switches += 1
            picks = self.random.sample(range(self.window), 2 * self.probes)
            self.forced = {slot: i >= self.probes for i, slot in enumerate(picks)}
            self.totals = [0, 0]
        if offset in self.forced:
            return self.forced[offset], True
        return self.enabled, False

    def observe(self, enabled, duration):
        self.totals[enabled] += duration


def panel(seed, schedule, size, positions, depth):
    rng = Random(seed)
    for phase, (step, kind, percent) in enumerate(schedule):
        failures = size * percent // 100
        controls = [kind] * failures + ["valid"] * (size - failures)
        rng.shuffle(controls)
        queries = []
        for i, control in enumerate(controls):
            actor = f"query_{seed}_{phase}_{i}"
            query = dict(max_steps=depth, actor=actor, target=f"device_{actor}",
                         actor_roles=["operator"], target_roles=["device"],
                         start_states=[f"authorization_{p}" for p in positions
                                       if control != "state" or p != step],
                         start_variables={"energy": depth, **{f"permit_{p}":
                                          int(control != "resource" or p != step) for p in positions}})
            queries.append((query, control == "valid"))
        yield queries


def execute(state, goal, query):
    return composer.compose_to_effect(state, "run0", goal, **query)


def run(state, manifest, phases, mode, seed, directory):
    selector = Selector(manifest, seed) if mode == "adaptive" else None
    original = composer._candidate_resources_fail
    counts = dict(query_ns=0, decision_ns=0, persistence_ns=0, enabled=0, samples=0)
    outputs, snapshots, decisions, phase_metrics = [], [], [], []
    index = 0
    goal = f"mark{manifest['length'] - 1}"
    with patch.object(composer, "_candidate_resources_fail", original):
        for phase, queries in enumerate(phases):
            phase_outputs = []
            before = counts.copy()
            for query, valid in queries:
                start = process_time_ns()
                enabled, sampled = selector.choose(index) if selector else (mode == "on", False)
                composer._candidate_resources_fail = original if enabled else no_precheck
                counts["decision_ns"] += process_time_ns() - start
                start = process_time_ns()
                result = execute(state, goal, query)
                duration = process_time_ns() - start
                counts["query_ns"] += duration
                if sampled:
                    start = process_time_ns()
                    selector.observe(enabled, duration)
                    counts["decision_ns"] += process_time_ns() - start
                assert bool(result.primitive_ids) == valid
                phase_outputs.append(result.to_dict())
                decisions.append(enabled)
                counts["enabled"] += enabled
                counts["samples"] += sampled
                index += 1
            path = directory / str(phase)
            start = process_time_ns()
            save_state(state, path)
            state = load_state(path)
            counts["persistence_ns"] += process_time_ns() - start
            snapshot = (path / "state.json").read_bytes()
            save_state(state, path)
            assert snapshot == (path / "state.json").read_bytes()
            snapshots.append(sha256(snapshot).hexdigest())
            start_index = index - len(queries)
            for (query, _), expected, enabled in zip(queries, phase_outputs, decisions[start_index:]):
                composer._candidate_resources_fail = original if enabled else no_precheck
                assert execute(state, goal, query).to_dict() == expected
            outputs.extend(phase_outputs)
            phase_metrics.append({key: counts[key] - before[key] for key in counts})
    counts["switches"] = selector.switches if selector else 0
    counts["phases"] = phase_metrics
    return counts, outputs, snapshots


def evaluate(manifest):
    positions = sorted({step for schedule in manifest["schedules"] for step, _, _ in schedule})
    rows = []
    for seed_index, seed in enumerate(manifest["world_seeds"]):
        state = world(seed, manifest["length"], positions)
        for schedule_index, schedule in enumerate(manifest["schedules"]):
            phases = list(panel(seed + schedule_index, schedule, manifest["queries_per_phase"],
                                positions, manifest["length"]))
            order = ["on", "off", "adaptive"]
            rotation = (seed_index + schedule_index) % len(order)
            with TemporaryDirectory() as tmp:
                arms = {mode: run(state, manifest, phases, mode, seed, Path(tmp) / mode)
                        for mode in order[rotation:] + order[:rotation]}
            assert arms["on"][1:] == arms["off"][1:] == arms["adaptive"][1:]
            digest = sha256(json.dumps(arms["on"][1], sort_keys=True).encode()).hexdigest()
            rows.append(dict(seed=seed, schedule=schedule_index, result=digest,
                             arms={mode: data[0] for mode, data in arms.items()}))
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(evaluate(json.loads(MANIFEST.read_text())), sort_keys=True) + "\n")
