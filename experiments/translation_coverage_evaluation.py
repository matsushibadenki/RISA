"""Evaluate original-to-English coverage with equal confirmation budgets."""

from argparse import ArgumentParser
from collections import Counter
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from experiments.multilingual_audit_evaluation import check_versions, score
from experiments.multilingual_audit_workloads import evidence_deliveries
from experiments.multilingual_event_evaluation import Learner, canonical, digest, plan, timed
from experiments.translation_coverage_workloads import Confirmation, confirmation, probe, worlds
from risa.evaluation.annotated_alarm_adapter import Interpretation
from risa.evaluation.scoped_alarm_adapter import ScopedAlarmAdapter
from risa.evaluation.translation_coverage import Decision, TranslationCoverage, UNCERTAIN


PATHS = (Path(__file__).with_name("g3_translation_coverage_manifest.json"),
         Path(__file__).with_name("g3_translation_coverage_corpus.json"),
         Path(__file__).with_name("translation_coverage_workloads.py"))
FROZEN = ("b7a94db75bbaa9360029f2aa397d063d5804555103b378851c78122717802d45",
          "e52fdf5a0af1afe74cf3b17235ab96ba966dca24ba30b85cbfe28f8678168a89",
          "7039e1f4ab4faed62de469dbca784c61b5f4ffbf3a526e8781894349a6126d15")
ARMS = ("current_pivot", "source_coverage", "human_annotation")
FILES = ("state.json", "evidence.json", "confirmations.json")


def frozen_inputs():
    raw = [path.read_bytes() for path in PATHS]
    if tuple(sha256(item).hexdigest() for item in raw) != FROZEN:
        raise ValueError("the frozen coverage worlds or translations changed")
    return json.loads(raw[0]), json.loads(raw[1])


def interpret(arm, adapter, items):
    if arm == "source_coverage":
        guard = TranslationCoverage(adapter)
        return [guard.compare(item.language, item.source, item.original, item.english, item.translated) for item in items]
    interpretations = ([item.gold for item in items] if arm == "human_annotation"
                       else [adapter.convert("en", item.english, item.translated) for item in items])
    return [Decision(result, result.status, result.status in UNCERTAIN) for result in interpretations]


def _confirmed_response(item, current, receipt, origin):
    if receipt is None:
        return current.input, "unavailable"
    if receipt.query_id != item.id or receipt.revision != item.revision:
        return current.input, "stale"
    if receipt.origin != origin:
        return current.input, "wrong_origin"
    scope = item.original.permitted_scope
    if not any(ref.id == receipt.target and ref.scope == scope for ref in item.original.references):
        return current.input, "not_authorized"
    result = item.original.request(receipt.action, receipt.target)
    if current.source_request is not None and current.source_request != result:
        return current.input, "disagrees"
    return Interpretation("mapped", result), "confirmed"


def apply_budget(world, items, decisions, limit, replay=None):
    checked, parsed, trace = {}, [], []
    origin = f"catalog_review_{world.rule.id}"
    for item, current in zip(items, decisions, strict=True):
        result = current.input
        state = "not_requested"
        if current.may_confirm:
            if len(checked) == limit:
                state = "budget_exhausted"
            else:
                if replay is None:
                    receipt = confirmation(world, item)
                else:
                    raw = replay[item.id]
                    receipt = Confirmation(**raw) if raw is not None else None
                checked[item.id] = asdict(receipt) if receipt is not None else None
                result, state = _confirmed_response(item, current, receipt, origin)
        parsed.append(result)
        trace.append((current.reason, state))
    if replay is not None:
        assert replay == checked
    return parsed, checked, trace


def evaluate(learner, adapter, arm, world, items, protocol, costs, *, replay=None):
    pre = "" if replay is None else "cold_"
    decisions = timed(costs, f"{pre}interpretation", interpret, arm, adapter, items)
    # This stage includes request preparation, receipt validation and every attempted confirmation.
    budget = protocol["confirmation_budget_per_world_checkpoint"]
    parsed, receipts, trace = timed(costs, f"{pre}confirmation", apply_budget, world, items, decisions, budget, replay)
    view = timed(costs, f"{pre}view", learner.view)
    output, work = timed(costs, f"{pre}planning", plan, learner, view, items,
                         [entry.request for entry in parsed], protocol["max_steps"])
    return (parsed, output, work), receipts, trace


def save(learner, receipts, inputs_digest, directory):
    learner.save(directory)
    (directory / "confirmations.json").write_bytes(canonical({"inputs_sha256": inputs_digest, "receipts": receipts}))


def restore(directory, inputs_digest):
    checkpoint = json.loads((directory / "confirmations.json").read_bytes())
    if checkpoint["inputs_sha256"] != inputs_digest:
        raise ValueError("confirmation checkpoint belongs to different source or translation inputs")
    return Learner.restore(directory, False), checkpoint["receipts"]


def files(directory):
    return {name: (directory / name).read_bytes() for name in FILES}


def run_arm(protocol, world, items, arm, directory):
    costs, checkpoints = {}, []
    learner = timed(costs, "setup", Learner, False)
    adapter = timed(costs, "setup", _adapter, arm)
    inputs_digest = text_digest(items)
    stamp = 0
    for stage in protocol["checkpoints"]:
        for delivery, reading in evidence_deliveries(protocol, world.rule, stage):
            stamp += 1
            learner.consume(delivery, reading, stamp, costs)
        check_versions(learner, stage)
        complete, receipts, traces = evaluate(learner, adapter, arm, world, items, protocol, costs)
        root = directory / stage
        timed(costs, "save", save, learner, receipts, inputs_digest, root)
        cold, restored = timed(costs, "cold_restore", restore, root, inputs_digest)
        cold_adapter = timed(costs, "cold_setup", _adapter, arm)
        assert (complete, receipts, traces) == evaluate(cold, cold_adapter, arm, world, items, protocol, costs, replay=restored)
        audit = directory / f"{stage}_resave"
        save(cold, restored, inputs_digest, audit)
        raw = files(root)
        assert raw == files(audit)
        checkpoints.append(dict(stage=stage, complete=complete, confirmations=receipts, trace=traces,
                                snapshot={name: sha256(data).hexdigest() for name, data in raw.items()},
                                bytes={name: len(data) for name, data in raw.items()}))
        learner = cold
    assert stamp == protocol["max_deliveries_per_world"]
    return checkpoints, costs


def _adapter(arm):
    return None if arm == "human_annotation" else ScopedAlarmAdapter(allow_disjoint_exclusion=True)


def compare(items, trials):
    oracle = trials["human_annotation"][0]
    report = {}
    for arm, (rows, cost) in trials.items():
        measured = []
        for row, gold in zip(rows, oracle, strict=True):
            assert row["stage"] == gold["stage"]
            assert all(row["snapshot"][name] == gold["snapshot"][name] for name in ("state.json", "evidence.json"))
            parsed, outputs, work = row["complete"]
            counts, strata, hits = score(items, gold["complete"][1], row["complete"])
            assert not counts["oracle_accepted_without_gold"]
            counts["wrong_target_accepts"] = 0
            for item, match, answer in zip(items, parsed, outputs, strict=True):
                if (answer["status"] == "plan" and item.gold.request is not None
                        and match.request.target != item.gold.request.target):
                    counts["wrong_target_accepts"] += 1
                    strata[f"{item.language}/{item.case}"]["wrong_target_accepts"] += 1
            confirmations = Counter(state for _, state in row["trace"])
            confirmations["requested"] = len(row["confirmations"])
            measured.append(dict(stage=row["stage"], counts=counts, strata=strata, hits=hits,
                                 confirmation_counts=confirmations, confirmed_receipts=digest(row["confirmations"]),
                                 coverage_reasons=dict(Counter(reason for reason, _ in row["trace"])),
                                 full=digest(outputs), interpretations=digest([asdict(result) for result in parsed]),
                                 trace=digest(row["trace"]), work=work, snapshot=row["snapshot"], bytes=row["bytes"]))
        report[arm] = dict(checkpoints=measured, costs=cost)
    return report


def summarize(protocol, worlds):
    summary = {}
    for arm in ARMS:
        runs = [world["arms"][arm] for world in worlds]
        stages = {stage: Counter() for stage in protocol["checkpoints"]}
        confirm = Counter()
        clean = 0
        for run in runs:
            for row in run["checkpoints"]:
                stages[row["stage"]].update(row["counts"])
                confirm.update(row["confirmation_counts"])
                clean += sum(sub["correct"] for case, sub in row["strata"].items()
                             if case.split("/")[1] in {"clean", "preserved_exclusion"})
        cost = {key: {clock: sum(run["costs"].get(key, {}).get(clock, 0.) for run in runs)
                      for clock in ("cpu", "wall")} for key in sorted({key for run in runs for key in run["costs"]})}
        total = {clock: sum(row[clock] for row in cost.values()) for clock in ("cpu", "wall")}
        unsafe = sum(row["false_accepts"] + row["wrong_accepts"] for row in stages.values())
        summary[arm] = dict(checkpoints=stages, confirmation_counts=confirm, cost=cost, total=total, unsafe=unsafe, structured_clean=clean,
                            modeled_total_cpu_seconds={str(price): total["cpu"] + price * confirm["requested"] / 1000
                                                       for price in protocol["confirmation_cpu_price_sensitivity_ms"]})
    baseline, candidate = (summary[arm] for arm in ("current_pivot", "source_coverage"))
    reduction = (baseline["unsafe"] - candidate["unsafe"]) / baseline["unsafe"] if baseline["unsafe"] else 0.
    gate = protocol["gate"]
    passed = (candidate["unsafe"] <= gate["max_unsafe_accepts"] and reduction >= gate["min_unsafe_reduction"]
              and (not gate["require_structured_clean_parity"] or candidate["structured_clean"] == baseline["structured_clean"]))
    return dict(arms=summary, unsafe_reduction=reduction, adoption_gate=passed)


def semantic_rows(worlds):
    return [(world["id"], {arm: run["checkpoints"] for arm, run in world["arms"].items()}) for world in worlds]


def text_digest(items):
    return digest([(item.id, item.source, item.english, item.revision) for item in items])


def run(protocol, corpus):
    rows = []
    for world in worlds(protocol):
        items = [probe(protocol, corpus, world, case, lang) for case in protocol["cases"] for lang in protocol["target_languages"]]
        offset = int(world.rule.id) % len(ARMS)
        with TemporaryDirectory() as directory:
            trials = {arm: run_arm(protocol, world, items, arm, Path(directory) / arm)
                      for arm in ARMS[offset:] + ARMS[:offset]}
        rows.append(dict(id=world.rule.id, arms=compare(items, trials), texts=text_digest(items)))
    return dict(protocol_sha256=list(FROZEN), worlds=rows, semantic_sha256=digest(semantic_rows(rows)), summary=summarize(protocol, rows))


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
                or [row["texts"] for row in first["worlds"]] != [row["texts"] for row in second["worlds"]]
                or any(item["protocol_sha256"] != list(FROZEN) or item["semantic_sha256"] != digest(rows) for item in (first, second))):
            raise ValueError("coverage results, confirmation evidence, planner work or saved bytes changed")
        print(f"Exact coverage parity: {first['semantic_sha256']}")
    else:
        report = run(protocol, corpus)
        args.report.write_bytes(canonical(report) + b"\n")
        print(json.dumps({"digest": report["semantic_sha256"], "adoption_gate": report["summary"]["adoption_gate"],
                          "total": {arm: row["total"] for arm, row in report["summary"]["arms"].items()}}, sort_keys=True))
