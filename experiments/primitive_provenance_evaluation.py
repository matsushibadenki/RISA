"""Compare version-pinned adoption with baseline and full panel rechecking."""
from dataclasses import replace
from hashlib import sha256
from itertools import combinations, product
import json
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from time import process_time

from experiments.independent_growth_evaluation import fixture, measure
from experiments.primitive_signal_evaluation import controls
from risa.core.state import RisaState
from risa.engine.persistence import load_state, save_state
from risa.engine.primitive_validation import publish_validation_observation, validate_primitive_observations
from risa.engine.runtime import TrainingOptions, train_events

MANIFEST = Path(__file__).with_name("g3_primitive_provenance_manifest.json")
SOURCE = "independent-transition-panel"
MEASUREMENT_SOURCE = "factorial-transfer"


def transfer_requests(spec, families):
    """Generate factorial requests directly from the task contract."""
    cases = []
    factors = product(range(families), ("a", "b"), (False, True), (2, 3, 5),
                      ("intact", "no_token", "no_connection", "identity", "actor_role", "target_role"))
    for family, start, self_bound, energy, variation in factors:
        finish = "b" if start == "a" else "a"
        actor = f"factorial:{spec['measurement_seed']}:{len(cases)}"
        states = ["ambient"]
        if variation != "no_token":
            states.append("token")
        if variation != "no_connection":
            states.append("connected")
        cases.append(dict(id=actor, actor=actor,
                          target=actor if self_bound ^ (variation == "identity") else f"device:{actor}",
                          actor_roles=["autonomous" if self_bound else "operator"] if variation != "actor_role" else ["visitor"],
                          target_roles=["self_unit" if self_bound ^ (variation == "target_role") else "remote_unit"],
                          states=states, energy=energy, start_action=f"g{family}_prepare_{start}",
                          goal=f"g{family}_done_{finish}", category="unseen_path",
                          expected=spec["rule"] == "independent" and variation == "intact" and energy >= 3))
    Random(spec["measurement_seed"]).shuffle(cases)
    return cases


def audit_partitions(training, observations, cases, source_lineage):
    """Reject shared origins even when individual record IDs or source labels differ."""
    partitions = {
        "training": {
            "origin": {source_lineage[event.source] for event in training},
            "entity": {entity for event in training for entity in (event.actor, event.target) if entity},
        },
        "validation": {
            "origin": {source_lineage[source] for source, _ in observations},
            "entity": {case[field] for _, case in observations for field in ("actor", "target")},
        },
        "measurement": {
            "origin": {source_lineage[MEASUREMENT_SOURCE]},
            "entity": {case[field] for case in cases for field in ("actor", "target")},
        },
    }
    for left, right in combinations(partitions, 2):
        for field, keys in partitions[left].items():
            overlap = keys & partitions[right][field]
            if overlap:
                raise ValueError(f"{left}/{right} share {field}: {sorted(overlap)}")
    return {name: {key: len(values) for key, values in keys.items()}
            for name, keys in partitions.items()}


def install_panels(state, spec):
    panels = {}
    correction = None
    for primitive in sorted(state.structural_primitives.values(), key=lambda p: p.id):
        if primitive.adopted or len(primitive.evidence_event_ids) < 2:
            continue
        action = next(iter(primitive.input_conditions)).removeprefix("process:")
        support = state.events_by_id[min(primitive.evidence_event_ids)]
        probes = controls(spec, spec["seed"], action, support)
        refs = []
        for i, case in enumerate(probes):
            observation_id = f"{primitive.id}:{i}"
            refs.append((SOURCE, observation_id, 1))
            publish_validation_observation(state, SOURCE, observation_id, 1, case)
        assert validate_primitive_observations(state, primitive.id, refs)
        panels[primitive.id] = refs
        if action == "g0_prepare_a" and support.actor != support.target:
            correction = (primitive.id, refs[0][1], probes[0])
    assert correction is not None
    return panels, correction


def roundtrip(state, cases, result):
    with TemporaryDirectory() as tmp:
        start = process_time()
        save_state(state, tmp)
        save_cpu = process_time() - start
        path = Path(tmp) / "state.json"
        before = path.read_bytes()
        start = process_time()
        restored = load_state(tmp)
        load_cpu = process_time() - start
        assert state.to_dict() == restored.to_dict()
        assert result == measure(restored, cases, False)[1]
        save_state(restored, tmp)
        assert before == path.read_bytes()
    return dict(saved_bytes=len(before), save_cpu=save_cpu, load_cpu=load_cpu,
                snapshot_sha256=sha256(before).hexdigest(),
                result_sha256=sha256(json.dumps(result, sort_keys=True).encode()).hexdigest())


def run(manifest):
    rows = []
    for spec in manifest["worlds"]:
        episodes, _ = fixture(spec, manifest["families"], balanced=True)
        training = [e for episode in episodes[:manifest["training_episodes"]] for e in episode]
        baseline = train_events(RisaState(), training, TrainingOptions(enable_metabolism=False, enable_replay=False))
        cases = transfer_requests(spec, manifest["families"])
        before, before_answers = measure(baseline, cases, False)
        before.update(roundtrip(baseline, cases, before_answers))
        verified = RisaState.from_dict(baseline.to_dict())
        start = process_time()
        panels, (affected, observation, old_case) = install_panels(verified, spec)
        validation_cpu = process_time() - start
        observations = [(json.loads(key)[0], record["case"])
                        for key, record in verified.primitive_validation_observations.items()]
        partition_audit = audit_partitions(training, observations, cases, manifest["source_lineage"])
        verified_payload = verified.to_dict()
        accepted = sum(p.adopted for p in verified.structural_primitives.values()) - sum(
            p.adopted for p in baseline.structural_primitives.values()
        )
        after, after_answers = measure(verified, cases, False)
        after.update(roundtrip(verified, cases, after_answers))
        corrected = replace(old_case, expected=None)
        correction_results = {}
        for arm in ("selective", "full_recheck"):
            state = RisaState.from_dict(verified_payload)
            start = process_time()
            assert publish_validation_observation(state, SOURCE, observation, 2, corrected) == (affected,)
            checks = 0
            if arm == "full_recheck":
                for primitive_id, refs in panels.items():
                    latest = [(source, key, 2 if key == observation else rev) for source, key, rev in refs]
                    checks += 1
                    assert validate_primitive_observations(state, primitive_id, latest) == (primitive_id != affected)
            correction_cpu = process_time() - start
            assert not publish_validation_observation(state, SOURCE, observation, 1, old_case)
            assert not publish_validation_observation(state, SOURCE, observation, 2, corrected)
            assert not validate_primitive_observations(state, affected, panels[affected])
            result, answers = measure(state, cases, False)
            result.update(roundtrip(state, cases, answers))
            assert not state.structural_primitives[affected].validation_observation_revisions
            for primitive_id in panels.keys() - {affected}:
                assert state.structural_primitives[primitive_id].validation_observation_revisions
            correction_results[arm] = dict(result, correction_cpu=correction_cpu, panels_rechecked=checks)
            if arm == "selective":
                reference = state.to_dict(), answers
            else:
                assert reference == (state.to_dict(), answers)
                assert result["snapshot_sha256"] == correction_results["selective"]["snapshot_sha256"]
        rows.append(dict(spec=spec, cases=len(cases), registered_panels=len(panels), newly_adopted=accepted,
                         partition_audit=partition_audit, validation_cpu=validation_cpu, baseline=before, verified=after, **correction_results))
    return dict(manifest=manifest, rows=rows)


if __name__ == "__main__":
    import sys

    Path(sys.argv[1]).write_text(json.dumps(run(json.loads(MANIFEST.read_text())), sort_keys=True) + "\n")
