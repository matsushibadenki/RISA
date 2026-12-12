"""Evaluate supplied long hypotheses using independent native adoption panels."""
from collections import Counter, defaultdict
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import process_time

from experiments.candidate_order_evaluation import fixture, seeded_candidate
from experiments.independent_growth_evaluation import factorized_table
from experiments.temporal_candidate_evaluation import _paired_bootstrap_interval
from risa.core.state import RisaState
from risa.engine.candidate_discovery import evaluate_unnamed_candidate, rebuild_candidate_inference_index
from risa.engine.composer import compose_to_effect
from risa.engine.persistence import load_state, save_state
from risa.engine.runtime import TrainingOptions, train_events

MANIFEST = Path(__file__).with_name("g3_long_candidate_manifest.json")


def panel(manifest, seed, depth, partition):
    cases = []
    for repeat in range(manifest["partition_repeats"]):
        for control in manifest["controls"]:
            actor = f"{partition}_{seed}_{depth}_{repeat}_{control}"
            cases.append((actor, control, dict(
                actor=actor, target=actor if control == "identity" else f"device_{actor}",
                actor_roles=["visitor" if control == "role" else "operator"], target_roles=["device"],
                start_variables={"energy": depth + repeat % 3 if control != "energy" else depth - 1},
                max_steps=depth - (control == "budget"),
            )))
    return cases


def measure(state, depth, cases, enables_candidate):
    results, correct, negatives = [], [], []
    work = Counter()
    work_by_control = defaultdict(Counter)
    cpu = 0
    candidate_solutions = 0
    for _, control, query in cases:
        diagnostics = {}
        start = process_time()
        result = compose_to_effect(state, "run0", f"mark{depth - 1}", **query,
                                   enable_candidate_concepts=enables_candidate, search_diagnostics=diagnostics)
        cpu += process_time() - start
        work.update(diagnostics)
        work_by_control[control].update(diagnostics)
        order = [int(item.removeprefix("process:run")) for path in result.supporting_paths
                 if "precedes" not in path for item in path if item.startswith("process:run")]
        valid = order == [0, 2, 1, *range(3, depth)] and result.resulting_variables == {
            "energy": query["start_variables"]["energy"] - depth}
        accepted = bool(result.primitive_ids)
        assert not accepted or valid
        correct.append(int(valid if control == "valid" else not accepted))
        if control != "valid":
            negatives.append(int(accepted))
        candidate_solutions += bool(accepted and result.primitive_ids[0].startswith("derived:"))
        results.append(result.to_dict())
    return dict(correct=correct, negatives=negatives, candidate_solutions=candidate_solutions,
                solved=sum(score for (_, control, _), score in zip(cases, correct) if control == "valid"),
                cpu=cpu, work=dict(work), work_by_control=dict(work_by_control),
                result_sha256=sha256(json.dumps(results, sort_keys=True).encode()).hexdigest()), results


def measure_roundtrip(model, depth, cases, enabled):
    metrics, expected = measure(model, depth, cases, enabled)
    with TemporaryDirectory() as directory:
        path = Path(directory) / "state.json"
        start = process_time()
        save_state(model, directory)
        save_cpu = process_time() - start
        before = path.read_bytes()
        start = process_time()
        restored = load_state(directory)
        restore_cpu = process_time() - start
        assert expected == measure(restored, depth, cases, enabled)[1]
        save_state(restored, directory)
        assert before == path.read_bytes()
    return dict(metrics, saved_bytes=len(before), save_cpu=save_cpu, restore_cpu=restore_cpu,
                snapshot_sha256=sha256(before).hexdigest())


def evaluate(manifest, *, audit_native=False):
    rows = []
    for seed in manifest["seeds"]:
        for depth in manifest["depths"]:
            for repeats in manifest["training_repeats"]:
                events = fixture(seed, depth, repeats)
                state = train_events(RisaState(), events, TrainingOptions(enable_metabolism=False, enable_replay=False))
                hypothesis = seeded_candidate(events, [0, 2, 1, *range(3, depth)], "long_permit")
                hypothesis.lifecycle_status = "proposed"
                # A simple description-length proxy for encoding each observed
                # Event separately versus a shared schema plus its references.
                hypothesis.description_length_delta = (
                    sum(len(json.dumps(event.to_dict(), sort_keys=True)) for event in events)
                    - len(json.dumps(hypothesis.to_dict(), sort_keys=True))
                )
                state.unnamed_concept_candidates[hypothesis.id] = hypothesis
                arms = {}
                adoption = []
                partitions = {name: panel(manifest, seed, depth, name)
                              for name in ("development", "final", "measurement")}
                seen = {entity for event in events for entity in (event.actor, event.target)}
                for cases in partitions.values():
                    identities = {query[field] for _, _, query in cases for field in ("actor", "target")}
                    assert not seen & identities
                    seen.update(identities)
                adoption_start = process_time()
                for i, name in enumerate(("development", "final")):
                    cases = partitions[name]
                    probe = deepcopy(state)
                    probe.unnamed_concept_candidates[hypothesis.id].lifecycle_status = "adopted"
                    rebuild_candidate_inference_index(probe)
                    on, _ = measure(probe, depth, cases, True)
                    off, _ = measure(state, depth, cases, False)
                    lower, upper = _paired_bootstrap_interval(on["correct"], off["correct"],
                                                              manifest["bootstrap_samples"], seed + i)
                    evaluate_unnamed_candidate(state, hypothesis.id, partition=name,
                        evaluation_event_ids=[case[0] for case in cases], prediction_delta=0.0,
                        prediction_delta_ci_lower=0.0,
                        composition_delta=(sum(on["correct"]) - sum(off["correct"])) / len(cases),
                        composition_delta_ci_lower=lower,
                        false_generalization_delta=(sum(on["negatives"]) - sum(off["negatives"])) / len(on["negatives"]),
                        minimum_gain=manifest["minimum_gain"])
                    adoption.append(dict(partition=name, status=hypothesis.lifecycle_status,
                                         candidate_solutions=on["candidate_solutions"], lower=lower, upper=upper))
                    if hypothesis.lifecycle_status == "rejected":
                        break
                adoption_cpu = process_time() - adoption_start
                cases = partitions["measurement"]
                for arm, model in (("on", state), ("off", state), ("table", factorized_table(state))):
                    arms[arm] = measure_roundtrip(model, depth, cases, arm == "on")
                if audit_native:
                    # Train independently so even the supplied adoption panels cannot
                    # affect discovery, query results or the native snapshot.
                    native = train_events(RisaState(), fixture(seed, depth, repeats),
                                          TrainingOptions(enable_metabolism=False, enable_replay=False))
                    candidates = native.unnamed_concept_candidates.values()
                    lengths = [len(c.structural_schema.get("steps", [])) for c in candidates
                               if c.structural_schema.get("kind") == "temporal_sequence"]
                    arms["native"] = dict(
                        measure_roundtrip(native, depth, cases, True),
                        proposals=len(candidates), temporal_lengths=sorted(lengths),
                        adopted=sum(c.lifecycle_status == "adopted" for c in candidates),
                    )
                rows.append(dict(seed=seed, depth=depth, repeats=repeats, adoption=adoption, adoption_cpu=adoption_cpu, arms=arms))
    return rows


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--audit-native", action="store_true",
                        help="Also measure the trained model without injecting a hypothesis.")
    args = parser.parse_args()
    rows = evaluate(json.loads(MANIFEST.read_text()), audit_native=args.audit_native)
    args.output.write_text(json.dumps(rows, sort_keys=True) + "\n")
