"""Paired replay of candidate prechecks across fixed workloads and snapshots."""
import argparse
from collections import Counter
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from random import Random
from statistics import median
from tempfile import TemporaryDirectory
from time import process_time
from unittest.mock import patch

from experiments.candidate_order_evaluation import fixture, seeded_candidate
from risa.core.state import RisaState
from risa.engine.candidate_discovery import rebuild_candidate_inference_index
from risa.engine.composer import compose_to_effect
from risa.engine.persistence import load_state, save_state
from risa.engine.runtime import TrainingOptions, train_events

MANIFEST = Path(__file__).with_name("g3_resource_break_even_manifest.json")


def prepare(seed, depth):
    events = fixture(seed, depth)
    events = [replace(event, preconditions=[*event.preconditions, "authorization"],
                      observed_states_before=[*event.observed_states_before, "authorization"])
              if event.action == "run0" else event for event in events]
    state = train_events(RisaState(), events, TrainingOptions(enable_metabolism=False, enable_replay=False))
    candidate = seeded_candidate(events, [0, 2, 1, *range(3, depth)], "permit")
    state.unnamed_concept_candidates[candidate.id] = candidate
    rebuild_candidate_inference_index(state)
    return state


def query_batch(state, depth, queries, *, audit=False):
    outputs, work = [], Counter()
    for key, control in queries:
        actor = f"query_{key}"
        diagnostics = {} if audit else None
        result = compose_to_effect(state, "run0", f"mark{depth-1}", max_steps=depth,
            actor=actor, target=f"device_{actor}", actor_roles=["operator"], target_roles=["device"],
            start_states=[] if control == "state" else ["authorization"],
            start_variables={"energy": depth - (control == "resource")}, search_diagnostics=diagnostics)
        if audit:
            assert bool(result.primitive_ids) == (control == "valid")
            if result.primitive_ids:
                assert result.resulting_variables == {"energy": 0}
            outputs.append(result.to_dict())
            work.update(diagnostics)
    return outputs, work


def run_arm(state, depth, queries, trials, directory, enabled):
    patcher = (patch("risa.engine.composer._candidate_resources_fail", new=lambda *_: False)
               if not enabled else None)
    if patcher:
        patcher.start()
    try:
        timings = []
        for i in range(trials):
            start = process_time()
            query_batch(state, depth, queries)
            search = process_time() - start
            path = directory / str(i)
            start = process_time()
            save_state(state, path)
            restored = load_state(path)
            persistence = process_time() - start
            timings.append((search, persistence))
        outputs, work = query_batch(state, depth, queries, audit=True)
        assert outputs == query_batch(restored, depth, queries, audit=True)[0]
        snapshot = (path / "state.json").read_bytes()
        save_state(restored, path)
        assert snapshot == (path / "state.json").read_bytes()
        return dict(search_ms=1000 * median(s for s, _ in timings),
                    total_ms=1000 * median(s + p for s, p in timings),
                    result=sha256(json.dumps(outputs, sort_keys=True).encode()).hexdigest(),
                    snapshot=sha256(snapshot).hexdigest(), work=dict(work))
    finally:
        if patcher:
            patcher.stop()


def evaluate(manifest):
    rows = []
    for seed_index, seed in enumerate(manifest["world_seeds"]):
        for depth in manifest["lengths"]:
            state = prepare(seed, depth)
            for rate in [*manifest["resource_failure_percent"], "state"]:
                count = manifest["queries"]
                failures = manifest["state_failure_queries"] if rate == "state" else count * rate // 100
                controls = ["state" if rate == "state" else "resource"] * failures + ["valid"] * (count - failures)
                Random(seed + depth).shuffle(controls)
                queries = [(f"{seed}_{depth}_{i}", control) for i, control in enumerate(controls)]
                with TemporaryDirectory() as tmp:
                    arms = {}
                    for enabled in ([False, True] if (seed_index + depth + failures) % 2 else [True, False]):
                        arms[str(enabled)] = run_arm(state, depth, queries, manifest["trials"],
                                                     Path(tmp) / str(enabled), enabled)
                assert arms["True"]["result"] == arms["False"]["result"]
                assert arms["True"]["snapshot"] == arms["False"]["snapshot"]
                assert arms["False"]["work"]["candidate_resource_rejections"] == 0
                rows.append(dict(seed=seed, depth=depth, rate=rate, failures=failures, arms=arms))
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(evaluate(json.loads(MANIFEST.read_text())), sort_keys=True) + "\n")
