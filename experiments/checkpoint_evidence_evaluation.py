"""Compare full restore, lazy Event materialization and record-level archive reads."""

from argparse import ArgumentParser
from collections import Counter
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from itertools import product
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from experiments.action_evidence_workloads import deliver, worlds
from experiments.multilingual_audit_evaluation import correct_effect
from experiments.multilingual_event_evaluation import Learner, canonical, digest, plan, timed
from risa.engine.persistence import SnapshotValidationCache, load_state, save_state
from risa.evaluation.action_evidence_versions import on_demand_action_evidence_versions
from risa.evaluation.checkpoint_evidence import (
    ArchivedEvidence, build_archive, evidence_bytes, restore_native_query, state_bytes,
)
from risa.evaluation.multilingual_events import Request


MANIFEST = Path(__file__).with_name("g3_checkpoint_evidence_manifest.json")
FROZEN = "42ccbcaefc6faf712dc08efe72ae4fc55b3f8bed065d182a6d47e367a35e95a9"
ARMS = ("full", "native_lazy", "archive_lazy")
FOLLOW_UP = ("full", "native_deferred", "cached_full", "cached_deferred")
FILES = ("state.json", "evidence.json")


def frozen_inputs():
    manifest = MANIFEST.read_bytes()
    if sha256(manifest).hexdigest() != FROZEN:
        raise ValueError("checkpoint evidence inputs changed")
    return json.loads(manifest)


@dataclass(frozen=True)
class Probe:
    request: Request
    expected: dict | None
    language: str = "en"


def probes(world, width, stage):
    for index, operation in enumerate(world.operations[:width]):
        live = (index, stage) not in {(0, "primary_conflict"), (1, "secondary_conflict")}
        energy = float(operation.minimum + 2)
        for states, available, legal in ((('ready',), energy, live), (('ready',), energy - 3, False), ((), energy, False)):
            request = Request(operation.action, "complete", operation.actor, operation.target, "owner", "alarm", states, available)
            yield Probe(request, operation.outcome(operation.action, available) if legal else None)


def evaluate(learner, probes, steps, costs, prefix):
    view = timed(costs, f"{prefix}_view", learner.view)
    outputs = timed(costs, f"{prefix}_planner", plan, learner, view, probes, [probe.request for probe in probes], steps)

    def check_versions():
        version_for, _ = on_demand_action_evidence_versions(view.structural_primitives, learner.proof)
        return {action: version_for(action) for action in dict.fromkeys(probe.request.action for probe in probes)}

    return outputs, timed(costs, f"{prefix}_proof_versions", check_versions)


def read_json(directory, name, costs, prefix):
    raw = timed(costs, f"{prefix}_read", (directory / name).read_bytes)
    return timed(costs, f"{prefix}_decode", json.loads, raw), len(raw)


def restore_query(directory, arm, costs, profile, identity, probes, steps):
    if arm == "archive_lazy":
        archive = timed(costs, "cold_archive_open", ZipFile, directory / "query-evidence.zip")
        with archive:
            reader = timed(costs, "cold_archive_index", ArchivedEvidence, archive, identity)
            state, evidence = timed(costs, "cold_archive_projection", reader.query)
            result = evaluate(Learner(False, state=state, evidence=evidence), probes, steps, costs, "cold")
            return result, state.events_by_id.loaded, reader.bytes_read
    evidence, read = read_json(directory, "evidence.json", costs, "cold_provenance")
    if arm in {"full", "cached_full"}:
        cold = timed(costs, "cold_state_load", partial(load_state, directory, profile=profile))
        bytes_read = read + (directory / "state.json").stat().st_size
        result = evaluate(Learner(False, state=cold, evidence=evidence), probes, steps, costs, "cold")
        return result, len(cold.events_by_id), bytes_read
    data, state_read = read_json(directory, "state.json", costs, "cold_state")
    project = partial(restore_native_query, defer_graph=arm != "native_lazy")
    state, evidence = timed(costs, "cold_projection", project, data, evidence)
    result = evaluate(Learner(False, state=state, evidence=evidence), probes, steps, costs, "cold")
    return result, state.events_by_id.loaded, read + state_read


def checkpoint(learner, arm, directory, costs, profile, cache, probes, steps, warm):
    timed(costs, "save_state", partial(save_state, learner.state, directory, profile=profile, validation_cache=cache))
    source = timed(costs, "save_provenance_encode", evidence_bytes, learner.evidence)
    timed(costs, "save_provenance_write", (directory / "evidence.json").write_bytes, source)
    identity = timed(costs, "save_archive_build", build_archive, directory) if arm == "archive_lazy" else None
    cold, events, bytes_read = restore_query(directory, arm, costs, profile, identity, probes, steps)
    assert cold == warm

    native = {name: (directory / name).read_bytes() for name in FILES}
    if arm == "archive_lazy":
        with ZipFile(directory / "query-evidence.zip") as archive:
            assert ArchivedEvidence(archive, identity).native_files() == native
        extra = (directory / "query-evidence.zip").stat().st_size
    else:
        extra = 0
    # The complete training-capable restore is the audit, outside the serving timing.
    if arm == "full":
        restored = Learner.restore(directory, False)
        assert state_bytes(restored.state.to_dict()) == native["state.json"]
        assert evidence_bytes(restored.evidence) == native["evidence.json"]
    return dict(snapshot={name: sha256(raw).hexdigest() for name, raw in native.items()},
                native_bytes=sum(map(len, native.values())), archive_bytes=extra,
                events_materialized=events, payload_read=bytes_read)


def run_world(protocol, world, width, ticks, directory, world_index, arms=ARMS):
    learner, stamp = Learner(False), 0
    common, rows = {}, []
    costs = {arm: {} for arm in arms}
    phases = {arm: {} for arm in arms}
    caches = {arm: SnapshotValidationCache() for arm in arms if arm.startswith("cached_")}
    for tick, stage in enumerate(protocol["schedules"]["frozen"]):
        stamp, _ = timed(common, "delivery", deliver, protocol, learner, world, tick, stage, stamp, common)
        items = tuple(probes(world, width, stage))
        warm = evaluate(learner, items, protocol["max_steps"], common, "warm")
        (answers, _), _ = warm
        correct = 0
        for item, answer in zip(items, answers, strict=True):
            if answer["status"] == "plan":
                assert correct_effect(item, answer), (world.inputs.id, stage, item, answer)
                correct += 1
        assert correct == sum(item.expected is not None for item in items)
        saved = {}
        if tick in ticks:
            offset = (world_index + tick) % len(arms)
            for arm in arms[offset:] + arms[:offset]:
                with TemporaryDirectory(prefix=f"{arm}-", dir=directory) as scratch:
                    saved[arm] = checkpoint(learner, arm, Path(scratch), costs[arm], phases[arm],
                                            caches.get(arm), items, protocol["max_steps"], warm)
            assert all(saved[arm]["snapshot"] == saved["full"]["snapshot"] for arm in arms)
        rows.append(dict(stage=stage, queries=len(items), correct=correct, complete=digest(warm), saves=saved))
    common = {name: cost for name, cost in common.items() if name not in {"training", "verification"}}
    return dict(id=world.inputs.id, width=width, save_ticks=ticks, fanout=world.fanout,
                rows=rows, common=common, costs=costs, phases=phases)


def summarize(evaluated, minimum, methods):
    arms = {}
    for arm in methods:
        totals, stages, phases, work = (Counter() for _ in range(4))
        by_cell = {}
        for world in evaluated:
            cell = by_cell.setdefault(f"{world['width']}/{len(world['save_ticks'])}", Counter())
            for name, clock in {**world["common"], **world["costs"][arm]}.items():
                totals.update(clock)
                stages[name] += clock["cpu"]
                cell["cpu"] += clock["cpu"]
            for name, clock in world["phases"][arm].items():
                phases[name] += clock["cpu"]
            for row in world["rows"]:
                if row["saves"]:
                    saved = row["saves"][arm]
                    work.update({key: value for key, value in saved.items() if key != "snapshot"})
        hits = sum(world["phases"][arm].get("new_hit", {}).get("calls", 0) for world in evaluated)
        arms[arm] = dict(total=totals, stages_cpu=stages, persistence_cpu=phases, work=work, cells=by_cell,
                         exact_save_validation_hits=hits)
    full = arms["full"]["total"]["cpu"]
    reductions = {arm: 1 - arms[arm]["total"]["cpu"] / full for arm in methods if arm != "full"}
    return dict(arms=arms, cpu_reduction=reductions, passes={arm: reduction >= minimum for arm, reduction in reductions.items()})


def semantic_rows(evaluated):
    return [(world["id"], world["width"], world["save_ticks"], world["fanout"], world["rows"]) for world in evaluated]


def run(protocol, arms):
    evaluated = []
    cells = tuple(product(protocol["queried_operations"], protocol["save_ticks"]))
    for index, world in enumerate(worlds(protocol)):
        width, ticks = cells[world.replicate]
        with TemporaryDirectory() as directory:
            evaluated.append(run_world(protocol, world, width, ticks, Path(directory), index, arms))
        print(f"Exact checkpoint comparison for {world.inputs.id}", flush=True)
    return dict(frozen=FROZEN, worlds=evaluated, semantic_sha256=digest(semantic_rows(evaluated)),
                summary=summarize(evaluated, protocol["min_aggregate_cpu_reduction"], arms))


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--compare", type=Path)
    parser.add_argument("--follow-up", action="store_true", help="isolate deferred graph restore and save validation reuse")
    args = parser.parse_args()
    protocol = frozen_inputs()
    if args.compare:
        first, second = (json.loads(path.read_bytes()) for path in (args.report, args.compare))
        rows = semantic_rows(first["worlds"])
        if ([int(row[0]) for row in rows] != protocol["world_ids"] or rows != semantic_rows(second["worlds"]) or any(
                report["frozen"] != FROZEN or report["semantic_sha256"] != digest(rows) for report in (first, second))):
            raise ValueError("query results, proof versions or saved contents changed")
        print(first["semantic_sha256"])
    else:
        report = run(protocol, FOLLOW_UP if args.follow_up else ARMS)
        args.report.write_bytes(canonical(report) + b"\n")
        print(json.dumps(report["summary"]["cpu_reduction"], sort_keys=True))
