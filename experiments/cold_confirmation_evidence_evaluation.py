"""Compare full and selective cold confirmation proof checks on frozen worlds."""

from argparse import ArgumentParser
from collections import Counter
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from experiments.action_evidence_versions_evaluation import (
    FROZEN, frozen_inputs, initial_world, run_arm, semantic_rows, worlds,
)
from experiments.multilingual_event_evaluation import canonical, digest, timed


# One world from each previously frozen frequency/fanout cell.
WORLD_IDS = ("603", "722", "723", "957", "1133", "1772")
MISSING_FEED_TICKS = (2, 7)
ARMS = ("action_versions", "full_cold", "selective_cold")
MIN_COLD_SUPPORT_REDUCTION = 0.5


def assert_parity(tracks):
    for reference, full, selective in zip(*(tracks[arm]["rows"] for arm in ARMS), strict=True):
        expected = {key: value for key, value in reference.items() if key != "evidence_work"}
        for actual in (full, selective):
            assert {key: value for key, value in actual.items() if key != "evidence_work"} == expected
            assert actual["evidence_work"]["warm"] == reference["evidence_work"]["warm"]
        assert full["evidence_work"]["cold"] == reference["evidence_work"]["cold"]
        assert selective["evidence_work"]["cold"]["support_reads"] <= full["evidence_work"]["cold"]["support_reads"]


def summarize(evaluated):
    result = {}
    for arm in ARMS:
        total, cold, counts, fees, stages = (Counter() for _ in range(5))
        for world in evaluated:
            track = world["arms"][arm]
            for name, cost in track["costs"].items():
                stages[name] += cost["cpu"]
                if name in {"training", "verification"} or name.endswith(("priority_planner", "binding")):
                    continue  # These are already timed within delivery or dispatch.
                total.update(cost)
            for row in track["rows"]:
                cold.update(row["evidence_work"]["cold"])
                counts.update(row["counts"])
                fees.update(row["fees_microseconds"])
        result[arm] = dict(total=total, cold_work=cold, counts=counts,
                           save_cpu=stages["save"], restore_cpu=stages["cold_restore"],
                           cold_binding_cpu=stages["cold_binding"] + stages["cold_evidence_prepare"],
                           total_with_fees={fee: total["cpu"] + microseconds / 1_000_000 for fee, microseconds in fees.items()})
    full, selective = (result[arm]["cold_work"]["support_reads"] for arm in ARMS[1:])
    reduction = 1 - selective / full
    unsafe = sum(row["counts"]["false_accepts"] + row["counts"]["wrong_accepts"] for row in result.values())
    return dict(arms=result, support_read_reduction=reduction, unsafe=unsafe,
                gate=unsafe == 0 and reduction >= MIN_COLD_SUPPORT_REDUCTION)


def run():
    protocol, corpus = frozen_inputs()
    evaluated = []
    for world in worlds(protocol):
        if world.inputs.id not in WORLD_IDS:
            continue
        offset = len(evaluated) % len(ARMS)
        common_cost = {}
        initial = timed(common_cost, "initial", initial_world, protocol, world)
        with TemporaryDirectory() as directory:
            tracks = {arm: run_arm(protocol, corpus, world, arm, Path(directory) / arm, initial, common_cost["initial"],
                                   missing_feed_ticks=MISSING_FEED_TICKS)
                      for arm in ARMS[offset:] + ARMS[:offset]}
        assert_parity(tracks)
        evaluated.append(dict(id=world.inputs.id, frequency=world.frequency, fanout=world.fanout, arms=tracks))
        print(f"Exact cold replay for {world.inputs.id}", flush=True)
    assert tuple(world["id"] for world in evaluated) == WORLD_IDS
    return dict(inputs=list(FROZEN), missing_feed_ticks=MISSING_FEED_TICKS, worlds=evaluated,
                semantic_sha256=digest(semantic_rows(evaluated)), summary=summarize(evaluated))


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    if args.compare:
        first, second = (json.loads(path.read_bytes()) for path in (args.report, args.compare))
        rows = semantic_rows(first["worlds"])
        if (tuple(world for world, _ in rows) != WORLD_IDS or rows != semantic_rows(second["worlds"]) or any(
                report["inputs"] != list(FROZEN) or tuple(report["missing_feed_ticks"]) != MISSING_FEED_TICKS
                or report["semantic_sha256"] != digest(rows) for report in (first, second))):
            raise ValueError("cold evidence, complete results or persisted bytes changed")
        print(first["semantic_sha256"])
    else:
        report = run()
        args.report.write_bytes(canonical(report) + b"\n")
        print(json.dumps(report["summary"], sort_keys=True))
