"""Compare resource prechecks at fixed failure positions."""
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
from risa.engine.composer import _step_numbers, compose_to_effect
from risa.engine.state_variables import apply_variable_deltas
from risa.engine.persistence import load_state, save_state
from risa.engine.runtime import TrainingOptions, train_events

MANIFEST = Path(__file__).with_name("g3_precheck_position_manifest.json")


def prepare(seed, depth, failure_step):
    events = fixture(seed, depth)
    order = [0, 2, 1, *range(3, depth)]
    marked_action = f"run{order[failure_step - 1]}"
    events = [replace(event, preconditions=[*event.preconditions, "authorization"],
                      observed_states_before=[*event.observed_states_before, "authorization"],
                      numeric_preconditions={**event.numeric_preconditions, "permit_units": 1})
              if event.action == marked_action else event for event in events]
    state = train_events(RisaState(), events, TrainingOptions(enable_metabolism=False, enable_replay=False))
    candidate = seeded_candidate(events, order, "permit")
    state.unnamed_concept_candidates[candidate.id] = candidate
    rebuild_candidate_inference_index(state)
    return state


def reference_precheck(state, steps, initial_variables):
    """The previous implementation, which copies the numeric state per step."""
    variables = initial_variables
    for step in steps:
        if not isinstance(step, dict):
            return False
        try:
            requirements = _step_numbers(step, "numeric_preconditions")
            deltas = _step_numbers(step, "state_variable_deltas")
        except (TypeError, ValueError, OverflowError):
            return False
        if not all(variables.get(name, 0.0) >= minimum for name, minimum in requirements.items()):
            return True
        variables = apply_variable_deltas(state.state_variable_specs, variables, deltas)
        if variables is None:
            return True
    return False


def compose_probe(state, depth, key, control, diagnostics=None):
    actor = f"query_{key}"
    return compose_to_effect(state, "run0", f"mark{depth-1}", max_steps=depth,
        actor=actor, target=f"device_{actor}", actor_roles=["operator"], target_roles=["device"],
        start_states=[] if control == "state" else ["authorization"],
        start_variables={"energy": depth, "permit_units": int(control != "resource")}, search_diagnostics=diagnostics)


def query_batch(state, depth, queries, *, audit=False):
    outputs, work = [], Counter()
    for key, control in queries:
        diagnostics = {} if audit else None
        result = compose_probe(state, depth, key, control, diagnostics)
        if audit:
            assert bool(result.primitive_ids) == (control == "valid")
            if result.primitive_ids:
                assert result.resulting_variables == {"energy": 0, "permit_units": 1}
            outputs.append(result.to_dict())
            work.update(diagnostics)
    return outputs, work


def run_arm(state, depth, queries, trials, directory, arm):
    precheck = {"reference": reference_precheck, "off": lambda *_: False}.get(arm)
    patcher = patch("risa.engine.composer._candidate_resources_fail", new=precheck) if precheck else None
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
    depth = manifest["length"]
    count = manifest["queries"]
    for seed_index, seed in enumerate(manifest["world_seeds"]):
        for step in manifest["failure_steps"]:
            state = prepare(seed, depth, step)
            for kind in ("resource", "state"):
                for rate in manifest["failure_percent"]:
                    if kind == "state" and rate == 0:
                        continue
                    failures = count * rate // 100
                    controls = [kind] * failures + ["valid"] * (count - failures)
                    Random(seed + step).shuffle(controls)
                    queries = [(f"{seed}_{step}_{i}", control) for i, control in enumerate(controls)]
                    with TemporaryDirectory() as tmp:
                        order = ["reference", "off", "optimized"]
                        rotate = (seed_index + step + failures) % len(order)
                        arms = {arm: run_arm(state, depth, queries, manifest["trials"], Path(tmp) / arm, arm)
                                for arm in order[rotate:] + order[:rotate]}
                    for field in ("result", "snapshot"):
                        assert len({arm[field] for arm in arms.values()}) == 1
                    expected = failures if kind == "resource" else 0
                    for arm in ("reference", "optimized"):
                        assert arms[arm]["work"]["candidate_resource_rejections"] == expected
                    assert arms["off"]["work"]["candidate_resource_rejections"] == 0
                    completed_steps = (count - failures) * depth
                    assert arms["off"]["work"]["candidate_step_attempts"] == completed_steps + failures * step
                    for arm in ("reference", "optimized"):
                        failed_steps = failures * step if kind == "state" else 0
                        assert arms[arm]["work"]["candidate_step_attempts"] == completed_steps + failed_steps
                    rows.append(dict(seed=seed, step=step, kind=kind, rate=rate, failures=failures, arms=arms))
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(evaluate(json.loads(MANIFEST.read_text())), sort_keys=True) + "\n")
