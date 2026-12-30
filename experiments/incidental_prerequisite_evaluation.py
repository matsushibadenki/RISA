"""Separate genuine prerequisites from observations added by a correction."""

from argparse import ArgumentParser
from collections import Counter, defaultdict
from dataclasses import asdict, replace
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from experiments.candidate_checkpoint_reuse_evaluation import FROZEN as CORRECTIONS_SHA256
from experiments.candidate_checkpoint_reuse_evaluation import ScopeRun, digest, frozen_inputs as correction_inputs, make_world, verify
from experiments.candidate_value_evaluation import (
    audit, compact, event_matches, paired_lower, prepare_queries, queries, read_snapshot, reaches, save_snapshot, timed,
)
from experiments.confirmed_candidate_requirements import ConfirmedRequirement
from experiments.confirmation_policy_evaluation import confirmation_reading
from experiments.discovered_plan_evaluation import replay_valid
from experiments.versioned_confirmation import ConfirmationPacket
from risa.core.state import event_from_record
from risa.evaluation.candidate_verification_reuse import CandidateVerificationReuse


INPUTS = Path(__file__).with_name("g3_incidental_prerequisite_manifest.json")
FROZEN = "96da85aeddcf28c98baa2be1eeeb99ad7474608e63ee47939fde708fec15c906"
SIGNAL = "calibration_reviewed"
ARMS = ("current", "contrast", "factorized", "off")


def frozen_inputs():
    raw = INPUTS.read_bytes()
    if sha256(raw).hexdigest() != FROZEN:
        raise ValueError("incidental prerequisite inputs changed")
    study = json.loads(raw)
    corrections, base = correction_inputs()
    assert study["base_protocol_sha256"] == corrections["base_protocol_sha256"]
    assert study["correction_protocol_sha256"] == CORRECTIONS_SHA256
    assert study["pair_conditions_within_seed"]
    return study, corrections, base


def contract_with_requirement(contracts):
    original = contracts[0]
    start, *rest = original["steps"]
    amended = dict(original, steps=[dict(start, requires=[*start["requires"], SIGNAL]), *rest])
    return [amended, *contracts[1:]]


def present(case):
    return replace(case, query=dict(case.query, start_states=[*case.query["start_states"], SIGNAL]))


def fixed_measurements(panel, contracts, actions, condition, corrected):
    if not corrected:
        return panel, {}, contracts
    required = condition != "irrelevant"
    truth = contract_with_requirement(contracts) if required else contracts
    cases, ideal = [], {}
    for variant, case in panel:
        if variant != 0:
            cases.append((variant, case))
            continue
        visible = present(case)
        observable = condition != "indistinguishable"
        cases.append((variant, visible if observable else case))
        if not observable:
            ideal[case.id] = visible
        if case.control == "valid":
            absent = replace(case, id=f"{case.id}_absent", control="missing_signal" if required else "valid")
            cases.append((variant, absent))
            if not observable:
                assert cases[-2][1].query == absent.query
    for variant, case in cases:
        actual = ideal.get(case.id, case)
        assert (replay_valid(truth[variant], actions, actual.query, actions) is not None) == (
            case.control in {"valid", "seen_binding"})
    return cases, ideal, truth


def acquire(study, seed, condition, reference, revision, tick, energy):
    packets = []
    for index in range(study["pairs_per_correction"]):
        pair = confirmation_reading(reference, SIGNAL, str(seed), f"correction_{tick}_{index}",
                                    20_000 + 2 * index + 10 * tick, required=condition != "irrelevant")
        resource = {"energy": energy + index}
        pair = replace(pair, success_variables=resource, blocked_variables=dict(resource))
        if condition == "indistinguishable":
            pair = replace(pair, blocked=replace(pair.blocked, before_state_observed=False))
        packets.append(ConfirmationPacket(f"{reference.id}/{index}", revision, pair.success.source, pair))
    return ConfirmedRequirement.assess(reference, revision, SIGNAL, packets)


def witness_matches(event, step):
    # A complete observation of the disputed state can witness a planned
    # prerequisite even when the native Event did not declare it explicitly.
    if SIGNAL in step["requires"] and event.before_state_observed and SIGNAL in event.observed_states_before and SIGNAL not in event.preconditions:
        event = replace(event, preconditions=[*event.preconditions, SIGNAL])
    return event_matches(event, step)


def partition_requests(requests, policy):
    if policy is None:
        return requests, []
    ready, held = [], []
    for row in requests:
        (held if policy.withholds(row[2]) else ready).append(row)
    return ready, held


def score(state, enabled, requests, actions, truth, ledger, ideal, policy, revisions):
    ready, held = partition_requests(requests, policy)
    observed = audit(lambda _: state, enabled, state, ready, actions, truth, ledger,
                     audit_cases=ideal, event_check=witness_matches)
    counts = observed["counts"]
    counts["holds"] = len(held)
    counts["valid_holds"] = sum(case.control == "valid" for _, case, _ in held)
    counts["positives"] += counts["valid_holds"]
    counts["anchored"] += sum(case.control == "seen_binding" for _, case, _ in held)
    counts["negative"] += sum(case.control not in {"valid", "seen_binding"} for _, case, _ in held)
    counts["unanswered_positives"] = counts["positives"] - counts["solved"] - counts["valid_holds"]
    observed["held"] = [case.id for _, case, _ in held]
    observed["proof_versions"] = {key: revisions[key] for proof in observed["proofs"] for key in proof["events"]}
    return observed


def checkpoint(protocol, run, state, ledger, requests, actions, truth, ideal, policy, enabled, directory, costs):
    ready, _ = timed(costs, "query_routing", partition_requests, requests, policy)
    timed(costs, "query", queries, lambda _: state, ready, enabled, protocol["query_rounds_per_epoch"])
    observed = score(state, enabled, requests, actions, truth, ledger, ideal, policy, run.revisions)
    evidence = {
        "revisions": run.revisions,
        "confirmation": policy.to_dict() if policy is not None else None,
        "raw_overrides": {key: event.to_dict() for key, event in run.records.items() if state.events_by_id[key] != event},
    }
    sidecar = directory / "observation-proof.json"
    timed(costs, "save", save_snapshot, state, ledger, directory, validation_cache=run.save_validation)
    saved = timed(costs, "save", compact, evidence)
    timed(costs, "save", sidecar.write_bytes, saved)
    cold, cold_ledger = timed(costs, "cold_restore", read_snapshot, directory)
    restored = timed(costs, "cold_restore", lambda: json.loads(sidecar.read_bytes()))
    cold_policy = timed(costs, "cold_restore", ConfirmedRequirement.from_dict, restored["confirmation"]) if policy else None
    if cold_policy is not None:
        assert restored["revisions"][cold_policy.reference.id] == cold_policy.revision
        raw_records = {key: event_from_record(key, row) for key, row in restored["raw_overrides"].items()}
        assert raw_records.get(cold_policy.reference.id, cold.events_by_id[cold_policy.reference.id]) == cold_policy.reference
        assert all(cold_policy.project(raw) == cold.events_by_id[key] for key, raw in raw_records.items())
        assert not {event.id for packet in cold_policy.packets for event in (packet.pair.success, packet.pair.blocked)} & run.records.keys()
    cold_ready, _ = timed(costs, "cold_query", partition_requests, requests[:protocol["cold_queries"]], cold_policy)
    timed(costs, "cold_query", queries, lambda _: cold, cold_ready, enabled, 1)
    assert observed == score(cold, enabled, requests, actions, truth, cold_ledger, ideal, cold_policy, restored["revisions"])
    audit_dir = directory / "audit"
    save_snapshot(cold, cold_ledger, audit_dir)
    raw = (directory / "state.json").read_bytes()
    assert raw == (audit_dir / "state.json").read_bytes()
    assert ledger == cold_ledger and saved == compact(restored)
    if cold_policy is not None:
        assert saved == compact({**restored, "confirmation": cold_policy.to_dict()})
    if ledger:
        assert (directory / "validation.json").read_bytes() == (audit_dir / "validation.json").read_bytes() == compact(ledger)
    return dict(counts=observed["counts"], output=digest(observed),
                snapshots=[sha256(blob).hexdigest() for blob in (raw, compact(cold_ledger), saved)])


def run_arm(study, corrections, protocol, inputs, actions, contracts, seed, condition, arm, directory):
    enabled = arm in {"current", "contrast"}
    run = ScopeRun("full" if enabled else arm)
    reuse = CandidateVerificationReuse() if enabled else None
    costs, results, policy = {}, [], None
    for tick, stage in enumerate(corrections["stages"]):
        pairs = 0
        if tick in (2, 3) and arm != "current":
            reference = inputs["corrected"] if tick == 2 else inputs["replacement"]
            policy = timed(costs, "confirmation", acquire, study, seed, condition, reference, 2 if tick == 2 else 1,
                           tick, contracts[0]["valid_energy"])
            pairs = study["pairs_per_correction"]
        state = timed(costs, "learning", run.update, "north", tick, inputs, project_event=policy.project if policy else None)
        panels = {name: [(variant, present(case) if tick >= 2 and variant == 0 else case) for variant, case in rows]
                  for name, rows in inputs["panels"].items()}
        validation_contracts = contract_with_requirement(contracts) if policy and policy.status == "required" else contracts
        ledger, decisions = {}, []
        if enabled:
            panel_key = digest({name: [(variant, asdict(case)) for variant, case in rows] for name, rows in panels.items()})
            key = (inputs["evaluation_key"], panel_key, digest(policy.to_dict()) if policy else None)
            validator = partial(verify, protocol=protocol, panels=panels, actions=actions,
                                contracts=validation_contracts, seed=seed)
            state, verification, _ = timed(costs, "verification", reuse.verify, "north", state, run.revisions, key, validator)
            ledger, decisions = verification["ledger"], verification["decisions"]
        measurement, ideal, truth = fixed_measurements(inputs["measurements"][tick], contracts, actions, condition, tick >= 2)
        requests = prepare_queries(measurement, actions, contracts)
        with TemporaryDirectory(dir=directory) as scratch:
            row = checkpoint(protocol, run, state, ledger, requests, actions, truth, ideal, policy, enabled, Path(scratch), costs)
        results.append(dict(stage=stage, pairs=pairs, status=policy.status if policy else None, decisions=digest(decisions), **row))
    return dict(rows=results, costs=costs)


def summarize(study, protocol, worlds):
    gate = protocol["gate"]
    output = {}
    for family in study["seeds"]:
        group = [world for world in worlds if world["family"] == family]
        arms = {}
        by_condition = {}
        for arm in ARMS:
            costs, final, all_counts, pairs = Counter(), Counter(), Counter(), 0
            for world in group:
                track = world["arms"][arm]
                costs.update({key: value["cpu"] for key, value in track["costs"].items()})
                final.update(track["rows"][-1]["counts"])
                for row in track["rows"]:
                    all_counts.update(row["counts"])
                    pairs += row["pairs"]
                by_condition.setdefault(world["condition"], {}).setdefault(arm, Counter()).update(track["rows"][-1]["counts"])
            cpu = sum(costs.values())
            arms[arm] = dict(cpu=cpu, equivalent=cpu + pairs * study["pair_fee_ms"] / 1000, pairs=pairs,
                             final=final, all_counts=all_counts, costs=costs)
        comparison = {}
        quality = arms["contrast"]["final"]
        for control in ("factorized", "off"):
            effects = defaultdict(list)
            for world in group:
                a, b = (world["arms"][arm]["rows"][-1]["counts"] for arm in ("contrast", control))
                effects[world["seed"]].append(a["solved"] / a["positives"] - b["solved"] / b["positives"])
            lower = paired_lower([sum(block) / len(block) for block in effects.values()], gate)
            saving = 1 - arms["contrast"]["cpu"] / arms[control]["cpu"]
            comparison[control] = dict(saving=saving, lower=lower, passes=(
                saving >= gate["minimum_saving"] and lower > -gate["noninferiority_margin"] and reaches(quality, gate)
                and quality["false_accepts"] <= arms[control]["final"]["false_accepts"]
                and arms["contrast"]["all_counts"]["joint_false_accepts"] <= gate["max_joint_false_accepts"]
            ))
        output[family] = dict(arms=arms, by_condition=by_condition, gate=comparison)
    return output


def semantic_rows(worlds):
    return [(w["family"], w["seed"], w["condition"], {key: arm["rows"] for key, arm in w["arms"].items()}) for w in worlds]


def run(study, corrections, protocol):
    worlds = []
    for family, seeds in study["seeds"].items():
        for seed in seeds:
            group, actions, contracts = make_world(corrections, protocol, family, seed)
            for condition in study["conditions"]:
                offset = len(worlds) % len(ARMS)
                with TemporaryDirectory() as directory:
                    arms = {arm: run_arm(study, corrections, protocol, group["north"], actions, contracts, seed, condition,
                                         arm, Path(directory)) for arm in ARMS[offset:] + ARMS[:offset]}
                for mode in ("contrast", "factorized", "off"):
                    assert all(not row["counts"]["false_accepts"] and not row["counts"]["invalid"] for row in arms[mode]["rows"])
                    expected = "insufficient" if condition == "indistinguishable" else condition
                    assert all(row["status"] == expected for row in arms[mode]["rows"][2:])
                worlds.append(dict(family=family, seed=seed, condition=condition, arms=arms))
            print(f"Exact incidental prerequisite replay for {family}/{seed}", flush=True)
    return dict(frozen=FROZEN, worlds=worlds, semantic_sha256=digest(semantic_rows(worlds)), summary=summarize(study, protocol, worlds))


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    study, corrections, protocol = frozen_inputs()
    if args.compare:
        a, b = (json.loads(path.read_bytes()) for path in (args.output, args.compare))
        rows = semantic_rows(a["worlds"])
        if (rows != semantic_rows(b["worlds"]) or any(
                report["frozen"] != FROZEN or report["semantic_sha256"] != digest(rows) for report in (a, b))):
            raise ValueError("decisions, full results, proofs or saved content changed")
        print(a["semantic_sha256"])
    else:
        report = run(study, corrections, protocol)
        args.output.write_bytes(compact(report) + b"\n")
