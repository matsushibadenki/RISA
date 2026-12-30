"""Compare full and scoped candidate verification across learning checkpoints."""

from argparse import ArgumentParser
from collections import Counter
from dataclasses import asdict, replace
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from experiments.candidate_value_evaluation import (
    FROZEN_SHA256, MANIFEST, OPTIONS, adopt, audit, audit_partitions, compact, ingest_table_events,
    paired_lower, prepare_queries, queries, reaches, read_snapshot, save_snapshot, timed,
)
from experiments.candidate_value_workloads import build_workload, cases
from experiments.discovered_plan_evaluation import chain_proposals
from experiments.factorized_table import IncrementalFactorizedTable
from risa.core.state import RisaState
from risa.engine.persistence import SnapshotValidationCache
from risa.engine.runtime import train_events
from risa.evaluation.candidate_verification_reuse import CandidateVerificationReuse, verify_candidate_scope


INPUTS = Path(__file__).with_name("g3_candidate_checkpoint_reuse_manifest.json")
FROZEN = "14dfed234f98ce8f7a08ab2d399f5143792346a382a9112c2005ba9fe11e3422"
ARMS = ("full", "partial", "factorized", "off")


def digest(value):
    return sha256(compact(value)).hexdigest()


def frozen_inputs():
    files = INPUTS.read_bytes(), MANIFEST.read_bytes()
    if [sha256(data).hexdigest() for data in files] != [FROZEN, FROZEN_SHA256]:
        raise ValueError("the registered checkpoint and candidate-value inputs changed")
    study, base = map(json.loads, files)
    assert study["base_protocol_sha256"] == FROZEN_SHA256
    for family, seeds in study["seeds"].items():
        original = base["families"][family]
        assert not set(seeds) & set(original["development_seeds"] + original["final_seeds"])
    return study, base


def make_world(study, protocol, family, seed):
    world, actions, contracts, batches = build_workload(protocol, family, seed)
    original = batches[0][0]
    group = {}
    for scope in study["scopes"]:
        scoped_name = f"{world}_{scope}"

        def rename(event):
            if scope != "west" and event.episode_id == original.episode_id:
                return event
            return replace(event, **{key: getattr(event, key).replace(world, scoped_name, 1)
                                     for key in ("id", "actor", "target", "episode_id", "source")})

        initial = tuple(map(rename, batches[0] + batches[1]))
        appended = tuple(map(rename, batches[2]))
        corrected = replace(original, source=f"{world}_calibration_v2",
                            observed_states_before=[*original.observed_states_before, "calibration_reviewed"])
        reissued = replace(corrected, id=f"{corrected.id}_reissued")
        panels = {name: cases(protocol, scoped_name, 0, contracts, name) for name in ("development", "final")}
        measurements = [cases(protocol, scoped_name, tick, contracts, "measurement", measurement=True)
                        for tick in range(len(study["stages"]))]
        audit_partitions((initial, appended), [(panels if tick == 0 else {}, panel)
                                               for tick, panel in enumerate(measurements)])
        key = digest(dict(panels={name: [(variant, asdict(case)) for variant, case in rows]
                                  for name, rows in panels.items()},
                          actions=actions, contracts=contracts, seed=seed, adoption=protocol["adoption"]))
        group[scope] = dict(initial=initial, appended=appended, panels=panels, measurements=measurements,
                            evaluation_key=key, shared=original.id, corrected=corrected, replacement=reissued)
    assert group["north"]["initial"][0] == group["south"]["initial"][0] == original
    assert group["west"]["initial"][0].id != original.id
    return group, actions, contracts


class ScopeRun:
    def __init__(self, arm):
        self.arm = arm
        self.records, self.revisions = {}, {}
        self.state = self._learner()
        self.table = IncrementalFactorizedTable() if arm == "factorized" else None
        self.save_validation = SnapshotValidationCache()

    def _learner(self):
        enabled = self.arm in {"full", "partial"}
        return RisaState(enable_candidate_discovery=enabled, enable_long_candidate_discovery=enabled,
                         enable_numeric_candidate_links=enabled)

    def update(self, scope, tick, inputs, *, project_event=None):
        new = inputs["initial"] if tick == 0 else inputs["appended"] if tick == 1 and scope == "west" else ()
        edited = (tick == 2 and scope != "west") or (tick == 3 and scope == "north")
        if edited:
            previous = inputs["shared"]
            event = inputs["corrected"] if tick == 2 else inputs["replacement"]
            self.records.pop(previous)
            self.revisions.pop(previous)
            self.records[event.id] = event
            self.revisions[event.id] = 2 if tick == 2 else 1
            self.state = self._learner()
            new = sorted(self.records.values(), key=lambda event: (event.timestamp, event.id))
        else:
            self.records.update((event.id, event) for event in new)
            self.revisions.update((event.id, 1) for event in new)
        if new:
            events = new if project_event is None else tuple(map(project_event, new))
            if self.table is not None:
                ingest_table_events(self.state, events)
            else:
                train_events(self.state, events, OPTIONS)
        if self.table is not None:
            view, _, _ = self.table.refresh(self.state, (event.id for event in new))
            view.enable_candidate_discovery = False
            return view
        return self.state


def verify(state, protocol, panels, actions, contracts, seed):
    ledger = {}
    decisions, proposed, calls, _ = adopt(state, protocol, panels, actions, contracts, seed, ledger,
                                          reuse_primitive_search=True)
    return dict(ledger=ledger, decisions=decisions, proposed=proposed, calls=calls)


def checkpoint(protocol, state, ledger, versions, requests, actions, contracts, enabled, validation_cache, directory, cost):
    reader = lambda _: state
    timed(cost, "query", queries, reader, requests, enabled, protocol["query_rounds_per_epoch"])
    observed = audit(reader, enabled, state, requests, actions, contracts, ledger)
    witnesses = sorted({key for proof in observed["proofs"] for key in proof["events"]})
    proof_versions = {key: versions[key] for key in witnesses}
    version_file = directory / "evidence-versions.json"
    timed(cost, "save", save_snapshot, state, ledger, directory, validation_cache=validation_cache)
    version_bytes = timed(cost, "save", compact, versions)
    timed(cost, "save", version_file.write_bytes, version_bytes)
    restored, restored_ledger = timed(cost, "cold_restore", read_snapshot, directory)
    restored_versions = timed(cost, "cold_restore", lambda: json.loads(version_file.read_bytes()))
    cold_reader = lambda _: restored
    timed(cost, "cold_query", queries, cold_reader, requests[:protocol["cold_queries"]], enabled, 1)
    assert observed == audit(cold_reader, enabled, restored, requests, actions, contracts, restored_ledger)
    assert restored_versions == versions and restored_ledger == ledger
    assert proof_versions == {key: restored_versions[key] for key in witnesses}
    native = directory / "state.json"
    native_bytes = native.read_bytes()
    audit_dir = directory / "audit"
    save_snapshot(restored, restored_ledger, audit_dir)
    assert native_bytes == (audit_dir / "state.json").read_bytes()
    assert compact(restored_versions) == version_bytes
    ledger_bytes = compact(ledger) if ledger else b""
    if ledger:
        assert ledger_bytes == (directory / "validation.json").read_bytes() == (audit_dir / "validation.json").read_bytes()
    return dict(quality=observed["counts"], outputs=digest(observed), proof_versions=digest(proof_versions),
                bytes=len(native_bytes) + len(ledger_bytes) + len(version_bytes),
                snapshot=[sha256(raw).hexdigest() for raw in (native_bytes, ledger_bytes, version_bytes)])


def run_arm(study, protocol, group, actions, contracts, seed, arm, directory):
    runs = {scope: ScopeRun(arm) for scope in study["scopes"]}
    reuse = CandidateVerificationReuse() if arm == "partial" else None
    enabled = arm in {"full", "partial"}
    output, elapsed, details = [], {}, {}
    prior_support = {}
    for tick, stage in enumerate(study["stages"]):
        rows = {}
        for scope, inputs in group.items():
            run = runs[scope]
            state = timed(elapsed, "learn_or_table", run.update, scope, tick, inputs)
            ledger, verification, hit = {}, {}, False
            if enabled:
                validator = partial(verify, protocol=protocol, panels=inputs["panels"], actions=actions,
                                    contracts=contracts, seed=seed)
                if reuse is None:
                    state, verification = timed(elapsed, "verification", verify_candidate_scope, state, validator)
                else:
                    state, verification, hit = timed(elapsed, "verification", reuse.verify, scope, state, run.revisions,
                                                       inputs["evaluation_key"], validator)
                support = Counter(frozenset(item.supporting_event_ids) for item in chain_proposals(state))
                if scope != "west" and tick == 2:
                    assert support == prior_support[scope] and any(inputs["shared"] in row for row in support)
                if scope == "north" and tick == 3:
                    updated = Counter()
                    old, new = inputs["shared"], inputs["replacement"].id
                    for ids, count in prior_support[scope].items():
                        updated[(ids - {old}) | {new} if old in ids else ids] += count
                    assert support == updated
                prior_support[scope] = support
                ledger = verification["ledger"]
            details.setdefault(stage, {})[scope] = dict(hit=hit, calls=0 if hit else verification.get("calls", 0))
            requests = prepare_queries(inputs["measurements"][tick], actions, contracts)
            with TemporaryDirectory(dir=directory) as scratch:
                result = checkpoint(protocol, state, ledger, run.revisions, requests, actions, contracts, enabled,
                                    run.save_validation, Path(scratch), elapsed)
            result["decisions"] = digest(verification.get("decisions", []))
            rows[scope] = result
        output.append(rows)
    return dict(stages=output, costs=elapsed, work=details)


def summarize(study, protocol, worlds):
    gate = protocol["gate"]
    output = {}
    for family in study["seeds"]:
        group = [world for world in worlds if world["family"] == family]
        arms = {}
        for arm in ARMS:
            costs, quality, work = Counter(), Counter(), Counter()
            for world in group:
                current = world["arms"][arm]
                costs.update({key: cost["cpu"] for key, cost in current["costs"].items()})
                work["hits"] += sum(item["hit"] for row in current["work"].values() for item in row.values())
                work["calls"] += sum(item["calls"] for row in current["work"].values() for item in row.values())
                for result in current["stages"][-1].values():
                    quality.update(result["quality"])
            arms[arm] = dict(costs=costs, total=sum(costs.values()), final=quality, work=work)
        comparison = {}
        for control in ("factorized", "off"):
            effects = []
            for world in group:
                scores = []
                for arm in ("partial", control):
                    counts = world["arms"][arm]["stages"][-1].values()
                    scores.append(sum(row["quality"]["solved"] for row in counts) /
                                  sum(row["quality"]["positives"] for row in counts))
                effects.append(scores[0] - scores[1])
            lower = paired_lower(effects, gate)
            saving = 1 - arms["partial"]["total"] / arms[control]["total"]
            quality = arms["partial"]["final"]
            comparison[control] = dict(saving=saving, lower=lower, passes=(
                saving >= gate["minimum_saving"] and lower > -gate["noninferiority_margin"]
                and reaches(quality, gate)
                and quality["false_accepts"] <= arms[control]["final"]["false_accepts"]
                and quality["joint_false_accepts"] <= gate["max_joint_false_accepts"]
            ))
        output[family] = dict(arms=arms, gate=comparison,
                              verification_saving=1 - arms["partial"]["costs"]["verification"] / arms["full"]["costs"]["verification"],
                              total_saving=1 - arms["partial"]["total"] / arms["full"]["total"])
    return output


def semantic_rows(worlds):
    return [(world["family"], world["seed"], {arm: item["stages"] for arm, item in world["arms"].items()}) for world in worlds]


def run(study, protocol):
    worlds = []
    for family, seeds in study["seeds"].items():
        for seed in seeds:
            group, actions, contracts = make_world(study, protocol, family, seed)
            offset = len(worlds) % len(ARMS)
            with TemporaryDirectory() as directory:
                arms = {arm: run_arm(study, protocol, group, actions, contracts, seed, arm, Path(directory))
                        for arm in ARMS[offset:] + ARMS[:offset]}
            assert arms["full"]["stages"] == arms["partial"]["stages"]
            assert [{scope for scope, detail in row.items() if detail["hit"]} for row in arms["partial"]["work"].values()] == [
                set(), {"north", "south"}, {"west"}, {"south", "west"}, {"north", "south", "west"},
            ]
            for arm in ARMS:
                assert all(not result["quality"].get("false_accepts", 0) and not result["quality"].get("invalid", 0)
                           for stage in arms[arm]["stages"] for result in stage.values())
            worlds.append(dict(family=family, seed=seed, arms=arms))
            print(f"Exact candidate checkpoint comparison for {family}/{seed}", flush=True)
    summary = summarize(study, protocol, worlds)
    return dict(frozen=FROZEN, worlds=worlds, semantic_sha256=digest(semantic_rows(worlds)), summary=summary,
                reuse_gate=all(row["verification_saving"] >= study["min_verification_cpu_saving"] for row in summary.values()))


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    study, protocol = frozen_inputs()
    if args.compare:
        first, second = (json.loads(path.read_bytes()) for path in (args.output, args.compare))
        rows = semantic_rows(first["worlds"])
        if (rows != semantic_rows(second["worlds"]) or any(
                item["frozen"] != FROZEN or item["semantic_sha256"] != digest(rows) for item in (first, second))):
            raise ValueError("candidate decisions, complete results, evidence or snapshots changed")
        print(first["semantic_sha256"])
    else:
        report = run(study, protocol)
        args.output.write_bytes(compact(report) + b"\n")
        print(report["reuse_gate"])
