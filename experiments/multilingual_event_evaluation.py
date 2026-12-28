"""Evaluate English Primitive transfer through controlled multilingual Events."""

from argparse import ArgumentParser
from collections import Counter
from dataclasses import asdict, replace
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter, process_time

from experiments.factorized_table import factorized_planner_view
from experiments.multilingual_event_workloads import delivery_schedule, make_world, probes
from risa.core.state import RisaState
from risa.engine.composer import compose_to_effect
from risa.engine.learner import refresh_primitive_adoption
from risa.engine.persistence import load_state, save_state
from risa.engine.primitive_validation import (
    _observation_key, publish_validation_observation, validate_primitive_observations,
)
from risa.engine.runtime import TrainingOptions, train_events
from risa.evaluation.multilingual_events import MultilingualEventAdapter, UnmappedText

MANIFEST = Path(__file__).with_name("g3_multilingual_event_manifest.json")
FROZEN_SHA256 = "4abdbd0597b4b9c0f2ec5d293116ede0857b79649a7476778abd083af7e16fba"
OPTIONS = TrainingOptions(enable_metabolism=False, enable_replay=False, enable_adaptation=False)
ADAPTER_STAGES = ("adapter_setup", "adapter_observation", "adapter_query", "cold_adapter_query")
FILES = ("state.json", "evidence.json")
EFFECT_FIELDS = ("added_states", "removed_states", "variable_deltas", "resulting_variables")


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return sha256(canonical(value)).hexdigest()


def timed(costs, stage, function, *args):
    cpu, wall = process_time(), perf_counter()
    value = function(*args)
    totals = costs.setdefault(stage, {"cpu": 0., "wall": 0.})
    totals["cpu"] += process_time() - cpu
    totals["wall"] += perf_counter() - wall
    return value


def action_scope(action, language, isolated):
    return f"{language.lower().replace('-', '_')}_{action}" if isolated else action


class Learner:
    def __init__(self, isolated, *, state=None, evidence=None):
        self.isolated = isolated
        self.state = RisaState(enable_candidate_discovery=False) if state is None else state
        self.evidence = {"training": {}, "validation": {}} if evidence is None else evidence

    def convert(self, adapter, delivery):
        language, observation = delivery.learning_language, delivery.observation
        reading = adapter.reading(observation)
        if not self.isolated and language != "en":
            return None
        action = action_scope(reading.request.action, language, self.isolated)
        return replace(reading, request=replace(reading.request, action=action))

    def consume(self, delivery, reading, timestamp, costs):
        if reading is None:
            return
        if delivery.minimum is not None:
            timed(costs, "training", self.train, delivery, reading, timestamp)
        else:
            timed(costs, "verification", self.verify, delivery, reading)

    def train(self, delivery, reading, timestamp):
        observation = delivery.observation
        event = reading.event(observation, timestamp=timestamp, minimum_energy=delivery.minimum)
        if event.id in self.evidence["training"]:
            raise ValueError("the fixed training stream must be append-only")
        train_events(self.state, [event], OPTIONS)
        self.record("training", event.id, observation, reading.request.action, delivery.learning_language)
        self.evidence["training"][event.id]["minimum_energy"] = delivery.minimum

    def record(self, kind, key, observation, action, language):
        self.evidence[kind][key] = dict(observation=json.loads(canonical(asdict(observation))),
                                        scope=action, learning_language=language)

    def verify(self, delivery, reading):
        observation = delivery.observation
        action = reading.request.action
        key = _observation_key(observation.source, observation.id)
        previous = self.evidence["validation"].get(key)
        if previous is not None and previous["scope"] != action:
            raise ValueError("an observation correction cannot move to a different action scope")
        revision = self.state.primitive_validation_observations.get(key, {}).get("revision", 0)
        publish_validation_observation(self.state, observation.source, observation.id, observation.revision,
                                       reading.validation_case())
        if observation.revision <= revision:
            return
        self.record("validation", key, observation, action, delivery.learning_language)
        records = [row["observation"] for row in self.evidence["validation"].values() if row["scope"] == action]
        if len({item["source"] for item in records}) < 2:
            return
        references = [(item["source"], item["id"], item["revision"]) for item in records]
        for primitive in self.state.structural_primitives.values():
            if primitive.input_conditions != {f"process:{action}"}:
                continue
            valid = validate_primitive_observations(self.state, primitive.id, references)
            if not valid and primitive.validation_observation_revisions:
                primitive.validation_observation_revisions.clear()
                refresh_primitive_adoption(primitive)

    def view(self):
        return factorized_planner_view(self.state, {
            key: row for key, row in self.state.structural_primitives.items()
            if row.adopted and row.validation_observation_revisions
        })

    def proof(self, primitive_id):
        rule = self.state.structural_primitives[primitive_id]
        observations = self.state.primitive_validation_observations
        assert all(observations[key]["revision"] == revision == self.evidence["validation"][key]["observation"]["revision"]
                   for key, revision in rule.validation_observation_revisions.items())
        return {
            "pins": rule.validation_observation_revisions,
            "support": {key: {"event": self.state.events_by_id[key].to_dict(), "source": self.evidence["training"][key]}
                        for key in sorted(rule.evidence_event_ids)},
            "validation": {key: {"case": observations[key], "source": self.evidence["validation"][key]}
                           for key in sorted(rule.validation_observation_revisions)},
        }

    def save(self, directory, *, validation_cache=None):
        save_state(self.state, directory, validation_cache=validation_cache)
        (directory / "evidence.json").write_bytes(canonical(self.evidence))

    @classmethod
    def restore(cls, directory, isolated):
        return cls(isolated, state=load_state(directory),
                   evidence=json.loads((directory / "evidence.json").read_bytes()))


def parse_requests(adapter, requests):
    parsed = []
    for query in requests:
        try:
            request = adapter.request(query.language, query.text)
        except UnmappedText:
            request = None
        parsed.append(request)
    return parsed


def plan(learner, view, requests, parsed, depth):
    proofs = {}
    results = []
    scans = Counter()
    for query, request in zip(requests, parsed, strict=True):
        if request is None:
            results.append(dict(status="unmapped", result=None, proof={}))
            continue
        diagnostics = {}
        output = compose_to_effect(
            view, action_scope(request.action, query.language, learner.isolated), request.goal,
            **request.planner_inputs(), max_steps=depth, enable_candidate_concepts=False,
            enable_role_induction=False, search_diagnostics=diagnostics,
        )
        proof = {}
        for primitive_id in output.primitive_ids:
            if primitive_id not in proofs:
                proofs[primitive_id] = learner.proof(primitive_id)
            proof[primitive_id] = proofs[primitive_id]
        results.append(dict(status="plan" if proof else "no_plan", result=output.to_dict(), proof=proof))
        scans.update(diagnostics)
        scans["planner_calls"] += 1
    return results, dict(scans)


def summarize(languages, requests, results):
    rows = {language: [] for language in languages}
    counts = {language: Counter(positives=0, negatives=0, correct=0, false_accepts=0, wrong=0,
                                valid_withheld=0, correct_rejections=0, unmapped=0) for language in languages}
    for query, row in zip(requests, results, strict=True):
        rows[query.language].append(row)
        counter = counts[query.language]
        accepted = row["status"] == "plan"
        counter["unmapped"] += row["status"] == "unmapped"
        if query.expected is None:
            counter["negatives"] += 1
            counter["false_accepts" if accepted else "correct_rejections"] += 1
        else:
            counter["positives"] += 1
            if not accepted:
                counter["valid_withheld"] += 1
            elif {key: row["result"][key] for key in EFFECT_FIELDS} == query.expected:
                counter["correct"] += 1
            else:
                counter["wrong"] += 1
    return counts, rows


def decisions(results):
    return [(row["status"], {key: row["result"][key] for key in EFFECT_FIELDS} if row["proof"] else None)
            for row in results]


def read_files(directory):
    return {name: (directory / name).read_bytes() for name in FILES}


def use_counts(learner, languages):
    used = Counter({language: 0 for language in languages})
    for records in learner.evidence.values():
        used.update(row["learning_language"] for row in records.values())
    return dict(used)


def query(learner, adapter, requests, depth, costs, *, cold=False):
    prefix = "cold_" if cold else ""
    parsed = timed(costs, f"{prefix}adapter_query", parse_requests, adapter, requests)
    view = timed(costs, f"{prefix}planner_view", learner.view)
    return timed(costs, f"{prefix}planner_query", plan, learner, view, requests, parsed, depth)


def make_adapter(arm):
    return MultilingualEventAdapter(translate_first=arm == "translate_first")


def run_arm(protocol, schedule, requests, world, arm, root):
    costs, audit, rows = {}, {}, []
    isolated = arm == "language_specific"
    languages = protocol["languages"]
    learner = timed(costs, "learner_setup", Learner, isolated)
    adapter = timed(costs, "adapter_setup", make_adapter, arm)
    depth = protocol["planner_max_steps"]
    offered = Counter({language: 0 for language in languages})
    stamp = 0
    for stage, deliveries in schedule:
        for delivery in deliveries:
            stamp += 1
            reading = timed(costs, "adapter_observation", learner.convert, adapter, delivery)
            if delivery.learning_language != "en":
                offered[delivery.learning_language] += 1
            learner.consume(delivery, reading, stamp, costs)
        results, scans = query(learner, adapter, requests, depth, costs)
        counts, by_language = summarize(languages, requests, results)
        if not isolated:
            assert all(by_language[language] == by_language["en"] for language in languages)
        verify_checkpoint(learner, world, stage, isolated, counts)

        directory = root / stage
        timed(costs, "save", learner.save, directory)
        cold = timed(costs, "cold_restore", Learner.restore, directory, isolated)
        cold_adapter = timed(costs, "adapter_setup", make_adapter, arm)
        assert (results, scans) == query(cold, cold_adapter, requests, depth, costs, cold=True)
        resave = root / f"{stage}_audit"
        timed(audit, "audit_resave", cold.save, resave)
        files = read_files(directory)
        assert files == read_files(resave)
        rows.append(dict(
            stage=stage, offered_target=dict(offered), used_observations=use_counts(learner, languages),
            counts=counts, planner=scans, complete_results={language: digest(value) for language, value in by_language.items()},
            canonical_decisions={language: digest(decisions(value)) for language, value in by_language.items()},
            snapshot={name: sha256(raw).hexdigest() for name, raw in files.items()},
            saved_bytes={name: len(raw) for name, raw in files.items()},
        ))
        learner, adapter = cold, cold_adapter
    assert stamp == protocol["max_observation_deliveries_per_world"]
    assert all(offered[lang] == protocol["max_distinct_target_observations_per_language"] for lang in languages[1:])
    return dict(rows=rows, costs=costs, audit_costs=audit)


def verify_checkpoint(learner, world, stage, isolated, counts):
    english_action = action_scope(world.family, "en", isolated)
    if stage == "correct_english_and_replay_stale":
        pins = [row.validation_observation_revisions for row in learner.state.structural_primitives.values()
                if row.input_conditions == {f"process:{english_action}"}]
        assert pins == [{}]
        assert counts["en"]["valid_withheld"] == counts["en"]["positives"]
        assert all(counts[lang]["valid_withheld"] == (0 if isolated else counts[lang]["positives"])
                   for lang in counts if lang != "en")
    if stage == "reconfirm_english":
        rows = [row for row in learner.view().structural_primitives.values()
                if row.input_conditions == {f"process:{english_action}"}]
        row, = rows
        assert sorted(row.validation_observation_revisions.values()) == [1, 3]
    if stage == "english_panel":
        assert use_counts(learner, counts)["en"] == 5
        assert len(learner.state.primitive_validation_observations) == 2
        assert all(record["observation"]["language"] == "en" for record in learner.evidence["validation"].values())


def run(protocol):
    worlds = []
    for family, seeds in protocol["families"].items():
        for seed in seeds:
            world = make_world(protocol, family, seed)
            schedule = delivery_schedule(protocol, world)
            requests = probes(protocol, world)
            names = protocol["arms"]
            offset = seed % len(names)
            with TemporaryDirectory() as temporary:
                arms = {name: run_arm(protocol, schedule, requests, world, name, Path(temporary) / name)
                        for name in names[offset:] + names[:offset]}
            assert arms["common_event"]["rows"] == arms["translate_first"]["rows"]
            specific, common = arms["language_specific"]["rows"], arms["common_event"]["rows"]
            for local, shared in zip(specific, common, strict=True):
                assert local["canonical_decisions"]["en"] == shared["canonical_decisions"]["en"]
                if local["stage"] in {"target_negative", "reconfirm_english"}:
                    assert local["canonical_decisions"] == shared["canonical_decisions"]
            worlds.append(dict(world=world.name, family=family, arms=arms))
    return {"manifest_sha256": FROZEN_SHA256, "semantic_sha256": digest(semantic_rows(worlds)),
            "worlds": worlds, "summary": summarize_run(protocol, worlds)}


def first_quality(rows, language, adoption):
    for row in rows:
        counts = row["counts"][language]
        if (counts["correct"] / counts["positives"] >= adoption["target_quality"]
                and counts["false_accepts"] <= adoption["max_false_accepts"] and counts["wrong"] == 0):
            return row["used_observations"][language]
    return None


def summarize_run(protocol, worlds):
    adoption = protocol["adoption"]
    observation_gate = True
    arms = {}
    for arm in protocol["arms"]:
        runs = [world["arms"][arm] for world in worlds]
        totals = {clock: sum(point[clock] for run in runs for point in run["costs"].values())
                  for clock in ("cpu", "wall")}
        totals["adapter_cpu"] = sum(run["costs"][stage]["cpu"] for run in runs for stage in ADAPTER_STAGES)
        totals["audit_resave_cpu"] = sum(run["audit_costs"]["audit_resave"]["cpu"] for run in runs)
        totals["false_accepts"] = sum(count["false_accepts"] for run in runs for row in run["rows"]
                                     for count in row["counts"].values())
        totals["wrong_accepted"] = sum(count["wrong"] for run in runs for row in run["rows"]
                                       for count in row["counts"].values())
        arms[arm] = totals
    common, translated = arms["common_event"], arms["translate_first"]
    adapter_ratio = common["adapter_cpu"] / translated["adapter_cpu"]
    cpu_ratio = common["cpu"] / translated["cpu"]
    cpu_gate = (adapter_ratio <= 1 - adoption["min_adapter_cpu_reduction_vs_translate_first"]
                and cpu_ratio <= adoption["max_total_cpu_ratio_vs_translate_first"])
    safety_gate = all(total["false_accepts"] <= adoption["max_false_accepts"] and not total["wrong_accepted"]
                      for total in arms.values())
    first = {}
    for world in worlds:
        first[world["world"]] = by_language = {}
        for language in protocol["languages"][1:]:
            by_language[language] = needed = {name: first_quality(arm["rows"], language, adoption)
                                              for name, arm in world["arms"].items()}
            final = world["arms"]["common_event"]["rows"][-1]["counts"][language]
            safety_gate &= final["correct"] == final["positives"]
            candidate, baseline = needed["common_event"], needed["language_specific"]
            observation_gate &= (candidate is not None and baseline is not None and baseline > 0
                                 and candidate <= baseline * (1 - adoption["min_target_observation_reduction_vs_language_specific"]))
    return dict(arms=arms, adapter_cpu_ratio=adapter_ratio, total_cpu_ratio=cpu_ratio, first_quality_observations=first,
                safety_gate=safety_gate, observation_gate=observation_gate, cpu_gate=cpu_gate,
                adoption_pass=safety_gate and observation_gate and cpu_gate)


def semantic_rows(worlds):
    return [(world["world"], {name: arm["rows"] for name, arm in world["arms"].items()}) for world in worlds]


def same_results(first, second):
    first_rows = semantic_rows(first["worlds"])
    return (bool(first_rows) and first["manifest_sha256"] == second["manifest_sha256"]
            and first_rows == semantic_rows(second["worlds"]))


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    raw = MANIFEST.read_bytes()
    if sha256(raw).hexdigest() != FROZEN_SHA256:
        raise ValueError("the frozen multilingual protocol changed")
    if args.compare:
        first, second = (json.loads(path.read_bytes()) for path in (args.report, args.compare))
        if not same_results(first, second):
            raise ValueError("complete results, proofs, planner work or saved bytes changed")
        print("Complete results, proofs, planner work and saved bytes agree across runs.")
        print(f"Semantic SHA-256: {digest(semantic_rows(first['worlds']))}")
    else:
        report = run(json.loads(raw))
        args.report.write_bytes(canonical(report) + b"\n")
        print(json.dumps({name: value for name, value in report["summary"].items()
                          if name != "first_quality_observations"}, sort_keys=True))
