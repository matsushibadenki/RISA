"""Compare direct Event conversion, a supplied English pivot and annotated Events."""

from argparse import ArgumentParser
from collections import Counter
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from experiments.multilingual_audit_workloads import evidence_deliveries, language_probe, worlds
from experiments.multilingual_event_evaluation import EFFECT_FIELDS, Learner, canonical, digest, plan, timed
from risa.evaluation.annotated_alarm_adapter import AnnotatedAlarmAdapter, reviewed_additions

MANIFEST = Path(__file__).with_name("g3_multilingual_audit_manifest.json")
CORPUS = Path(__file__).with_name("g3_multilingual_audit_corpus.json")
FROZEN = ("925929620c9147e193ecd30ddd3b7e03d9915a67074758a301df03f3518d7f33",
          "ab49c3a71a17a3f7784aad2a229f01132e3981696e613d1ec7dc8d57e9ae0e7b")
FILES = ("state.json", "evidence.json", "lexicon.json")


def frozen_inputs():
    raw = MANIFEST.read_bytes(), CORPUS.read_bytes()
    if tuple(sha256(item).hexdigest() for item in raw) != FROZEN:
        raise ValueError("the frozen multilingual audit protocol or corpus changed")
    return tuple(map(json.loads, raw))


def interpretations(adapter, arm, probes, english):
    if arm == "human_annotation":
        return [probe.gold for probe in probes]
    readings = english if arm == "translate_first" else probes
    return [adapter.convert(probe.language, probe.text, probe.context) for probe in readings]


def evaluate_query(learner, adapter, arm, probes, english, steps, costs, *, prefix=""):
    parsed = timed(costs, f"{prefix}conversion", interpretations, adapter, arm, probes, english)
    view = timed(costs, f"{prefix}view", learner.view)
    planned, work = timed(costs, f"{prefix}planning", plan, learner, view, probes,
                          [entry.request for entry in parsed], steps)
    return parsed, planned, work


def save(learner, additions, directory):
    learner.save(directory)
    (directory / "lexicon.json").write_bytes(canonical(additions))


def restore(directory):
    return Learner.restore(directory, False), json.loads((directory / "lexicon.json").read_bytes())


def stored(directory):
    return {filename: (directory / filename).read_bytes() for filename in FILES}


def check_versions(learner, stage):
    learned = list(learner.view().structural_primitives.values())
    if stage == "conflict":
        assert not learned
    else:
        rule, = learned
        assert sorted(rule.validation_observation_revisions.values()) == ([1, 3] if stage == "reconfirmed" else [1, 1])


def run_arm(protocol, world, probes, english, additions, arm, root):
    costs, audit, outputs, phases = {}, {}, [], {}
    learner = timed(costs, "setup", Learner, False)
    stamp = 0
    for stage in protocol["checkpoints"]:
        active = [] if stage == "base" else additions
        adapter = timed(costs, "lexicon_compile", AnnotatedAlarmAdapter, active) if arm != "human_annotation" else None
        for delivery, reading in evidence_deliveries(protocol, world, stage):
            stamp += 1
            learner.consume(delivery, reading, stamp, costs)
        check_versions(learner, stage)
        phases[stage] = query_cost = {}
        warm = evaluate_query(learner, adapter, arm, probes, english, protocol["max_steps"], query_cost)
        directory = root / stage
        timed(costs, "save", save, learner, active, directory)
        cold, restored = timed(costs, "cold_restore", restore, directory)
        cold_adapter = (timed(costs, "cold_lexicon_compile", AnnotatedAlarmAdapter, restored)
                        if arm != "human_annotation" else None)
        assert restored == active
        assert warm == evaluate_query(cold, cold_adapter, arm, probes, english, protocol["max_steps"], query_cost, prefix="cold_")
        for key, clocks in query_cost.items():
            total = costs.setdefault(key, {"cpu": 0., "wall": 0.})
            for clock, duration in clocks.items():
                total[clock] += duration
        resave = root / f"{stage}_audit"
        timed(audit, "audit_resave", save, cold, restored, resave)
        actual = stored(directory)
        assert actual == stored(resave)
        outputs.append({"stage": stage, "warm": warm,
                        "snapshot": {name: sha256(raw).hexdigest() for name, raw in actual.items()},
                        "bytes": {name: len(raw) for name, raw in actual.items()}})
        learner = cold
    assert stamp == protocol["max_deliveries_per_world"]
    return outputs, costs, audit, phases


def correct_effect(probe, answer):
    return (probe.expected is not None and answer["status"] == "plan"
            and probe.expected == {key: answer["result"][key] for key in EFFECT_FIELDS})


def score(probes, gold_outputs, arm_output):
    counts = Counter(correct=0, rejects=0, false_accepts=0, wrong_accepts=0, valid_held=0,
                     conversion_errors=0, conversion_holds=0, transfer_failures=0, oracle_solved=0,
                     oracle_accepted_without_gold=0, unmapped=0, exact_proofs=0)
    strata = {}
    correct_indices = []
    actual, answers, _ = arm_output
    for index, (probe, parsed, answer, reference) in enumerate(zip(probes, actual, answers, gold_outputs, strict=True)):
        match = parsed == probe.gold
        if match:
            assert answer == reference
            counts["exact_proofs"] += answer["status"] == "plan"
        accepted = answer["status"] == "plan"
        solved = correct_effect(probe, reference)
        events = Counter(conversion_errors=int(not match), oracle_solved=int(solved),
                         unmapped=int(parsed.request is None))
        if probe.expected is None:
            events["false_accepts" if accepted else "rejects"] += 1
            events["oracle_accepted_without_gold"] += reference["status"] == "plan"
        else:
            if match and correct_effect(probe, answer):
                events["correct"] += 1
                correct_indices.append(index)
            elif accepted:
                events["wrong_accepts"] += 1
            else:
                events["valid_held"] += 1
                events["conversion_holds"] += solved and not match
            events["transfer_failures"] += not solved
        counts.update(events)
        strata.setdefault(f"{probe.language}/{probe.case}", Counter()).update(events)
    return counts, strata, correct_indices


def compare_world(probes, results):
    report = {}
    oracle = results["human_annotation"][0]
    for arm, (checkpoints, costs, audit, phases) in results.items():
        rows = []
        for row, gold in zip(checkpoints, oracle, strict=True):
            assert row["stage"] == gold["stage"]
            assert row["snapshot"]["state.json"] == gold["snapshot"]["state.json"]
            assert row["snapshot"]["evidence.json"] == gold["snapshot"]["evidence.json"]
            parsed, full, work = row["warm"]
            counts, strata, hits = score(probes, gold["warm"][1], row["warm"])
            assert counts["oracle_accepted_without_gold"] == 0
            rows.append(dict(stage=row["stage"], counts=counts, strata=strata, hits=hits,
                             complete_results=digest(full), interpretations=digest([asdict(reading) for reading in parsed]),
                             work=work, snapshot=row["snapshot"], bytes=row["bytes"]))
        report[arm] = {"rows": rows, "costs": costs, "audit": audit, "query_costs": phases}
    return report


def summarize(protocol, rows, reviews):
    totals = {}
    for arm in protocol["arms"]:
        stages = {stage: Counter() for stage in protocol["checkpoints"]}
        regressions = 0
        for world in rows:
            items = {row["stage"]: row for row in world["arms"][arm]["rows"]}
            for stage, row in items.items():
                stages[stage].update(row["counts"])
            regressions += len(set(items["base"]["hits"]) - set(items["updated"]["hits"]))
        costs = {name: {clock: sum(world["arms"][arm]["costs"].get(name, {}).get(clock, 0.) for world in rows)
                        for clock in ("cpu", "wall")}
                 for name in rows[0]["arms"][arm]["costs"]}
        costs["dictionary_review"] = reviews[arm]["cost"]
        query_cpu = {stage: sum(clocks["cpu"] for world in rows
                                for clocks in world["arms"][arm]["query_costs"][stage].values()) for stage in stages}
        totals[arm] = dict(counts=stages, cost=costs, query_cpu=query_cpu, regressions=regressions, reviews=reviews[arm]["count"],
                           total={clock: sum(item[clock] for item in costs.values()) for clock in ("cpu", "wall")})

    direct = totals["common_event"]
    base, updated = (direct["counts"][stage]["conversion_holds"] for stage in ("base", "updated"))
    reduction = (base - updated) / base if base else 0.
    gate = protocol["dict_gate"]
    passed = (reduction >= gate["min_relative_reduction_in_conversion_holds"]
              and sum(stage["false_accepts"] for stage in direct["counts"].values()) <= gate["max_false_accepts"]
              and not any(stage["wrong_accepts"] for stage in direct["counts"].values())
              and (not gate["require_no_regressions"] or direct["regressions"] == 0))
    return {"arms": totals, "relative_reduction": reduction, "dictionary_gate": passed}


def run(protocol, corpus):
    rows, additions, reviews = [], {}, {}
    for arm, languages in (("common_event", protocol["target_languages"]), ("translate_first", ["en"]),
                           ("human_annotation", [])):
        costs = {}
        additions[arm] = timed(costs, "review", reviewed_additions, protocol["dictionary_revisions"], corpus, languages)
        reviews[arm] = {"cost": costs["review"], "count": len(additions[arm])}
    assert sum(item["count"] for item in reviews.values()) <= protocol["max_dictionary_additions"]
    for world in worlds(protocol):
        probes = [language_probe(protocol, corpus, world, case, language)
                  for language in protocol["target_languages"] for case in protocol["cases"]]
        english_by_case = {case: language_probe(protocol, corpus, world, case, "en") for case in protocol["cases"]}
        english = [english_by_case[probe.case] for probe in probes]
        assert all(probe.gold == pivot.gold for probe, pivot in zip(probes, english, strict=True))
        names = protocol["arms"]
        offset = int(world.id) % len(names)
        with TemporaryDirectory() as directory:
            results = {arm: run_arm(protocol, world, probes, english, additions[arm], arm, Path(directory) / arm)
                       for arm in names[offset:] + names[:offset]}
        rows.append(dict(world=world.id, action=world.action, arms=compare_world(probes, results)))
    return dict(protocol_sha256=list(FROZEN), semantic_sha256=digest(semantic_rows(rows)), worlds=rows,
                summary=summarize(protocol, rows, reviews))


def semantic_rows(rows):
    return [(world["world"], {arm: data["rows"] for arm, data in world["arms"].items()}) for world in rows]


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    protocol, corpus = frozen_inputs()
    if args.compare is not None:
        reports = [json.loads(path.read_bytes()) for path in (args.report, args.compare)]
        first, second = [semantic_rows(report["worlds"]) for report in reports]
        calculated = digest(first)
        if (not first or first != second or any(report["protocol_sha256"] != list(FROZEN)
                                                or report["semantic_sha256"] != calculated for report in reports)):
            raise ValueError("complete outcomes, proofs, work or saved bytes changed")
        print(f"Matching complete outcomes, proofs, work and saves: {calculated}")
    else:
        report = run(protocol, corpus)
        args.report.write_bytes(canonical(report) + b"\n")
        print(json.dumps({"digest": report["semantic_sha256"], "dictionary_gate": report["summary"]["dictionary_gate"],
                          "total": {arm: row["total"] for arm, row in report["summary"]["arms"].items()}}, sort_keys=True))
