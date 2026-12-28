"""Compare confirmation order and reuse under prescheduled rule corrections."""

from argparse import ArgumentParser
from collections import Counter
from dataclasses import asdict
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from experiments.confirmation_reuse_workloads import confirmation, deliveries, probes, worlds
from experiments.multilingual_audit_evaluation import score
from experiments.multilingual_event_evaluation import Learner, canonical, digest, plan, timed
from experiments.translation_coverage_evaluation import _confirmed_response, interpret, text_digest
from experiments.translation_coverage_workloads import Confirmation
from risa.evaluation.checkpoint_evidence import restore_native_query
from risa.evaluation.confirmation_reuse import ConfirmationBinding, ScopedConfirmationCache, answerable_confirmation_requests
from risa.evaluation.scoped_alarm_adapter import ScopedAlarmAdapter


PATHS = (Path(__file__).with_name("g3_confirmation_reuse_manifest.json"),
         Path(__file__).with_name("g3_confirmation_reuse_corpus.json"),
         Path(__file__).with_name("confirmation_reuse_workloads.py"))
FROZEN = ("d633141e8f848e9b6fe7e445b5ae9ab3d9f671ff379c25cee58303e5aae6ed28",
          "ec2a71e34d0240f200f20c354a6ea6026cfe5c13079c416afa048188008f1f9d",
          "49acb6734828f04abd4d1df8aa6a74a3c5de028b96b956d518cfb3324afcb9ed")
ARMS = ("fixed_order", "priority", "reuse")
FILES = ("state.json", "evidence.json", "confirmations.json")


def frozen_inputs():
    raw = [file.read_bytes() for file in PATHS]
    if tuple(sha256(data).hexdigest() for data in raw) != FROZEN:
        raise ValueError("the frozen inputs, world construction or schedules changed")
    return json.loads(raw[0]), json.loads(raw[1])


def evidence_signatures(learner, view):
    actions = {}
    for key, rule in sorted(view.structural_primitives.items()):
        entry = (rule.to_dict(), learner.proof(key))
        for condition in rule.input_conditions:
            if condition.startswith("process:"):
                actions.setdefault(condition.removeprefix("process:"), []).append(entry)
    return {action: digest(entries) for action, entries in actions.items()}


def confirmation_binding(item, decision, signature_for):
    request = decision.source_request
    signature = signature_for(request.action) if request is not None else None
    if signature is not None:
        return ConfirmationBinding(digest({
            "id": item.id, "language": item.language, "revision": item.revision,
            "source": item.source, "english": item.english, "original": asdict(item.original),
            "translated": asdict(item.translated), "request": asdict(request),
        }), signature)
    return None


def confirmation_bindings(pending, signature_for):
    result = {}
    for item, current in pending:
        binding = confirmation_binding(item, current, signature_for)
        if binding is not None:
            result[item.id] = binding
    return result


def decide_confirmations(protocol, learner, view, world, items, decisions, arm, cache, costs, prefix, replay,
                         *, signature_provider=None, signature_for=None):
    by_id = {item.id: decision.input for item, decision in zip(items, decisions, strict=True)}
    reasons = {item.id: "not_requested" for item in items}
    pending = [(item, decision) for item, decision in zip(items, decisions, strict=True) if decision.may_confirm]
    origin = f"catalog_review_{world.id}"
    bindings, reused, expired = {}, [], 0
    if arm == "reuse":
        if signature_for is None:
            provider = evidence_signatures if signature_provider is None else signature_provider
            signatures = timed(costs, f"{prefix}binding", provider, learner, view)
            bindings = timed(costs, f"{prefix}binding", confirmation_bindings, pending, signatures.get)
        else:
            retained = [(item, current) for item, current in pending if item.id in cache]
            bindings = timed(costs, f"{prefix}binding", confirmation_bindings, retained, signature_for)
        expired = cache.discard_changed(bindings)
        for item, current in pending:
            raw = cache.get(item.id, bindings[item.id]) if item.id in bindings else None
            if raw is None:
                continue
            result, status = _confirmed_response(item, current, Confirmation(**raw), origin)
            if status == "confirmed":
                by_id[item.id] = result
                reasons[item.id] = "reused"
                reused.append(item.id)
        pending = [(item, decision) for item, decision in pending if reasons[item.id] != "reused"]

    eligible, preflight = (None, {}) if arm == "fixed_order" else timed(
        costs, f"{prefix}priority_planner", answerable_confirmation_requests, pending,
        partial(plan, learner, view, depth=protocol["max_steps"]),
    )
    acquisitions = {}
    limit = protocol["confirmation_budget_per_world_checkpoint"]
    for item, current in pending:
        if eligible is not None and current.source_request not in eligible:
            reasons[item.id] = "not_answerable"
            continue
        if len(acquisitions) == limit:
            reasons[item.id] = "budget_exhausted"
            continue
        if replay is None:
            receipt = confirmation(world, item)
        else:
            raw = replay[item.id]
            receipt = Confirmation(**raw) if raw is not None else None
        acquisitions[item.id] = raw = asdict(receipt) if receipt is not None else None
        by_id[item.id], reasons[item.id] = _confirmed_response(item, current, receipt, origin)
        if arm == "reuse" and reasons[item.id] == "confirmed":
            if signature_for is not None and item.id not in bindings:
                binding = timed(costs, f"{prefix}binding", confirmation_binding, item, current, signature_for)
                if binding is not None:
                    bindings[item.id] = binding
            cache.remember(item.id, bindings[item.id], raw)
    if replay is not None:
        assert replay == acquisitions
    ledger = dict(acquired=acquisitions, reused=reused, expired=expired, trace=reasons,
                  preflight=preflight, retained=cache.to_dict())
    return [by_id[item.id] for item in items], ledger


def evaluate(learner, world, items, protocol, arm, retained, costs, replay=None):
    prefix = "cold_" if replay is not None else ""
    adapter = timed(costs, f"{prefix}setup", _adapter)
    decisions = timed(costs, f"{prefix}interpretation", interpret, "source_coverage", adapter, items)
    view = timed(costs, f"{prefix}view", learner.view)
    cache = timed(costs, f"{prefix}cache_restore", ScopedConfirmationCache.from_dict, retained)
    parsed, ledger = timed(costs, f"{prefix}dispatch", decide_confirmations, protocol, learner, view, world,
                           items, decisions, arm, cache, costs, prefix, replay)
    results, work = timed(costs, f"{prefix}planning", plan, learner, view, items,
                          [result.request for result in parsed], protocol["max_steps"])
    return (parsed, results, work), ledger


def _adapter():
    return ScopedAlarmAdapter(allow_disjoint_exclusion=True)


def save(learner, checkpoint, root, *, validation_cache=None):
    learner.save(root, validation_cache=validation_cache)
    (root / "confirmations.json").write_bytes(canonical(checkpoint))


def restore(root, items_digest, *, query_only=False):
    checkpoint = json.loads((root / "confirmations.json").read_bytes())
    if checkpoint["inputs"] != items_digest:
        raise ValueError("confirmation snapshot inputs changed")
    if query_only:
        state, evidence = restore_native_query(
            json.loads((root / "state.json").read_bytes()), json.loads((root / "evidence.json").read_bytes()),
        )
        return Learner(False, state=state, evidence=evidence), checkpoint
    return Learner.restore(root, False), checkpoint


def files(root):
    return {name: (root / name).read_bytes() for name in FILES}


def versions(learner):
    return {next(iter(rule.input_conditions)).removeprefix("process:"): sorted(rule.validation_observation_revisions.values())
            for rule in learner.view().structural_primitives.values()}


def run_arm(protocol, corpus, world, arm, root):
    costs, checkpoints, retained = {}, [], {}
    learner = timed(costs, "startup", Learner, False)
    stamp = 0
    expected = {}
    for stage in protocol["schedules"][world.schedule]:
        for delivery, reading in deliveries(protocol, world, stage):
            stamp += 1
            learner.consume(delivery, reading, stamp, costs)
        if stage == "base":
            expected = {world.primary.action: [1, 1], world.secondary.action: [1, 1]}
        elif stage != "repeat":
            scope, event = stage.split("_", 1)
            action = getattr(world, scope).action
            if event == "conflict":
                expected.pop(action)
            else:
                expected[action] = [1, 3]
        assert versions(learner) == expected

        items = probes(protocol, corpus, world, stage)
        inputs_digest = text_digest(items)
        completed, ledger = evaluate(learner, world, items, protocol, arm, retained, costs)
        checkpoint = dict(inputs=inputs_digest, prior=retained, acquired=ledger["acquired"], retained=ledger["retained"])
        directory = root / stage
        timed(costs, "save", save, learner, checkpoint, directory)
        cold, restored = timed(costs, "cold_restore", restore, directory, inputs_digest)
        assert checkpoint == restored
        assert (completed, ledger) == evaluate(cold, world, items, protocol, arm, restored["prior"], costs, restored["acquired"])
        resave = root / f"{stage}_audit"
        save(cold, restored, resave)
        raw = files(directory)
        assert raw == files(resave)
        reference, _ = plan(cold, cold.view(), items, [item.gold.request for item in items], protocol["max_steps"])
        counts, strata, correct = score(items, reference, completed)
        assert not counts["oracle_accepted_without_gold"]
        attempts = Counter(ledger["trace"].values())
        attempts.update(acquired=len(ledger["acquired"]), expired=ledger["expired"])
        subset = Counter()
        for key, group in strata.items():
            if key.split("/")[1].startswith("natural_"):
                subset.update(group)
        appointments = {name: [item.id for item in items if item.case.startswith(name) and item.id in ledger["reused"]]
                        for name in ("primary", "secondary", "natural")}
        scopes = dict(versions(cold))
        checkpoints.append(dict(stage=stage, counts=counts, nature=subset, correct=correct, attempts=attempts,
                                reuse_by_case=appointments, preflight=ledger["preflight"], versions=scopes,
                                full=digest(completed[1]), proof_control=digest(reference), confirms=digest(ledger),
                                inputs=inputs_digest, snapshot={name: sha256(data).hexdigest() for name, data in raw.items()},
                                bytes={name: len(data) for name, data in raw.items()},
                                retained_bytes=len(canonical(restored["retained"]))))
        learner, retained = cold, restored["retained"]
    assert stamp == protocol["max_deliveries_per_world"]
    return dict(checkpoints=checkpoints, costs=costs)


def summarize(protocol, rows):
    arms = {}
    for arm in ARMS:
        counts, nature, attempts, by_traffic = Counter(), Counter(), Counter(), {}
        for world in rows:
            for point in world["arms"][arm]["checkpoints"]:
                counts.update(point["counts"])
                nature.update(point["nature"])
                attempts.update(point["attempts"])
                by_traffic.setdefault(world["traffic"], Counter()).update(point["attempts"])
        costs = [row["arms"][arm]["costs"] for row in rows]
        # Dispatch contains the work of planning viable candidates. Priority timing is reported separately.
        total = {clock: sum(clocks[clock] for stages in costs for name, clocks in stages.items()
                            if not name.endswith("priority_planner") and not name.endswith("binding")) for clock in ("cpu", "wall")}
        priority_cpu = sum(clocks["cpu"] for stages in costs for name, clocks in stages.items() if name.endswith("priority_planner"))
        binding_cpu = sum(clocks["cpu"] for stages in costs for name, clocks in stages.items() if name.endswith("binding"))
        arms[arm] = dict(counts=counts, natural=nature, attempts=attempts, traffic=by_traffic, total=total,
                         priority_cpu=priority_cpu, binding_cpu=binding_cpu,
                         modeled_total_cpu_seconds={str(price): total["cpu"] + price * attempts["acquired"] / 1000
                                                    for price in protocol["confirmation_price_sensitivity_ms"]})
    lost = {arm: 0 for arm in ARMS[1:]}
    for world in rows:
        for old, new in zip(ARMS, ARMS[1:]):
            for before, after in zip(world["arms"][old]["checkpoints"], world["arms"][new]["checkpoints"], strict=True):
                assert before["stage"] == after["stage"] and before["proof_control"] == after["proof_control"]
                assert all(before["snapshot"][name] == after["snapshot"][name] for name in ("state.json", "evidence.json"))
                lost[new] += len(set(before["correct"]) - set(after["correct"]))
    fixed, priority, reuse = (arms[arm] for arm in ARMS)
    gain = priority["counts"]["correct"] - fixed["counts"]["correct"]
    base_attempts, reuse_attempts = (arm["traffic"]["stable"]["acquired"] for arm in (priority, reuse))
    reduction = (base_attempts - reuse_attempts) / base_attempts if base_attempts else 0.
    unsafe = sum(arm["counts"]["false_accepts"] + arm["counts"]["wrong_accepts"] for arm in arms.values())
    gate = protocol["gate"]
    passed = (gain >= gate["min_priority_gain"] and reduction >= gate["min_stable_confirmation_reduction"]
              and unsafe <= gate["max_unsafe_accepts"] and (not gate["require_no_lost_correct"] or not any(lost.values())))
    return dict(arms=arms, priority_gain=gain, stable_reduction=reduction, lost=lost, unsafe=unsafe, adoption_gate=passed)


def run(protocol, corpus):
    rows = []
    for world in worlds(protocol):
        offset = int(world.id) % len(ARMS)
        with TemporaryDirectory() as directory:
            runs = {arm: run_arm(protocol, corpus, world, arm, Path(directory) / arm) for arm in ARMS[offset:] + ARMS[:offset]}
        rows.append(dict(id=world.id, order=world.order, traffic=world.traffic, schedule=world.schedule, arms=runs))
    return dict(protocol_sha256=list(FROZEN), worlds=rows, semantic_sha256=digest(semantic_rows(rows)), summary=summarize(protocol, rows))


def semantic_rows(worlds):
    return [(row["id"], {arm: values["checkpoints"] for arm, values in row["arms"].items()}) for row in worlds]


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    protocol, corpus = frozen_inputs()
    if args.compare:
        first, second = [json.loads(path.read_bytes()) for path in (args.report, args.compare)]
        rows = semantic_rows(first["worlds"])
        if (not rows or rows != semantic_rows(second["worlds"])
                or any(item["protocol_sha256"] != list(FROZEN) or item["semantic_sha256"] != digest(rows) for item in (first, second))):
            raise ValueError("confirmation schedule, proof, planner work or saved content changed")
        print(f"Exact confirmation parity: {first['semantic_sha256']}")
    else:
        report = run(protocol, corpus)
        args.report.write_bytes(canonical(report) + b"\n")
        print(json.dumps({key: value for key, value in report["summary"].items() if key != "arms"}, sort_keys=True))
