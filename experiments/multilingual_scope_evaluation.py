"""Budget-matched scope comparison with newly generated English pivot inputs."""

from argparse import ArgumentParser
from collections import Counter
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from experiments.independent_alarm_translation import translate
from experiments.multilingual_audit_evaluation import check_versions, compare_world, evaluate_query, restore, save, semantic_rows
from experiments.multilingual_audit_workloads import _SLOT, evidence_deliveries
from experiments.multilingual_event_evaluation import Learner, canonical, digest, timed
from experiments.multilingual_scope_workloads import english_catalog, probe, worlds
from risa.evaluation.annotated_alarm_adapter import normalized, reviewed_additions
from risa.evaluation.scoped_alarm_adapter import ScopedAlarmAdapter

MANIFEST = Path(__file__).with_name("g3_multilingual_scope_manifest.json")
CORPUS = Path(__file__).with_name("g3_multilingual_scope_corpus.json")
CASES = Path(__file__).with_name("multilingual_scope_workloads.py")
FROZEN = ("d6f0ee7ed8f369338ba88896734210fc1d60254d0ca6f30285fd4ce3d9b23e0e",
          "adea42d5d59c49aa0127e3b0e7a79f426c7edb78cffa7ab2a44f7f1cf287932f",
          "a437385a1210ddd7f199709473eabbafae0e0b738eeaa3fca8f406df686c72a0")
ARMS = ("common_event", "translate_first", "human_annotation")
CHECKPOINT_FILES = ("state.json", "evidence.json", "lexicon.json", "pivot.json")


def frozen_inputs():
    data = [path.read_bytes() for path in (MANIFEST, CORPUS, CASES)]
    if tuple(sha256(part).hexdigest() for part in data) != FROZEN:
        raise ValueError("the frozen scope protocol, utterances or controls changed")
    return json.loads(data[0]), json.loads(data[1])


def review_annotations(corpus, ids):
    for identifier in ids:
        row = corpus[str(identifier)]
        if row["partition"] != "dev" or row["intent"] not in {"alarm_set", "alarm_remove"}:
            raise ValueError(f"invalid human annotation review row: {identifier}")
        for utterance in row["locales"].values():
            slots = _SLOT.findall(utterance["annot_utt"])
            if not slots or any(normalized(value) not in normalized(utterance["utt"]) for _, value in slots):
                raise ValueError(f"annotation span not in review row: {identifier}")


def review(protocol, corpus, arm):
    cost = {}
    if arm == "human_annotation":
        ids = protocol["oracle_review_ids"]
        timed(cost, "dictionary_review", review_annotations, corpus, ids)
        count, additions = len(ids), []
    else:
        languages = ["en"] if arm == "translate_first" else protocol["target_languages"]
        additions = timed(cost, "dictionary_review", reviewed_additions, protocol["dictionary_revisions"], corpus, languages)
        count = len(additions)
    if count != protocol["review_slots_per_arm"]:
        raise ValueError("all arms must use the same fixed review budget")
    return additions, cost, count


def save_with_inputs(learner, additions, translations, directory):
    save(learner, additions, directory)
    (directory / "pivot.json").write_bytes(canonical(translations))


def load_with_inputs(directory):
    learner, additions = restore(directory)
    return learner, additions, json.loads((directory / "pivot.json").read_bytes())


def files(directory):
    return {file: (directory / file).read_bytes() for file in CHECKPOINT_FILES}


def english_probes(corpus, world, probes, rows):
    return [replace(item, language="en", text=row["english"], context=english_catalog(corpus, world, item))
            for item, row in zip(probes, rows, strict=True)] if rows else []


def run_arm(protocol, corpus, world, probes, additions, translations, arm, root, *, hardened=True):
    costs, audit, outputs = {}, {}, []
    learner = timed(costs, "setup", Learner, False)
    stamp = 0
    for stage in protocol["checkpoints"]:
        recover = stage != "base"
        adapter = (timed(costs, "adapter_setup", make_adapter, additions, recover, hardened)
                   if arm != "human_annotation" else None)
        for delivery, reading in evidence_deliveries(protocol, world, stage):
            stamp += 1
            learner.consume(delivery, reading, stamp, costs)
        check_versions(learner, stage)
        english = timed(costs, "input_materialization", english_probes, corpus, world, probes, translations)
        complete = evaluate_query(learner, adapter, arm, probes, english, protocol["max_steps"], costs)
        directory = root / stage
        timed(costs, "save", save_with_inputs, learner, additions, translations, directory)
        cold, restored, cold_translations = timed(costs, "cold_restore", load_with_inputs, directory)
        assert restored == additions and cold_translations == translations
        cold_adapter = (timed(costs, "cold_adapter_setup", make_adapter, restored, recover, hardened)
                        if arm != "human_annotation" else None)
        cold_english = timed(costs, "cold_input_materialization", english_probes, corpus, world, probes, cold_translations)
        assert complete == evaluate_query(cold, cold_adapter, arm, probes, cold_english, protocol["max_steps"], costs, prefix="cold_")
        resave = root / f"{stage}_audit"
        timed(audit, "audit_resave", save_with_inputs, cold, restored, cold_translations, resave)
        contents = files(directory)
        assert contents == files(resave)
        outputs.append(dict(stage=stage, warm=complete, snapshot={name: sha256(data).hexdigest() for name, data in contents.items()},
                            bytes={name: len(data) for name, data in contents.items()}))
        learner = cold
    assert stamp == protocol["max_deliveries_per_world"]
    return outputs, costs, audit, {}


def make_adapter(additions, recover, hardened):
    return ScopedAlarmAdapter(additions, allow_disjoint_exclusion=recover, reject_extra_clause=hardened)


def summarize(protocol, worlds, reviews, translated_costs):
    arms = {}
    for arm in ARMS:
        groups = [world["arms"][arm] for world in worlds]
        counts = {stage: Counter() for stage in protocol["checkpoints"]}
        gains = regressions = 0
        for group in groups:
            stages = {row["stage"]: row for row in group["rows"]}
            for stage, row in stages.items():
                counts[stage].update(row["counts"])
            before, after = (set(stages[stage]["hits"]) for stage in ("base", "scoped"))
            gains += len(after - before)
            regressions += len(before - after)
        stages = {stage for group in groups for stage in group["costs"]}
        cost = {stage: {clock: sum(group["costs"].get(stage, {}).get(clock, 0.) for group in groups)
                        for clock in ("cpu", "wall")} for stage in sorted(stages)}
        cost.update(reviews[arm][1])
        if arm == "translate_first":
            cost.update(translated_costs)
        arms[arm] = dict(counts=counts, cost=cost, gains=gains, regressions=regressions, reviews=reviews[arm][2],
                         total={clock: sum(item[clock] for item in cost.values()) for clock in ("cpu", "wall")})
    test, gate = arms["common_event"], protocol["scope_gate"]
    passed = (test["gains"] >= gate["min_recovered"]
              and sum(row["false_accepts"] for row in test["counts"].values()) <= gate["max_false_accepts"]
              and sum(row["wrong_accepts"] for row in test["counts"].values()) <= gate["max_wrong_accepts"]
              and (test["regressions"] == 0 or not gate["require_no_regressions"]))
    return dict(arms=arms, scope_gate=passed)


def use_recorded_translations(report, sources):
    translated = report["translations"]
    if (report["protocol_sha256"] != list(FROZEN) or report["translation_sha256"] != digest(translated)
            or translated.keys() != sources.keys()
            or any(translated[language].keys() != texts for language, texts in sources.items())):
        raise ValueError("recorded English translations differ from the frozen source inputs")
    cost = report["summary"]["arms"]["translate_first"]["cost"]
    return translated, {phase: value for phase, value in cost.items() if phase.startswith("translation_")}, report["archive_bytes"]


def run(protocol, corpus, model_directory, *, previous=None, hardened=True):
    reviews = {arm: review(protocol, corpus, arm) for arm in ARMS}
    workload = [(world, [probe(corpus, world, case, language) for language in protocol["target_languages"]
                         for case in protocol["cases"]]) for world in worlds(protocol)]
    sources = {language: set() for language in protocol["target_languages"]}
    for _, probes in workload:
        for item in probes:
            sources[item.language].add(item.text)
    if previous is None:
        translated, translated_costs, archive_bytes = translate(protocol, sources, model_directory)
    else:
        translated, translated_costs, archive_bytes = use_recorded_translations(previous, sources)
    rows = []
    for world, probes in workload:
        inputs = [dict(source=item.text, language=item.language, english=translated[item.language][item.text],
                       model=protocol["models"][item.language]["sha256"]) for item in probes]
        offset = int(world.id) % len(ARMS)
        with TemporaryDirectory() as directory:
            result = {arm: run_arm(protocol, corpus, world, probes, reviews[arm][0],
                                   inputs if arm == "translate_first" else [], arm, Path(directory) / arm, hardened=hardened)
                      for arm in ARMS[offset:] + ARMS[:offset]}
        rows.append(dict(world=world.id, action=world.action, arms=compare_world(probes, result)))
    return dict(protocol_sha256=list(FROZEN), policy="extra_clause_guard" if hardened else "registered",
                worlds=rows, semantic_sha256=digest(semantic_rows(rows)),
                translations=translated, translation_sha256=digest(translated),
                source_counts={language: len(items) for language, items in sources.items()}, archive_bytes=archive_bytes,
                summary=summarize(protocol, rows, reviews, translated_costs))


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--models", type=Path)
    source.add_argument("--replay", type=Path, help="re-evaluate the immutable, independently generated English inputs")
    source.add_argument("--compare", type=Path)
    parser.add_argument("--registered-policy", action="store_true", help="use the policy before the extra-clause guard")
    args = parser.parse_args()
    protocol, corpus = frozen_inputs()
    if args.compare:
        first, second = [json.loads(path.read_bytes()) for path in (args.report, args.compare)]
        semantic = semantic_rows(first["worlds"])
        if (not semantic or semantic != semantic_rows(second["worlds"]) or first["translations"] != second["translations"]
                or first.get("policy", "registered") != second.get("policy", "registered")
                or any(result["protocol_sha256"] != list(FROZEN) or result["semantic_sha256"] != digest(semantic)
                       or result["translation_sha256"] != digest(first["translations"]) for result in (first, second))):
            raise ValueError("translated inputs, complete outcomes, proofs, work or saved bytes changed")
        print(f"Exact scope experiment parity: {first['semantic_sha256']}")
    else:
        recorded = json.loads(args.replay.read_bytes()) if args.replay else None
        report = run(protocol, corpus, args.models, previous=recorded, hardened=not args.registered_policy)
        args.report.write_bytes(canonical(report) + b"\n")
        print(json.dumps({"digest": report["semantic_sha256"], "translation_digest": report["translation_sha256"],
                          "scope_gate": report["summary"]["scope_gate"], "sources": report["source_counts"],
                          "total": {arm: row["total"] for arm, row in report["summary"]["arms"].items()}}, sort_keys=True))
