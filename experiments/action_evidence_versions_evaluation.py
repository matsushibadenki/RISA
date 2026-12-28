"""Compare exact full proof binding with action-scoped evidence versions."""

from argparse import ArgumentParser
from collections import Counter
from copy import deepcopy
from dataclasses import asdict
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from experiments.action_evidence_workloads import deliver, price_schedule, worlds
from experiments.confirmation_reuse_evaluation import decide_confirmations, files, restore, save, versions
from experiments.confirmation_reuse_workloads import probes
from experiments.multilingual_audit_evaluation import score
from experiments.multilingual_event_evaluation import Learner, canonical, digest, plan, timed
from risa.core.state import RisaState
from experiments.translation_coverage_evaluation import interpret, text_digest
from risa.evaluation.action_evidence_versions import (
    ActionEvidenceVersions, full_action_evidence_versions, on_demand_action_evidence_versions,
)
from risa.evaluation.confirmation_reuse import ScopedConfirmationCache
from risa.evaluation.scoped_alarm_adapter import ScopedAlarmAdapter


PATHS = (Path(__file__).with_name("g3_action_evidence_versions_manifest.json"),
         Path(__file__).with_name("g3_action_evidence_versions_corpus.json"),
         Path(__file__).with_name("action_evidence_workloads.py"))
FROZEN = ("f89ef6aba1e4cb7ace03da90ceb7da3790e3533cd059e5bdc372357f5e122884",
          "30442862dcbd103a3d2934ca95ed38bd60e484824695b70feb4fc2bcc965f977",
          "8c6039fb923a2dc4fcee16f48455cff09a8dc151fe4cc70a33ba6a66c81f83d8")
ARMS = ("no_reuse", "full_reuse", "action_versions")


def frozen_inputs():
    raw = [path.read_bytes() for path in PATHS]
    if tuple(sha256(data).hexdigest() for data in raw) != FROZEN:
        raise ValueError("the frozen action-evidence worlds, inputs or cost distribution changed")
    return json.loads(raw[0]), json.loads(raw[1])


def _evidence_provider(index, edits, work, learner, view):
    if index is None:
        signatures, counts = full_action_evidence_versions(view.structural_primitives, learner.proof)
    else:
        signatures, counts = index.refresh(view.structural_primitives, learner.proof, edits)
    work.update(counts)
    return signatures


def evaluate(learner, adapter, world, items, protocol, arm, retained, index, edits, costs, replay=None):
    prefix = "cold_" if replay is not None else ""
    decisions = timed(costs, f"{prefix}interpretation", interpret, "source_coverage", adapter, items)
    view = timed(costs, f"{prefix}view", learner.view)
    cache = timed(costs, f"{prefix}cache_restore", ScopedConfirmationCache.from_dict, retained)
    if replay is not None and arm == "selective_cold":
        signature_for, work = timed(costs, "cold_evidence_prepare", on_demand_action_evidence_versions,
                                    view.structural_primitives, learner.proof)
        dispatch = partial(decide_confirmations, signature_for=signature_for)
    else:
        work = {}
        dispatch = partial(decide_confirmations, signature_provider=partial(_evidence_provider, index, edits, work))
    parsed, ledger = timed(costs, f"{prefix}dispatch", dispatch, protocol, learner, view, world.inputs,
                           items, decisions, "priority" if arm == "no_reuse" else "reuse", cache, costs, prefix, replay)
    results, planner_work = timed(costs, f"{prefix}planning", plan, learner, view, items,
                                  [result.request for result in parsed], protocol["max_steps"])
    return (parsed, results, planner_work), ledger, decisions, work


def natural_attribution(items, decisions, ledger, interpreted, results, oracle):
    counts = Counter(positives=0, correct=0, source_grammar=0, budget=0, no_rule=0, other=0, unsafe=0)
    for item, decision, parsed, result, reference in zip(items, decisions, interpreted, results, oracle, strict=True):
        if not item.case.startswith("natural_") or item.expected is None:
            continue
        counts["positives"] += 1
        if result["status"] == "plan":
            counts["correct" if parsed == item.gold and result == reference else "unsafe"] += 1
        elif reference["status"] != "plan":
            counts["no_rule"] += 1
        elif decision.reason == "source_withheld":
            counts["source_grammar"] += 1
        elif ledger["trace"][item.id] == "budget_exhausted":
            counts["budget"] += 1
        else:
            counts["other"] += 1
    return counts


def initial_world(protocol, world):
    learner = Learner(False)
    stamp, _ = deliver(protocol, learner, world, 0, "base", 0, {})
    return learner.state.to_dict(), learner.evidence, stamp


def copy_initial(initial):
    state, evidence, _ = initial
    return Learner(False, state=RisaState.from_dict(deepcopy(state)), evidence=deepcopy(evidence))


def serialized_files(learner, checkpoint):
    return {"state.json": json.dumps(learner.state.to_dict(), sort_keys=True, separators=(",", ":")).encode(),
            "evidence.json": canonical(learner.evidence), "confirmations.json": canonical(checkpoint)}


def run_arm(protocol, corpus, world, arm, root, initial, initial_cost, *, missing_feed_ticks=()):
    costs, rows, retained = {"shared_initial": initial_cost}, [], {}
    learner = timed(costs, "setup", copy_initial, initial)
    stamp = initial[2]
    adapter = ScopedAlarmAdapter(allow_disjoint_exclusion=True)
    warm_index = ActionEvidenceVersions() if arm in {"action_versions", "full_cold", "selective_cold"} else None
    expected = {}
    for tick, stage in enumerate(protocol["schedules"]["frozen"]):
        if tick == 0:
            edits = None
        else:
            stamp, edits = timed(costs, "delivery", deliver, protocol, learner, world, tick, stage, stamp, costs)
        if tick in missing_feed_ticks:
            edits = None
        if stage == "base":
            expected = {operation.action: [1, 1] for operation in world.operations}
        elif stage.startswith(("primary_", "secondary_")):
            scope, change = stage.split("_", 1)
            action = getattr(world.inputs, scope).action
            if change == "conflict":
                expected.pop(action)
            else:
                expected[action] = [1, 3]
        assert versions(learner) == expected
        items = probes(protocol, corpus, world.inputs, stage)
        inputs_digest = text_digest(items)
        complete, ledger, decisions, warm_work = evaluate(learner, adapter, world, items, protocol, arm,
                                                        retained, warm_index, edits, costs)
        checkpoint = dict(inputs=inputs_digest, prior=retained, acquired=ledger["acquired"], retained=ledger["retained"])
        directory = root / stage
        timed(costs, "save", save, learner, checkpoint, directory)
        cold, restored = timed(costs, "cold_restore", restore, directory, inputs_digest)
        cold_index = ActionEvidenceVersions() if arm == "action_versions" else None
        cold_result, cold_ledger, cold_decisions, cold_work = evaluate(
            cold, ScopedAlarmAdapter(allow_disjoint_exclusion=True), world, items, protocol, arm,
            restored["prior"], cold_index, None, costs, restored["acquired"],
        )
        assert restored == checkpoint and (complete, ledger, decisions) == (cold_result, cold_ledger, cold_decisions)
        raw = files(directory)
        assert raw == serialized_files(cold, restored)
        oracle, _ = plan(cold, cold.view(), items, [item.gold.request for item in items], protocol["max_steps"])
        counts, _, hits = score(items, oracle, complete)
        assert not counts["oracle_accepted_without_gold"]
        prices = price_schedule(protocol, world, tick, items)
        charges = {scenario: sum(round(tariffs[key] * 1000) for key in ledger["acquired"])
                   for scenario, tariffs in prices.items()}
        attempts = Counter(ledger["trace"].values())
        attempts.update(acquired=len(ledger["acquired"]), expired=ledger["expired"])
        rows.append(dict(stage=stage, counts=counts, hits=hits, attempts=attempts, planner_work=complete[2],
                         natural=natural_attribution(items, decisions, ledger, complete[0], complete[1], oracle),
                         evidence_work={"warm": warm_work, "cold": cold_work},
                         edits=asdict(edits) if edits is not None else None, versions=versions(cold),
                         fees_microseconds=charges, price_schedule=digest(prices), full=digest(complete[1]),
                         confirmations=digest(ledger), inputs=inputs_digest,
                         snapshot={name: sha256(data).hexdigest() for name, data in raw.items()},
                         bytes={name: len(data) for name, data in raw.items()}))
        # Continue the normal warm learner and its derived versions; the audit uses a new learner and index.
        retained = restored["retained"]
    return dict(rows=rows, costs=costs)


def compare_tracks(tracks):
    plain, full, indexed = (tracks[arm]["rows"] for arm in ARMS)
    for first, reference, candidate in zip(plain, full, indexed, strict=True):
        assert {key: value for key, value in reference.items() if key != "evidence_work"} == {
            key: value for key, value in candidate.items() if key != "evidence_work"
        }
        assert all(first["snapshot"][name] == reference["snapshot"][name] for name in ("state.json", "evidence.json"))
        assert set(first["hits"]) <= set(reference["hits"])


def summarize(worlds, protocol):
    arms = {}
    for arm in ARMS:
        counts, nature, contacts, fees, work = (Counter() for _ in range(5))
        timing = {"cpu": 0., "wall": 0.}
        by_profile = {}
        binding_cpu = 0.
        for world in worlds:
            run = world["arms"][arm]
            totals = {clock: sum(value[clock] for stage, value in run["costs"].items()
                                 if not stage.endswith(("priority_planner", "binding")) and stage not in {"training", "verification"})
                      for clock in timing}
            for clock, value in totals.items():
                timing[clock] += value
            binding_cpu += sum(value["cpu"] for name, value in run["costs"].items() if name.endswith("binding"))
            profile = by_profile.setdefault(f"{world['frequency']}/{world['fanout']}", Counter())
            profile["cpu"] += totals["cpu"]
            for row in run["rows"]:
                counts.update(row["counts"])
                nature.update(row["natural"])
                contacts.update(row["attempts"])
                fees.update(row["fees_microseconds"])
                work.update(row["evidence_work"]["warm"])
                profile["warm_support_reads"] += row["evidence_work"]["warm"].get("support_reads", 0)
                profile["cold_support_reads"] += row["evidence_work"]["cold"].get("support_reads", 0)
                profile["acquired"] += row["attempts"]["acquired"]
                for scenario, fee in row["fees_microseconds"].items():
                    profile[f"fee_{scenario}"] += fee
        arms[arm] = dict(counts=counts, natural=nature, attempts=contacts, time=timing, binding_cpu=binding_cpu,
                         warm_work=work, profiles=by_profile, fees_microseconds=fees,
                         total_equivalent_seconds={scenario: timing["cpu"] + fee / 1_000_000 for scenario, fee in fees.items()})
    full, indexed = (arms[arm]["profiles"]["sparse/1"]["warm_support_reads"] for arm in ("full_reuse", "action_versions"))
    reduction = (full - indexed) / full if full else 0.
    unsafe = sum(row["counts"]["false_accepts"] + row["counts"]["wrong_accepts"] for row in arms.values())
    gate = protocol["gate"]
    payback = {}
    for arm in ("full_reuse", "action_versions"):
        entries = {}
        for profile, current in arms[arm]["profiles"].items():
            priority = arms["no_reuse"]["profiles"][profile]
            extra = current["cpu"] - priority["cpu"]
            saved = priority["acquired"] - current["acquired"]
            entries[profile] = dict(extra_cpu_seconds=extra, saved_confirmations=saved,
                                    uniform_break_even_ms=max(0., 1000 * extra / saved) if saved > 0 else None,
                                    net_seconds={scenario: extra + (current[f"fee_{scenario}"] - priority[f"fee_{scenario}"])
                                                 / 1_000_000 for scenario in protocol["confirmation_price_ms"]})
        payback[arm] = entries
    return dict(arms=arms, sparse_narrow_reduction=reduction, unsafe=unsafe, payback=payback,
                adoption_gate=reduction >= gate["min_sparse_narrow_proof_read_reduction"] and unsafe <= gate["max_unsafe_accepts"])


def semantic_rows(rows):
    return [(world["id"], {arm: item["rows"] for arm, item in world["arms"].items()}) for world in rows]


def run(protocol, corpus):
    rows = []
    for world in worlds(protocol):
        offset = int(world.inputs.id) % len(ARMS)
        common_cost = {}
        initial = timed(common_cost, "initial", initial_world, protocol, world)
        with TemporaryDirectory() as directory:
            tracks = {arm: run_arm(protocol, corpus, world, arm, Path(directory) / arm, initial, common_cost["initial"])
                      for arm in ARMS[offset:] + ARMS[:offset]}
        compare_tracks(tracks)
        rows.append(dict(id=world.inputs.id, frequency=world.frequency, fanout=world.fanout, arms=tracks))
    return dict(protocol_sha256=list(FROZEN), worlds=rows, semantic_sha256=digest(semantic_rows(rows)), summary=summarize(rows, protocol))


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    protocol, corpus = frozen_inputs()
    if args.compare:
        first, second = [json.loads(path.read_bytes()) for path in (args.report, args.compare)]
        rows = semantic_rows(first["worlds"])
        if (not rows or rows != semantic_rows(second["worlds"]) or any(
                report["protocol_sha256"] != list(FROZEN) or report["semantic_sha256"] != digest(rows)
                for report in (first, second))):
            raise ValueError("action evidence, complete results, cost distribution or saved bytes changed")
        print(f"Exact action-evidence parity: {first['semantic_sha256']}")
    else:
        report = run(protocol, corpus)
        args.report.write_bytes(canonical(report) + b"\n")
        print(json.dumps({key: value for key, value in report["summary"].items() if key not in {"arms", "payback"}}, sort_keys=True))
