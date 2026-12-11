"""Test whether past paired probes can pay for adaptive precheck decisions."""
import argparse
from collections import deque
import json
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from time import process_time_ns
from unittest.mock import patch

from experiments.precheck_failure_position import compose_probe, prepare, query_batch
from risa.engine import composer
from risa.engine.persistence import load_state, save_state

MANIFEST = Path(__file__).with_name("g3_adaptive_precheck_manifest.json")


def no_precheck(*_):
    return False


def trace(state, depth, queries, directory, mode, history, interval, parity):
    totals = dict(search_ns=0, probe_ns=0, decision_ns=0, persistence_ns=0,
                  enabled=0, probes=0)
    results = []
    original = composer._candidate_resources_fail
    with patch.object(composer, "_candidate_resources_fail", original):
        for index, query in enumerate(queries):
            start = process_time_ns()
            enabled = mode == "on" or (mode == "adaptive" and sum(history) < 0)
            probe = mode == "adaptive" and index % interval == parity
            totals["decision_ns"] += process_time_ns() - start
            totals["enabled"] += enabled
            composer._candidate_resources_fail = original if enabled else no_precheck
            start = process_time_ns()
            output = compose_probe(state, depth, *query)
            elapsed = process_time_ns() - start
            totals["search_ns"] += elapsed
            results.append(output.to_dict())
            if probe:
                composer._candidate_resources_fail = no_precheck if enabled else original
                start = process_time_ns()
                alternate = compose_probe(state, depth, *query)
                other = process_time_ns() - start
                assert output == alternate
                totals["probe_ns"] += other
                totals["probes"] += 1
                start = process_time_ns()
                history.append(elapsed - other if enabled else other - elapsed)
                totals["decision_ns"] += process_time_ns() - start
        start = process_time_ns()
        save_state(state, directory)
        restored = load_state(directory)
        totals["persistence_ns"] = process_time_ns() - start
        saved = (directory / "state.json").read_bytes()
        assert results == query_batch(restored, depth, queries, audit=True)[0]
        save_state(restored, directory)
        assert saved == (directory / "state.json").read_bytes()
    return totals, results, saved


def evaluate(manifest):
    rows = []
    depth = manifest["length"]
    count = manifest["queries_per_phase"]
    interval = manifest["probe_interval"]
    for seed_index, seed in enumerate(manifest["seeds"]):
        states = {}
        rng = Random(seed)
        for schedule_index, phases in enumerate(manifest["schedules"]):
            history = deque(maxlen=manifest["history_size"])
            for phase_index, (step, kind, percent) in enumerate(phases):
                if step not in states:
                    states[step] = prepare(seed, depth, step)
                failures = count * percent // 100
                controls = [kind] * failures + ["valid"] * (count - failures)
                rng.shuffle(controls)
                queries = [(f"{seed}_{schedule_index}_{phase_index}_{i}", control)
                           for i, control in enumerate(controls)]
                with TemporaryDirectory() as tmp:
                    modes = ["off", "on", "adaptive"]
                    rotation = (seed_index + schedule_index + phase_index) % len(modes)
                    runs = {mode: trace(states[step], depth, queries, Path(tmp) / mode, mode,
                                        history, interval, (seed_index + phase_index) % interval)
                            for mode in modes[rotation:] + modes[:rotation]}
                    assert runs["off"][1:] == runs["on"][1:] == runs["adaptive"][1:]
                rows.append(dict(seed=seed, schedule=schedule_index, phase=phase_index, step=step,
                                 kind=kind, percent=percent, arms={mode: run[0] for mode, run in runs.items()}))
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(evaluate(json.loads(MANIFEST.read_text())), sort_keys=True) + "\n")
