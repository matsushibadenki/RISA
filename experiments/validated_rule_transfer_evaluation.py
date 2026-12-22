"""Four-arm rule transfer on fixed source, recipient and query partitions."""

from argparse import ArgumentParser
from collections import Counter
from dataclasses import replace
from hashlib import sha256
from itertools import product
import json
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from time import perf_counter, process_time

from experiments.factorized_table import IncrementalFactorizedTable
from experiments.validated_rule_transfer import ValidatedRuleTransfer, archive_verified_rules
from risa.core.models import Event, StateVariableSpec, TransitionApplication
from risa.core.state import RisaState
from risa.engine.composer import compose_to_effect
from risa.engine.persistence import load_state, save_state
from risa.engine.primitive_validation import (
    PrimitiveValidationCase, publish_validation_observation, validate_primitive_observations,
)
from risa.engine.runtime import TrainingOptions, train_events

MANIFEST = Path(__file__).with_name("g4_validated_rule_transfer_manifest.json")
FROZEN_SHA256 = "b0e17806da42881c39828bbf2ea70bbe4794ea77c65600baf5bc89cef2390a75"
ARMS = ("scratch", "factorized", "fixed", "local")
OPTIONS = TrainingOptions(enable_metabolism=False, enable_replay=False)
ACTOR_ROLE, TARGET_ROLE = "operator", "device"


def namespace(world_id):
    return {name: f"w{world_id}_{name}" for name in (
        "energy", "token", "connected", "checked", "ready",
        "authorize", "authorized", "release", "released",
    )}


def names(labels, route):
    action, goal = (("authorize", "authorized"), ("release", "released"))[route]
    return labels[action], labels[goal]


def demonstrations(manifest, world, minima, routes, partition, repeats):
    labels = namespace(world)
    events = []
    for route, repeat in product(routes, range(repeats)):
        action, goal = names(labels, route)
        actor = f"{world}_{partition}_{route}_{repeat}"
        states = [labels["token"], labels["connected"]]
        events.append(Event(
            id=f"event_{actor}", timestamp=len(events) + 1, actor=actor, target=f"device_{actor}",
            source=f"{world}_{partition}", episode_id=actor, action=action,
            actor_roles=[ACTOR_ROLE], target_roles=[TARGET_ROLE],
            preconditions=states, observed_states_before=states, before_state_observed=True,
            consumed_states=[labels["token"]], observed_effects=[goal, labels["checked"]],
            numeric_preconditions={labels["energy"]: minima[route]},
            state_variable_deltas={labels["energy"]: manifest["energy_delta"]},
            state_variable_specs={labels["energy"]: StateVariableSpec("unit", 0, manifest["energy_capacity"])},
        ))
    return events


def truth(manifest, labels, route, minimum, query):
    """Independent outcome oracle used only to generate observations and score."""
    energy = labels["energy"]
    start = query["start_variables"][energy]
    if (query["actor"] == query["target"] or query["actor_roles"] != [ACTOR_ROLE]
            or query["target_roles"] != [TARGET_ROLE] or not query["max_steps"]
            or not {labels["token"], labels["connected"]} <= set(query["start_states"])
            or start < minimum):
        return None
    added = sorted([names(labels, route)[1], labels["checked"]])
    removed = [labels["token"]]
    delta = manifest["energy_delta"]
    return TransitionApplication(
        added_states=added, removed_states=removed,
        resulting_states=sorted((set(query["start_states"]) - set(removed)) | set(added)),
        variable_deltas={energy: delta}, resulting_variables={energy: start + delta},
    )


def query_inputs(manifest, labels, actor, energy, condition, extra_state):
    states = [labels["token"], labels["connected"]]
    if condition in {"no_token", "no_connection"}:
        states.remove(labels["token" if condition == "no_token" else "connected"])
    if extra_state:
        states.append(labels["ready"])
    return dict(
        actor=actor, target=actor if condition == "same_identity" else f"device_{actor}",
        actor_roles=["visitor" if condition == "wrong_actor_role" else ACTOR_ROLE],
        target_roles=["cargo" if condition == "wrong_target_role" else TARGET_ROLE],
        start_states=states, start_variables={labels["energy"]: energy},
        max_steps=0 if condition == "empty_budget" else manifest["max_steps"],
    )


def confirmation(manifest, world, route, energies, truth_minimum):
    labels = namespace(world)
    panel = []
    # Both revisions inspect the same underlying trials at the old and new
    # boundaries. IDs and inputs stay fixed while observed outcomes may change.
    for i, (energy, condition) in enumerate(
        [(value, "intact") for value in energies] +
        [(max(energies), value) for value in manifest["query_conditions"]
         if value not in {"intact", "empty_budget"}]
    ):
        source = f"{world}_confirmation_{i % 2}"
        observation_id = f"trial_{route}_{i}"
        query = query_inputs(manifest, labels, f"{source}_{observation_id}", energy, condition, False)
        case = PrimitiveValidationCase(
            query["actor"], query["target"], tuple(query["actor_roles"]), tuple(query["target_roles"]),
            tuple(query["start_states"]), tuple(query["start_variables"].items()),
            truth(manifest, labels, route, truth_minimum, query), names(labels, route)[0],
        )
        panel.append((source, observation_id, case))
    return panel


def publish(state, panel, revision):
    refs = []
    for source, observation_id, case in panel:
        publish_validation_observation(state, source, observation_id, revision, case)
        refs.append((source, observation_id, revision))
    return refs


def keys(refs):
    return [json.dumps([source, name], separators=(",", ":")) for source, name, _ in refs]


def validate_native(state, action, refs):
    for row in state.structural_primitives.values():
        if f"process:{action}" in row.input_conditions:
            validate_primitive_observations(state, row.id, refs)


def train_donor(manifest, spec):
    donor, minima = spec["id"], spec["minima"]
    model = train_events(RisaState(), demonstrations(
        manifest, donor, minima, (0, 1), "donor_train", manifest["donor_repeats"],
    ), OPTIONS)
    for route, minimum in enumerate(minima):
        panel = confirmation(manifest, donor, route, [minimum - 1, minimum], minimum)
        refs = publish(model, panel, 1)
        validate_native(model, names(namespace(donor), route)[0], refs)
    assert len(model.structural_primitives) == 2
    assert all(row.adopted and row.validation_observation_revisions for row in model.structural_primitives.values())
    return model


def query_panel(manifest, world):
    labels = namespace(world)
    cases = []
    for i, (route, energy, condition, extra_state) in enumerate(product(
        (0, 1), manifest["query_energies"], manifest["query_conditions"], (False, True)
    )):
        query = query_inputs(manifest, labels, f"{world}_query_{i}", energy, condition, extra_state)
        cases.append((route, query))
    Random(world).shuffle(cases)
    return cases


def measure(view, target, transfer, labels, panel):
    results, proofs = [], {}
    work = Counter()
    for route, query in panel:
        action, goal = names(labels, route)
        diagnostics = {}
        result = compose_to_effect(view, action, goal, **query, enable_candidate_concepts=False,
                                   search_diagnostics=diagnostics)
        work.update(diagnostics)
        results.append(result.to_dict())
        for rule_id in result.primitive_ids:
            if rule_id not in proofs:
                if transfer is None:
                    row = view.structural_primitives[rule_id]
                    proofs[rule_id] = dict(events={event_id: target.events_by_id[event_id].to_dict()
                                                   for event_id in sorted(row.evidence_event_ids)},
                                           pins=row.validation_observation_revisions)
                else:
                    proofs[rule_id] = transfer.proof(target, view, rule_id)
    return results, proofs, dict(work)


def score(manifest, labels, minima, panel, results):
    counts = Counter(positive=0, negative=0, correct=0, false_accepts=0, missed=0, wrong_outcomes=0)
    for (route, query), answer in zip(panel, results, strict=True):
        expected = truth(manifest, labels, route, minima[route], query)
        accepted = bool(answer["primitive_ids"])
        if expected is None:
            counts["negative"] += 1
            counts["false_accepts"] += accepted
        else:
            counts["positive"] += 1
            if not accepted:
                counts["missed"] += 1
                continue
            matches = len(answer["primitive_ids"]) == 1 and all(
                answer[field] == getattr(expected, field)
                for field in ("added_states", "removed_states", "variable_deltas", "resulting_variables")
            )
            counts["correct"] += matches
            counts["wrong_outcomes"] += not matches
    return dict(counts)


def timed(cost, stage, function, *args, **kwargs):
    cpu, wall = process_time(), perf_counter()
    result = function(*args, **kwargs)
    elapsed = cost.setdefault(stage, {"cpu": 0., "wall": 0.})
    elapsed["cpu"] += process_time() - cpu
    elapsed["wall"] += perf_counter() - wall
    return result


def save_snapshot(root, target, transfer):
    save_state(target, root)
    if transfer is not None:
        (root / "transfer.json").write_text(
            json.dumps(transfer.to_dict(), sort_keys=True, separators=(",", ":")), encoding="utf-8"
        )


def load_snapshot(root):
    payload = root / "transfer.json"
    target = load_state(root)
    transfer = None
    if payload.exists():
        transfer = ValidatedRuleTransfer.from_dict(json.loads(payload.read_text(encoding="utf-8")), target)
    return target, transfer


def snapshot_bytes(root):
    return {path.name: path.read_bytes() for path in root.iterdir() if path.suffix == ".json"}


def planner_view(arm, target, transfer, table, changed):
    if arm == "factorized":
        return table.refresh(target, changed)[0]
    return target if transfer is None else transfer.planner_view(target)


def route_answer(results, panel, route):
    selected = [result for (index, _), result in zip(panel, results[0], strict=True) if index == route]
    proof_ids = {rule_id for result in selected for rule_id in result["primitive_ids"]}
    return selected, {rule_id: results[1][rule_id] for rule_id in proof_ids}


def reject_edit(target, transfer, ids, refs, variable, panel, labels):
    """Present a contradictory independent outcome to a staged edit."""
    bad_target = RisaState.from_dict(target.to_dict())
    source, observation_id, case = next(
        (source, key, case) for source, key, case in refs if case.expected is not None
    )
    bad_case = replace(case, expected=replace(case.expected, resulting_variables={variable: -1.}))
    publish(bad_target, [(source, observation_id, bad_case)], 3)
    unaffected = transfer.planner_view(bad_target).structural_primitives
    assert f"transferred:{ids[0]}" not in unaffected
    assert f"transferred:{ids[1]}" in unaffected
    before = transfer.admissions.copy()
    assert not transfer.admit(bad_target, ids[0], keys(refs), correct_variable=variable)
    assert before == transfer.admissions
    return measure(transfer.planner_view(target), target, transfer, labels, panel)


def evaluate_arm(manifest, spec, world, donor, arm, root):
    labels = namespace(world)
    donor_labels = namespace(spec["id"])
    minima = spec["minima"]
    corrected = [minima[0] + manifest["minimum_increase"], minima[1]]
    minimum_bands = [list(range(minima[0] - 1, corrected[0] + 1)), [minima[1] - 1, minima[1]]]
    aligned_panels = [confirmation(manifest, world, route, minimum_bands[route], minima[route])
                      for route in (0, 1)]
    drift_panel = confirmation(manifest, world, 0, minimum_bands[0], corrected[0])
    panel = query_panel(manifest, world)
    warm = demonstrations(manifest, world, minima, (1,), "warm", manifest["recipient_warmup_repeats"])
    late = demonstrations(manifest, world, corrected, (0,), "late", manifest["recipient_late_repeats"])
    local_entities = {value for _, query in panel for value in (query["actor"], query["target"])}
    panel_entities = {value for group in aligned_panels + [drift_panel] for _, _, case in group
                      for value in (case.actor, case.target)}
    train_entities = {value for event in warm + late for value in (event.actor, event.target)}
    donor_entities = {value for event in donor.events_by_id.values() for value in (event.actor, event.target)}
    assert not any(first & second for i, first in enumerate(
        (local_entities, panel_entities, train_entities, donor_entities))
        for second in (local_entities, panel_entities, train_entities, donor_entities)[i + 1:])

    costs, phases, outputs = {}, {}, {}
    target, table = RisaState(), IncrementalFactorizedTable()
    transfer = None
    source_ids = {}
    if arm in {"fixed", "local"}:
        transfer = timed(costs, "mapping", ValidatedRuleTransfer, donor,
                         {donor_labels[key]: value for key, value in labels.items()})
        source_ids = {route: next(rule_id for rule_id, row in transfer.projected.items()
                                  if row.input_conditions == {f"process:{names(labels, route)[0]}"})
                      for route in (0, 1)}

    for phase in manifest["phases"]:
        changed = []
        if phase == "aligned":
            changed = [event.id for event in warm]
            timed(costs, "recipient_learning", train_events, target, warm, OPTIONS)
            for route, cases in enumerate(aligned_panels):
                refs = timed(costs, "observation_delivery", publish, target, cases, 1)
                timed(costs, "native_validation", validate_native, target, names(labels, route)[0], refs)
                if transfer is not None:
                    assert timed(costs, "transfer_validation", transfer.admit, target, source_ids[route], keys(refs))
        elif phase == "corrected":
            drift_refs = timed(costs, "observation_delivery", publish, target, drift_panel, 2)
            if arm == "local":
                assert timed(costs, "transfer_validation", transfer.admit, target, source_ids[0], keys(drift_refs),
                             correct_variable=labels["energy"])
        else:
            changed = [event.id for event in late]
            timed(costs, "recipient_learning", train_events, target, late, OPTIONS)
            timed(costs, "native_validation", validate_native, target, names(labels, 0)[0], drift_refs)

        view = timed(costs, "view", planner_view, arm, target, transfer, table, changed)
        result = timed(costs, "query", measure, view, target, transfer, labels, panel)
        outputs[phase] = result
        if phase != "aligned":
            assert route_answer(outputs["aligned"], panel, 1) == route_answer(result, panel, 1)
        phase_root = root / phase
        timed(costs, "save", save_snapshot, phase_root, target, transfer)
        restored, restored_transfer = timed(costs, "cold_restore", load_snapshot, phase_root)
        restored_view = timed(costs, "cold_restore", planner_view, arm, restored, restored_transfer,
                              IncrementalFactorizedTable(), restored.events_by_id)
        assert result == timed(costs, "cold_query", measure, restored_view, restored, restored_transfer, labels, panel)
        canonical = snapshot_bytes(phase_root)
        verify_root = root / f"{phase}_verify"
        save_snapshot(verify_root, restored, restored_transfer)
        assert canonical == snapshot_bytes(verify_root)
        phases[phase] = dict(
            score=score(manifest, labels, minima if phase == "aligned" else corrected, panel, result[0]),
            work=result[2], bytes=sum(map(len, canonical.values())),
            snapshot_sha256={name: sha256(data).hexdigest() for name, data in canonical.items()},
            result_sha256=sha256(json.dumps(result, sort_keys=True).encode()).hexdigest(),
        )
        if phase == "corrected" and arm == "local":
            assert result == timed(costs, "rejected_edit", reject_edit, target, transfer, source_ids,
                                   drift_panel, labels["energy"], panel, labels)
            rejected_root = root / "rejected_edit"
            timed(costs, "rejected_edit", save_snapshot, rejected_root, target, transfer)
            assert snapshot_bytes(rejected_root) == canonical
            before, before_transfer = timed(costs, "rollback", load_snapshot, root / "aligned")
            before_view = timed(costs, "rollback", before_transfer.planner_view, before)
            assert outputs["aligned"] == timed(costs, "rollback", measure, before_view, before,
                                               before_transfer, labels, panel)
            rollback_root = root / "rollback"
            timed(costs, "rollback", save_snapshot, rollback_root, before, before_transfer)
            assert snapshot_bytes(rollback_root) == snapshot_bytes(root / "aligned")
        phases[phase]["recipient_cumulative"] = {
            metric: sum(stage[metric] for stage in costs.values()) for metric in ("cpu", "wall")
        }

    return dict(phases=phases, costs=costs, admission_checks=0 if transfer is None else transfer.checks,
                target_events=len(warm) + len(late),
                target_observation_deliveries=sum(map(len, aligned_panels)) + len(drift_panel))


def run(manifest, *, full_archive=False):
    results = []
    for spec in manifest["donors"]:
        source_cost = {}
        donor = timed(source_cost, "source_learning_and_validation", train_donor, manifest, spec)
        donor_before = donor.to_dict()
        archive = donor if full_archive else timed(source_cost, "source_export", archive_verified_rules, donor)
        archive_before = archive.to_dict()
        recipients = []
        for world in spec["recipients"]:
            arms = {}
            for arm in ARMS:
                with TemporaryDirectory() as tmp:
                    arms[arm] = evaluate_arm(manifest, spec, world, archive, arm, Path(tmp))
            for phase in manifest["phases"]:
                assert all(row["phases"][phase]["score"]["false_accepts"] <=
                           manifest["acceptance"]["max_false_accepts"] for row in arms.values())
                assert all(row["phases"][phase]["score"]["wrong_outcomes"] == 0 for row in arms.values())
            assert (arms["local"]["phases"]["corrected"]["score"]["correct"]
                    - arms["fixed"]["phases"]["corrected"]["score"]["correct"]
                    >= manifest["acceptance"]["minimum_corrected_gain_over_fixed"])
            assert arms["local"]["phases"]["corrected"]["score"]["missed"] == 0
            assert all(row["phases"]["late_demonstrations"]["score"]["missed"] == 0
                       for row in arms.values())
            assert len({(row["target_events"], row["target_observation_deliveries"])
                        for row in arms.values()}) == 1
            recipients.append(dict(world=world, arms=arms))
        assert donor_before == donor.to_dict()
        assert archive_before == archive.to_dict()
        results.append(dict(donor=spec["id"], source_cost=source_cost, source_events=len(donor.events_by_id),
                            source_confirmation_observations=len(donor.primitive_validation_observations),
                            recipients=recipients))
    return results


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--full-archive", action="store_true", help="retain the whole donor snapshot")
    args = parser.parse_args()
    encoded = MANIFEST.read_bytes()
    if sha256(encoded).hexdigest() != FROZEN_SHA256:
        raise ValueError("the frozen experimental protocol changed")
    print(json.dumps(run(json.loads(encoded), full_archive=args.full_archive), indent=2, sort_keys=True))
