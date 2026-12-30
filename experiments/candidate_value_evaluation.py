"""Independent, matched-planner G3.4 comparison with cold persistence audits."""

import argparse
from collections import Counter
from dataclasses import asdict, replace
from hashlib import sha256
import json
from pathlib import Path
from random import Random
from statistics import quantiles, median
from tempfile import TemporaryDirectory
from time import perf_counter, process_time

from experiments.candidate_value_workloads import build_workload, cases
from experiments.competing_signatures_evaluation import OPTIONS, validate
from experiments.concrete_transition_table import ConcreteReadout, ConcreteTransitionTable
from experiments.discovered_plan_evaluation import chain_proposals, check_result, replay_valid
from experiments.factorized_table import IncrementalFactorizedTable
from experiments.snapshot_storage import compact_snapshot_breakdown
from risa.core.state import RisaState
from risa.engine.candidate_discovery import candidate_evaluation_view
from risa.engine.composer import compose_to_effect
from risa.engine.graph_builder import ingest_event
from risa.engine.learner import link_temporal_precedence
from risa.engine.persistence import SnapshotValidationCache, load_state, save_state
from risa.engine.runtime import train_events
from risa.engine.state_variables import merge_state_variable_specs

MANIFEST = Path(__file__).with_name("g3_candidate_value_manifest.json")
FROZEN_SHA256 = "e78d719ec5217bc12362bbfd3fef900a69f4b21ab10d8a2409ba3230a5fc478e"
ARMS = ("concrete", "factorized", "off", "on")
JOINT_CONTROLS = frozenset(("lost_state", "role", "target_role", "identity", "signature_conflict", "context_swap"))


def compact(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode()


def timed(cost, stage, func, *args, **kwargs):
    cpu, wall = process_time(), perf_counter()
    result = func(*args, **kwargs)
    elapsed = cost.setdefault(stage, {"cpu": 0., "wall": 0.})
    elapsed["cpu"] += process_time() - cpu
    elapsed["wall"] += perf_counter() - wall
    return result


def ingest_table_events(model, events):
    """Only observed contracts and precedence are needed for the controls."""
    model.state_variable_specs = merge_state_variable_specs(model.state_variable_specs, events)
    previous = {}
    for event in events:
        assert event.id not in model.events_by_id
        ingest_event(model, event, enable_coactivation=OPTIONS.enable_coactivation)
        for group, output in event.state_group_updates.items():
            model.exclusive_state_groups.setdefault(group, set()).add(f"state:{output}")
        link_temporal_precedence(model, previous.get(event.episode_id), event)
        previous[event.episode_id] = event


def event_matches(event, step):
    return (
        set(event.preconditions) == set(step["requires"])
        and set(event.observed_effects) == set(step["effects"])
        and set(event.consumed_states) == set(step["consumes"])
        and event.state_group_updates == step["updates"]
        and event.numeric_preconditions == {"energy": step["energy_min"]}
        and event.state_variable_deltas.get("energy", 0) == step["delta"]
    )


def proof(state, result, ledger):
    if not result.primitive_ids:
        return set(), {}, {}
    first = result.primitive_ids[0]
    if first.startswith("derived:"):
        candidate = state.unnamed_concept_candidates[result.supporting_paths[0][0]]
        witnesses = set(candidate.supporting_event_ids)
        records = {key: ledger[key] for key in candidate.evaluation_event_ids}
        return witnesses, {"rule": candidate.to_dict(), "labels": records}, {}
    supports = {key: sorted(state.structural_primitives[key].evidence_event_ids) for key in result.primitive_ids}
    return {id_ for events in supports.values() for id_ in events}, {}, supports


def prepare_queries(panel, actions, contracts):
    return [(variant, case, dict(case.query, start_action=actions[0], target_effect=contracts[variant]["goal"]))
            for variant, case in panel]


def audit(reader, enabled, state, requests, actions, contracts, ledger, *, audit_cases=None, event_check=event_matches):
    counts = Counter(solved=0, positives=0, false_accepts=0, invalid=0, macros=0,
                     negative=0, joint_false_accepts=0, anchored=0, anchors_solved=0)
    controls = Counter()
    work = Counter()
    results, proofs = [], {}
    for variant, case, query in requests:
        diagnostics = {}
        view = reader(query)
        result = compose_to_effect(view, **query, enable_candidate_concepts=enabled,
                                   search_diagnostics=diagnostics)
        work.update(diagnostics)
        results.append(result.to_dict())
        accepted = bool(result.primitive_ids)
        positive = case.control in {"valid", "seen_binding"}
        counts["positives"] += case.control == "valid"
        counts["anchored"] += case.control == "seen_binding"
        counts["negative"] += not positive
        if not accepted:
            continue
        if not positive:
            controls[case.control] += 1
            counts["false_accepts"] += 1
            counts["joint_false_accepts"] += case.control in JOINT_CONTROLS

        key = tuple(result.primitive_ids)
        if key not in proofs:
            witnesses, candidate, supports = proof(state, result, ledger)
            proofs[key] = dict(candidate=candidate, rows=supports,
                               events={key: state.events_by_id[key].to_dict() for key in sorted(witnesses)})
        if positive:
            expected = audit_cases.get(case.id, case) if audit_cases is not None else case
            valid, macro = check_result(view, contracts[variant], actions, expected, result)
            if valid:
                item = proofs[key]
                for action, step, rule_id in zip(actions, contracts[variant]["steps"], result.primitive_ids, strict=True):
                    witnesses = item["events"] if macro else item["rows"][rule_id]
                    if not any(state.events_by_id[id_].action == action and event_check(state.events_by_id[id_], step)
                               for id_ in witnesses):
                        valid = False
                        break
            counts["invalid"] += not valid
            counts["solved"] += valid and case.control == "valid"
            counts["anchors_solved"] += valid and case.control == "seen_binding"
            counts["macros"] += valid and macro and case.control == "valid"
    return {
        "counts": dict(counts), "false_by_control": dict(controls), "work": dict(work), "results": results,
        "proofs": [{"path": key, **item} for key, item in sorted(proofs.items())],
    }


def adopt(state, protocol, panels, actions, contracts, seed, ledger, *, reuse_primitive_search=False):
    proposed = [item for item in chain_proposals(state)
                if item.lifecycle_status == "proposed"
                and item.structural_schema["steps"][0]["action"] == actions[0]
                and contracts[0]["goal"] in item.structural_schema["goal_effects"]]
    diagnostics = {}
    decisions, _ = validate(state, proposed, protocol, contracts, actions, panels, seed,
                            candidate_evaluation_view, reuse_baseline=True, diagnostics=diagnostics,
                            reuse_primitive_search=reuse_primitive_search)
    for partition in sorted({item["partition"] for item in decisions}):
        for variant, case in panels[partition]:
            outcome = replay_valid(contracts[variant], actions, case.query, actions)
            assert (outcome is not None) == (case.control == "valid")
            expected = None
            if outcome is not None:
                states, energy, removed, _, _ = outcome
                expected = dict(states=sorted(states), energy=energy, removed=sorted(removed))
            ledger[case.id] = dict(asdict(case), partition=partition, expected=expected)
    return decisions, len(proposed), diagnostics["planner_calls"], diagnostics["primitive_search_hits"]


def save_snapshot(state, ledger, directory, *, validation_cache=None):
    save_state(state, directory, validation_cache=validation_cache)
    if ledger:
        (directory / "validation.json").write_bytes(compact(ledger))


def read_snapshot(directory):
    archive = directory / "validation.json"
    return load_state(directory), json.loads(archive.read_bytes()) if archive.exists() else {}


def reader_for(arm, state):
    if arm == "concrete":
        return ConcreteReadout(state)
    return lambda query: state


def queries(reader, requests, enabled, rounds):
    elapsed = []
    for _ in range(rounds):
        for _, _, query in requests:
            before = perf_counter()
            compose_to_effect(reader(query), **query, enable_candidate_concepts=enabled)
            elapsed.append(perf_counter() - before)
    return {"p50_wall": median(elapsed), "p95_wall": quantiles(elapsed, n=100, method="inclusive")[94]}


def audit_partitions(stages, prepared):
    train = {key for stage in stages for event in stage for key in (event.id, event.actor, event.target)}
    previous = set(train)
    for panels, measurement in prepared:
        for name, panel in [*panels.items(), ("measurement", measurement)]:
            keys = {case.id for _, case in panel}
            keys.update(
                case.query[key] for _, case in panel if case.control != "seen_binding" for key in ("actor", "target")
            )
            assert not previous.intersection(keys), name
            for _, case in panel:
                if case.control == "seen_binding":
                    assert case.query["actor"] in train and case.query["target"] in train
            previous.update(keys)


def run_arm(arm, protocol, actions, contracts, stages, prepared, seed, directory, *,
            reuse_primitive_search=False, reuse_save_validation=False):
    enabled = arm == "on"
    learner = RisaState(enable_candidate_discovery=enabled, enable_long_candidate_discovery=enabled,
                        enable_numeric_candidate_links=enabled)
    exact = ConcreteTransitionTable() if arm == "concrete" else None
    table = IncrementalFactorizedTable() if arm == "factorized" else None
    elapsed = Counter()
    ledger = {}
    output = []
    previous_saved = b""
    validation_cache = SnapshotValidationCache() if reuse_save_validation else None
    for index, (events, (panels, panel)) in enumerate(zip(stages, prepared, strict=True)):
        cost, validation = {}, []
        training_stages = {}
        fresh, calls, hits = 0, 0, 0
        if exact is not None or table is not None:
            timed(cost, "ingestion", ingest_table_events, learner, events)
            if exact is not None:
                state = timed(cost, "table_update", exact.append, learner, events)
            else:
                state, processed, _ = timed(cost, "table_update", table.refresh, learner, [e.id for e in events])
                assert processed == len(events)
                state.enable_candidate_discovery = False
        else:
            state = timed(cost, "training", train_events, learner, events, replace(OPTIONS, stage_seconds=training_stages))
            if enabled:
                validation, fresh, calls, hits = timed(
                    cost, "validation", adopt, state, protocol, panels, actions, contracts, seed + index, ledger,
                    reuse_primitive_search=reuse_primitive_search,
                )
            else:
                assert not state.unnamed_concept_candidates
        requests = prepare_queries(panel, actions, contracts)
        read = timed(cost, "prepare_query", reader_for, arm, state)
        warm = timed(cost, "warm_query", queries, read, requests, enabled, protocol["query_rounds_per_epoch"])
        observed = audit(read, enabled, state, requests, actions, contracts, ledger)
        execution_off = audit(read, False, state, requests, actions, contracts, ledger) if enabled else None

        timed(cost, "save", save_snapshot, state, ledger, directory, validation_cache=validation_cache)
        raw = (directory / "state.json").read_bytes()
        label_bytes = (directory / "validation.json").read_bytes() if ledger else b""
        backup = directory / "state.json.bak"
        assert (backup.read_bytes() if backup.exists() else b"") == previous_saved
        previous_saved = raw
        restored, restored_ledger = timed(cost, "cold_restore", read_snapshot, directory)
        assert restored_ledger == json.loads(label_bytes or b"{}")
        restored_reader = timed(cost, "cold_restore", reader_for, arm, restored)
        cold = timed(cost, "cold_query", queries, restored_reader, requests[:protocol["cold_queries"]], enabled, 1)
        assert observed == audit(restored_reader, enabled, restored, requests, actions, contracts, restored_ledger)
        if enabled:
            assert execution_off == audit(restored_reader, False, restored, requests, actions, contracts, restored_ledger)
        resave = directory / "audit"
        save_snapshot(restored, restored_ledger, resave)
        assert raw == (resave / "state.json").read_bytes()
        if ledger:
            assert label_bytes == (resave / "validation.json").read_bytes()
        elapsed.update({metric: sum(item[metric] for item in cost.values()) for metric in ("cpu", "wall")})
        epoch = {
            "events": len(learner.events_by_id), "validation_labels": len(ledger), "validation_calls": calls,
            "validation": validation, "proposals": fresh,
            "adopted": sum(item.lifecycle_status == "adopted" for item in chain_proposals(state)),
            "storage": compact_snapshot_breakdown(raw), "saved_bytes": len(raw) + len(label_bytes),
            "ledger_bytes": len(label_bytes), "backup_bytes": backup.stat().st_size if backup.exists() else 0,
            "snapshot_digest": sha256(raw).hexdigest(), "ledger_digest": sha256(label_bytes).hexdigest(),
            "result_digest": sha256(compact(observed)).hexdigest(), "quality": observed["counts"],
            "work": observed["work"], "false_by_control": observed["false_by_control"],
            "timing": dict(warm=warm, cold=cold, costs=cost, cumulative=dict(elapsed),
                           discovery_wall=training_stages.get("candidate_discovery", 0.),
                           primitive_search_hits=hits),
        }
        if execution_off is not None:
            epoch["execution_off"] = dict(
                quality=execution_off["counts"], work=execution_off["work"],
                result_digest=sha256(compact(execution_off)).hexdigest(),
            )
        output.append(epoch)
    return output


def evaluate(protocol, split, *, reuse_primitive_search=False, reuse_save_validation=False):
    results = []
    for family, settings in protocol["families"].items():
        assert not set(settings["development_seeds"]) & set(settings["final_seeds"])
        for seed in settings[f"{split}_seeds"]:
            world, actions, contracts, stages = build_workload(protocol, family, seed)
            prepared = [
                ({name: cases(protocol, world, i, contracts, name)
                  for name in ("development", "final")},
                 cases(protocol, world, i, contracts, "measurement", measurement=True))
                for i in range(len(stages))
            ]
            audit_partitions(stages, prepared)
            for _, measurement in prepared:
                for variant, case in measurement:
                    outcome = replay_valid(contracts[variant], actions, case.query, actions)
                    assert (outcome is not None) == (case.control in {"valid", "seen_binding"})
            arms = {}
            with TemporaryDirectory() as tmp:
                for arm in ARMS:
                    arms[arm] = run_arm(arm, protocol, actions, contracts, stages, prepared, seed, Path(tmp) / arm,
                                        reuse_primitive_search=reuse_primitive_search,
                                        reuse_save_validation=reuse_save_validation)
            for reference, on in zip(arms["off"], arms["on"], strict=True):
                assert reference["result_digest"] == on["execution_off"]["result_digest"]
            results.append(dict(world=world, family=family, seed=seed, arms=arms,
                                events_digest=sha256(compact([[event.to_dict() for event in stage]
                                                              for stage in stages])).hexdigest()))
    if split == "development":
        for family in protocol["families"]:
            rows = [row for row in results if row["family"] == family]
            assert all(row["arms"]["factorized"][0]["quality"]["solved"] <
                       row["arms"]["factorized"][-1]["quality"]["positives"] for row in rows)
            assert any(phase["adopted"] for row in rows for phase in row["arms"]["on"])
    return results


def fingerprint(results):
    return [{**row, "arms": {arm: [{key: value for key, value in epoch.items() if key != "timing"}
                                 for epoch in epochs] for arm, epochs in row["arms"].items()}} for row in results]


def paired_lower(differences, gate):
    rng = Random(gate["bootstrap_seed"])
    values = sorted(sum(rng.choices(differences, k=len(differences))) / len(differences)
                    for _ in range(gate["bootstrap_samples"]))
    return values[int(len(values) * 0.025)]


def reaches(quality, gate):
    return (quality["solved"] / quality["positives"] >= gate["minimum_positive_success"]
            and quality["false_accepts"] == 0 and quality["invalid"] == 0)


def summarize(results, protocol):
    gate = protocol["gate"]
    assert gate["primary"] == "cumulative_cpu_at_final_epoch"
    decisions = {}
    for family in protocol["families"]:
        group = [row for row in results if row["family"] == family]
        if not group:
            continue
        summary = {}
        for arm in ARMS:
            stages = [Counter() for _ in protocol["epochs"]]
            exposures = []
            final_bytes, final_cpu = [], []
            for row in group:
                epochs = row["arms"][arm]
                for counts, epoch in zip(stages, epochs, strict=True):
                    counts.update(epoch["quality"])
                end = epochs[-1]
                final_bytes.append(end["saved_bytes"])
                final_cpu.append(end["timing"]["cumulative"]["cpu"])
                first = next((e for e in epochs if reaches(e["quality"], gate)), None)
                exposures.append([first["events"], first["validation_labels"]] if first is not None else None)
            summary[arm] = dict(stages=list(map(dict, stages)), exposures=exposures, bytes=sum(final_bytes),
                                cpu=sum(final_cpu))
        candidates = summary["on"]
        comparisons = {}
        for baseline in ("factorized", "off"):
            contrast = []
            for row in group:
                answer = row["arms"]["on"][-1]["quality"]
                reference = row["arms"][baseline][-1]["quality"]
                contrast.append(answer["solved"] / answer["positives"] - reference["solved"] / reference["positives"])
            quality = candidates["stages"][-1]
            control = summary[baseline]["stages"][-1]
            savings = 1 - candidates["cpu"] / summary[baseline]["cpu"]
            lower = paired_lower(contrast, gate)
            comparisons[baseline] = dict(
                saving=savings, quality_lower_95=lower,
                passes=(savings >= gate["minimum_saving"] and reaches(quality, gate)
                        and lower > -gate["noninferiority_margin"]
                        and quality["false_accepts"] <= control["false_accepts"]
                        and quality["joint_false_accepts"] <= gate["max_joint_false_accepts"]
                        and not any(stage["joint_false_accepts"] for stage in candidates["stages"])),
            )
        decisions[family] = dict(arms=summary, gate=comparisons)
    return decisions


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--split", choices=("development", "final"), default="development")
    parser.add_argument("--compare", type=Path)
    parser.add_argument("--reuse-primitive-search", action="store_true")
    parser.add_argument("--reuse-save-validation", action="store_true")
    args = parser.parse_args()
    data = MANIFEST.read_bytes()
    if sha256(data).hexdigest() != FROZEN_SHA256:
        raise ValueError("the registered protocol changed")
    protocol = json.loads(data)
    if args.compare:
        left, right = (json.loads(path.read_bytes()) for path in (args.output, args.compare))
        if not left or fingerprint(left) != fingerprint(right):
            raise ValueError("complete results, evidence, snapshots or work differ")
        print(json.dumps([summarize(rows, protocol) for rows in (left, right)], indent=2))
    else:
        rows = evaluate(protocol, args.split, reuse_primitive_search=args.reuse_primitive_search,
                        reuse_save_validation=args.reuse_save_validation)
        args.output.write_bytes(compact(rows))
        print(json.dumps(summarize(rows, protocol), indent=2))
