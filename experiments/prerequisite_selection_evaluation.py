"""Compare evidence-guided and random prerequisite deletions at matched budgets."""

from argparse import ArgumentParser
from collections import Counter
from dataclasses import replace
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory

from experiments.candidate_checkpoint_reuse_evaluation import (
    FROZEN as CORRECTION_SHA, ScopeRun, digest, frozen_inputs, make_world, verify,
)
from experiments.candidate_value_evaluation import (
    FROZEN_SHA256 as BASE_SHA, audit, compact, event_matches, paired_lower, prepare_queries, queries,
    read_snapshot, reaches, save_snapshot, timed,
)
from experiments.candidate_value_workloads import cases
from experiments.confirmation_policy_evaluation import confirmation_reading
from experiments.confirmed_candidate_requirements import ConfirmedRequirement
from experiments.discovered_plan_evaluation import replay_valid
from experiments.permission_inference import labels, transition_scope
from experiments.versioned_confirmation import ConfirmationPacket
from risa.core.state import event_from_record

MANIFEST = Path(__file__).with_name("g3_prerequisite_selection_manifest.json")
FROZEN = "0af5cf0f6ea0f5b1e78e745b873c286e2b541bcf57a968a7c411f262af18b378"
ARMS = ("current", "guided", "random", "factorized", "off")


def protocol():
    raw = MANIFEST.read_bytes()
    if sha256(raw).hexdigest() != FROZEN:
        raise ValueError("registered prerequisite selection protocol changed")
    study = json.loads(raw)
    corrections, base = frozen_inputs()
    assert (study["base_sha256"], study["correction_sha256"]) == (BASE_SHA, CORRECTION_SHA)
    return study, corrections, base


def contrasts(reference, revision, signal, optional, hidden, energy, block, pairs):
    packets = []
    for index in range(pairs):
        pair = confirmation_reading(reference, signal, reference.id, f"{block}_{signal}_{index}",
                                    20_000 + 2 * index, required=signal != optional)
        variables = {"energy": energy + index}
        pair = replace(pair, success_variables=variables, blocked_variables=dict(variables))
        if hidden and signal == optional:
            pair = replace(pair, blocked=replace(pair.blocked, before_state_observed=False))
        packets.append(ConfirmationPacket(f"{reference.id}/{block}_{signal}_{index}", revision, pair.success.source, pair))
    return ConfirmedRequirement.assess(reference, revision, signal, packets)


def select(seed, revision, tick, arm, diagnoses):
    if arm == "random":
        return Random(f"{seed}/{tick}/{revision}").choice(sorted(diagnosis.signal for diagnosis in diagnoses))
    eligible = [diagnosis.signal for diagnosis in diagnoses if diagnosis.status == "irrelevant"]
    return eligible[0] if len(eligible) == 1 else None


def derive(event, reference, signals, deletion):
    if transition_scope(event) != transition_scope(reference) or labels(event.preconditions) != labels(reference.preconditions):
        return event
    known = set(signals) - {deletion}
    observed = (set(event.observed_states_before) - {deletion}) | known
    return replace(event, preconditions=sorted(set(event.preconditions) | known),
                   observed_states_before=sorted(observed))


def with_required(contracts, required):
    start, *rest = contracts[0]["steps"]
    return [dict(contracts[0], steps=[dict(start, requires=[*start["requires"], *required]), *rest]), *contracts[1:]]


def panel(rows, signals, truth, actions, *, omissions):
    output = []
    for variant, case in rows:
        if variant != 0:
            output.append((variant, case))
            continue
        masks = [None, *signals] if omissions and case.control == "valid" else [None]
        for absent in masks:
            query = dict(case.query, start_states=[*case.query["start_states"], *(s for s in signals if s != absent)])
            valid = replay_valid(truth[variant], actions, query, actions) is not None
            control = case.control if absent is None or valid else "missing_required"
            output.append((variant, replace(case, query=query, control=control,
                                            id=case.id if absent is None else f"{case.id}/{absent}")))
    return output


def compatible_witness(event, step, signals):
    # The observed rule may be more restrictive than the evaluation law.
    # Check the rest of the joint contract and leave plan validity to replay.
    clean = replace(event, preconditions=sorted(set(event.preconditions) - set(signals)))
    expected = dict(step, requires=sorted(set(step["requires"]) - set(signals)))
    return event_matches(clean, expected)


def score(state, enabled, requests, actions, truth, ledger, signals, revisions):
    assessed = audit(lambda _: state, enabled, state, requests, actions, truth, ledger,
                     event_check=partial(compatible_witness, signals=signals))
    assessed["proof_versions"] = {key: revisions[key] for proof in assessed["proofs"] for key in proof["events"]}
    counts = assessed["counts"]
    counts["unanswered"] = counts["positives"] - counts["solved"]
    outside = [(row[1].id, result) for row, result in zip(requests, assessed["results"], strict=True) if row[0] != 0]
    return assessed, digest(outside)


def checkpoint(base, directory, run, state, ledger, evidence, panels, actions, signals, enabled, costs):
    requests, truth = panels["target"]
    timed(costs, "query", queries, lambda _: state, requests, enabled, base["query_rounds_per_epoch"])
    results = {name: score(state, enabled, req, actions, laws, ledger, signals, run.revisions)
               for name, (req, laws) in panels.items()}
    timed(costs, "save", save_snapshot, state, ledger, directory, validation_cache=run.save_validation)
    sidecar = directory / "observations.json"
    raw = timed(costs, "save", compact, evidence)
    timed(costs, "save", sidecar.write_bytes, raw)
    cold, cold_ledger = timed(costs, "cold_restore", read_snapshot, directory)
    saved = timed(costs, "cold_restore", lambda: json.loads(sidecar.read_bytes()))
    observed = [timed(costs, "cold_restore", ConfirmedRequirement.from_dict, record)
                for record in saved["observations"]]
    reference_id = saved["reference"]
    if reference_id is not None:
        restored_raw = {key: event_from_record(key, row) for key, row in saved["raw"].items()}
        reference = restored_raw.get(reference_id, cold.events_by_id[reference_id])
        assert all(proof.reference == reference and proof.revision == saved["revisions"][reference_id] for proof in observed)
        assert all(derive(event, reference, signals, saved["deletion"]) == cold.events_by_id[key] for key, event in restored_raw.items())
        if saved["deletion"]:
            assert observed[-1].status == "irrelevant" and observed[-1].signal == saved["deletion"]
    assert raw == compact({**saved, "observations": [proof.to_dict() for proof in observed]})
    timed(costs, "cold_query", queries, lambda _: cold, requests[:base["cold_queries"]], enabled, 1)
    assert results == {name: score(cold, enabled, req, actions, laws, cold_ledger, signals, saved["revisions"])
                       for name, (req, laws) in panels.items()}
    with TemporaryDirectory(dir=directory) as temporary:
        target = Path(temporary)
        save_snapshot(cold, cold_ledger, target)
        files = [path for path in ("state.json", "validation.json") if (directory / path).exists()]
        assert all((directory / name).read_bytes() == (target / name).read_bytes() for name in files)
    return {
        "panels": {name: dict(counts=result["counts"], digest=digest(result), outside=outside)
                   for name, (result, outside) in results.items()},
        "snapshot": {name: sha256((directory / name).read_bytes()).hexdigest() for name in [*files, sidecar.name]},
    }


def run_arm(study, base, data, actions, contracts, seed, signals, optional_index, hidden, arm, root):
    optional = signals[optional_index]
    costs, rows = {}, []
    enabled = arm in ("current", "guided", "random")
    run = ScopeRun("full" if enabled else arm)
    for tick in study["checkpoint_ticks"]:
        working = data
        reference = None
        diagnoses, confirmation, proposal, deletion = [], None, None, None
        current_signals = signals if tick else ()
        required = tuple(signal for signal in current_signals if signal != optional)
        truth = with_required(contracts, required)
        if tick:
            key = "corrected" if tick == 2 else "replacement"
            revision = 2 if tick == 2 else 1
            reference = replace(data[key], observed_states_before=sorted(set(data["initial"][0].observed_states_before) | set(signals)))
            working = dict(data, **{key: reference})
            if arm != "current":
                acquire = partial(contrasts, reference, revision, optional=optional, hidden=hidden,
                                  energy=contracts[0]["valid_energy"], pairs=study["verification_pairs_per_signal"])
                diagnoses = [timed(costs, "diagnosis", acquire, signal, block="diagnosis") for signal in signals]
                proposal = timed(costs, "selection", select, seed, revision, tick, arm, diagnoses)
                if proposal:
                    confirmation = timed(costs, "confirmation", acquire, proposal, block="confirmation")
                    if confirmation.status == "irrelevant":
                        deletion = proposal
        project = partial(derive, reference=reference, signals=signals, deletion=deletion) if reference else None
        state = timed(costs, "learning", run.update, "north", tick, working, project_event=project)
        learning_panels = {name: panel(group, current_signals, truth, actions, omissions=False)
                           for name, group in data["panels"].items()}
        verification = timed(costs, "adoption", verify, state, base, learning_panels, actions, truth, seed) if enabled else {}
        ledger = verification.get("ledger", {})
        endpoints = {"target": (data["measurements"][tick], truth)}
        if tick == study["checkpoint_ticks"][-1]:
            changed = with_required(contracts, [optional, signals[(optional_index + 1) % len(signals)]])
            for name, law in (("same", truth), ("changed", changed)):
                endpoints[name] = (cases(base, data["shared"], tick, contracts, f"transfer_{name}", measurement=True), law)
        panels = {name: (prepare_queries(panel(group, current_signals, laws, actions, omissions=True), actions, laws), laws)
                  for name, (group, laws) in endpoints.items()}
        proofs = [*diagnoses, *([confirmation] if confirmation is not None else [])]
        evidence = dict(reference=reference.id if reference else None, revisions=run.revisions,
                        observations=[proof.to_dict() for proof in proofs], deletion=deletion,
                        raw={key: row.to_dict() for key, row in run.records.items() if row != state.events_by_id[key]})
        directory = root / f"{arm}_{tick}"
        directory.mkdir()
        result = checkpoint(base, directory, run, state, ledger, evidence, panels, actions, current_signals, enabled, costs)
        if tick == 0:
            origin = (directory, panels["target"], result)
        if deletion:
            path, (requests, laws), before = origin
            rollback, prior_ledger = timed(costs, "rollback_restore", read_snapshot, path)
            saved_proof = timed(costs, "rollback_restore", (path / "observations.json").read_bytes)
            assert sha256(saved_proof).hexdigest() == before["snapshot"]["observations.json"]
            revisions = json.loads(saved_proof)["revisions"]
            rollback_result, _ = score(rollback, enabled, requests, actions, laws, prior_ledger, (), revisions)
            assert digest(rollback_result) == before["panels"]["target"]["digest"]
            with TemporaryDirectory(dir=root) as temporary:
                restored_path = Path(temporary)
                save_snapshot(rollback, prior_ledger, restored_path)
                assert all(sha256((restored_path / name).read_bytes()).hexdigest() == signature
                           for name, signature in before["snapshot"].items() if name != "observations.json")
        rows.append(dict(tick=tick, proposal=proposal, deletion=deletion,
                         status=confirmation.status if confirmation else None,
                         pairs=sum(len(proof.packets) for proof in proofs), **result))
    return dict(rows=rows, costs=costs)


def summarize(study, base, worlds):
    out = {}
    gate = base["gate"]
    for family in study["seeds"]:
        group = [world for world in worlds if world["family"] == family]
        summary = {}
        for arm in ARMS:
            runs = [world["arms"][arm] for world in group]
            final, phases = Counter(), {}
            cpu = sum(cost["cpu"] for run in runs for cost in run["costs"].values())
            pairs = sum(row["pairs"] for run in runs for row in run["rows"])
            for name in ("target", "same", "changed"):
                counts = Counter()
                for run in runs:
                    counts.update(run["rows"][-1]["panels"][name]["counts"])
                phases[name] = counts
            for run in runs:
                for row in run["rows"]:
                    final.update(row["panels"]["target"]["counts"])
            summary[arm] = dict(final=phases, cumulative_target=final, cpu=cpu,
                                equivalent=cpu + pairs * study["pair_fee_ms"] / 1000, pairs=pairs,
                                proposals=sum(bool(row["proposal"]) for run in runs for row in run["rows"]),
                                edits=sum(bool(row["deletion"]) for run in runs for row in run["rows"]))
        comparisons = {}
        guided = summary["guided"]
        for control in ("factorized", "off"):
            differences = []
            for world in group:
                a, b = (world["arms"][arm]["rows"][-1]["panels"]["target"]["counts"] for arm in ("guided", control))
                differences.append(a["solved"] / a["positives"] - b["solved"] / b["positives"])
            margin = paired_lower(differences, gate)
            savings = 1 - guided["cpu"] / summary[control]["cpu"]
            comparisons[control] = dict(savings=savings, lower=margin, passes=(
                margin > -gate["noninferiority_margin"] and savings >= gate["minimum_saving"]
                and reaches(guided["final"]["target"], gate)
                and guided["final"]["target"]["false_accepts"] <= summary[control]["final"]["target"]["false_accepts"]
                and guided["cumulative_target"]["joint_false_accepts"] <= gate["max_joint_false_accepts"]))
        out[family] = dict(arms=summary, gate=comparisons)
    return out


def semantic(worlds):
    return [{**world, "arms": {mode: run["rows"] for mode, run in world["arms"].items()}} for world in worlds]


def run(study, corrections, base):
    worlds = []
    for family, seeds in study["seeds"].items():
        for index, seed in enumerate(seeds):
            group, actions, contracts = make_world(corrections, base, family, seed)
            signals = tuple(f"reading_{number}" for number in Random(seed).sample(range(100, 999), study["candidate_count"]))
            hidden = index in study["hidden_optional_positions"]
            offset = index % len(ARMS)
            with TemporaryDirectory() as temporary:
                arms = {arm: run_arm(study, base, group["north"], actions, contracts, seed, signals,
                                     study["optional_candidate_positions"][index], hidden, arm, Path(temporary))
                        for arm in ARMS[offset:] + ARMS[:offset]}
            worlds.append(dict(family=family, seed=seed, hidden=hidden, arms=arms))
            print(f"Checked {family}/{seed}", flush=True)
    return dict(frozen=FROZEN, digest=digest(semantic(worlds)), worlds=worlds, summary=summarize(study, base, worlds))


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    study, corrections, base = protocol()
    if args.compare:
        first, second = (json.loads(path.read_bytes()) for path in (args.report, args.compare))
        rows = semantic(first["worlds"])
        assert rows == semantic(second["worlds"])
        assert all(report["frozen"] == FROZEN and report["digest"] == digest(rows) for report in (first, second))
        print(first["digest"])
    else:
        args.report.write_bytes(compact(run(study, corrections, base)) + b"\n")


if __name__ == "__main__":
    main()
