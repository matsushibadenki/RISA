"""Measure bounded acquisition lookahead for rules with three or four prerequisites."""
import argparse
from collections import Counter
from dataclasses import replace
from functools import partial
import json
from pathlib import Path
import random
from time import process_time

from experiments.blind_permission_evaluation import fixture
from experiments.competing_signatures_evaluation import OPTIONS, measure
from experiments.conjunctive_permission import ConjunctionOffer
from experiments.conjunctive_permission_evaluation import make_guarded_panels, run_policy
from experiments.permission_inference import transition_scope
from experiments.permission_recovery_evaluation import read_protocol, verify_disjoint
from experiments.plan_payback_evaluation import comparable_payload
from experiments.targeted_permission_evaluation import make_pair
from risa.core.state import RisaState
from risa.engine.runtime import train_events

MANIFEST = Path(__file__).with_name("g3_wide_permission_manifest.json")


def build_workload(protocol, blind, base, family, case):
    seed, background, width = (case[key] for key in ("seed", "background", "width"))
    world, actions, truth, history, masks, references, tests, origins = fixture(
        blind, base, family, seed, background,
    )
    rng = random.Random(f"wide:{world}")
    unavailable = {label for group in masks.values() for label in group}
    labels = [label for label in (f"signal_{n}" for n in rng.sample(range(100000, 999999), 20))
              if label not in unavailable]
    anchors = frozenset(labels[:width - 2])
    guards = tuple(sorted(labels[width - 2:width - 2 + protocol["guard_count"]]))
    guard = guards[case["truth"][family]]
    variant, old, disputed_ids = next(iter(references.values()))
    sibling, sibling_event, _ = next(item for item in references.values() if item[0] != variant)
    step = blind["required_from_step"]
    bound = protocol["recovered_step_energy_min"]
    truth[variant]["steps"][step]["energy_min"] = bound
    old = replace(old, numeric_preconditions={"energy": bound})
    history = [replace(event, numeric_preconditions=old.numeric_preconditions)
               if event.id in disputed_ids else event for event in history]
    scope = transition_scope(old)
    permission, lamp, shadow = masks[variant]
    sibling_permission, sibling_lamp, _ = masks[sibling]
    core = set(old.preconditions) - {lamp}
    sibling_core = set(sibling_event.preconditions) - {sibling_lamp}
    scene_start = len(history) + 1
    guard_set = frozenset(guards)
    initial, late, offers, outcomes = [], [], [], {}
    for index in range(protocol["minimum_pairs"]):
        initial.append(make_pair(old, core, anchors | guard_set | {shadow}, {permission}, {lamp},
                                 world, f"base_{index}", scene_start + 2 * index))
        initial.append(make_pair(sibling_event, sibling_core, set(), {sibling_permission}, {sibling_lamp},
                                 world, f"sibling_{index}", scene_start + 2 * index))
    for index, omitted in enumerate([*({anchor} for anchor in sorted(anchors)), guard_set]):
        # All comparisons preserve permission and the other relevant states.
        # The dated scenes arrive together after the singleton was adopted.
        late.append(make_pair(old, core, {permission, shadow}, anchors | guard_set,
                              ((anchors | guard_set) - omitted) | {lamp}, world,
                              f"late_{index}", scene_start + index))
    fixed = anchors | {permission}
    for index, spec in enumerate(protocol["menus"][case["menu"]]):
        left = frozenset(guards[i] for i in spec["left"])
        right = guard_set - left
        offers.append(ConjunctionOffer(index, fixed | left, fixed | right, spec["cost"]))
        yes, no = (left, right) if guard in left else (right, left)
        outcomes[index] = make_pair(old, core, fixed | {shadow, lamp}, yes, no, world,
                                    f"offer_{index}", scene_start + 100 + 2 * index)
    required = tuple(sorted(anchors | {guard}))
    early, (final_truth, panel) = make_guarded_panels(
        truth, actions, tests, variant, step, required, guard_set - {guard}, distractor_target=guard,
    )
    attempts = [*initial, *late, *outcomes.values()]
    evidence = [event for pair in attempts for event in (pair.success, pair.blocked)]
    assert len({event.id for event in evidence}) == len(evidence)
    verify_disjoint(history + evidence, [(tests, origins)])
    return (world, actions, truth, final_truth, early, panel, history, scope, variant,
            tuple(sorted((*required, permission))), initial, late, offers, outcomes)


def run_world(protocol, blind, base, family, case):
    (world, actions, truth, final_truth, early, panel, history, scope, variant, expected,
     initial, late, offers, outcomes) = build_workload(protocol, blind, base, family, case)
    early_queries = partial(measure, contracts=truth, actions=actions, panel=early, enabled=False)
    incident_queries = partial(measure, contracts=final_truth, actions=actions, panel=panel, enabled=False)
    start = process_time()
    source = train_events(RisaState(), history, OPTIONS)
    training_cpu = process_time() - start
    names = ["fixed", "targeted", "lookahead"]
    offset = sum(world.encode()) % len(names)
    args = (source, training_cpu, history, scope, initial, late, offers, outcomes, early_queries, incident_queries)
    rows = [run_policy(protocol, name, *args) for name in names[offset:] + names[:offset]]
    selected = next(row for row in rows if row["policy"] == "lookahead")
    forced = {observation["round"]: observation["id"] for observation in selected["observations"]}
    rows.append(run_policy(dict(protocol, maximum_width=2), "width_two", *args, forced_rounds=forced))
    rows.sort(key=lambda row: row["policy"])
    for row in rows:
        stages = row["stages"]
        withdrawn = stages[1]["metrics"]["partial"]["quality"]
        if row["policy"] == "width_two":
            assert row["observations"] == selected["observations"]
        for stage in stages[2:]:
            quality = stage["metrics"]["partial"]["quality"]
            assert not (quality["false_accepts"] or quality["invalid_plans"] or quality["over_budget"])
            decision = next(item for item in stage["decisions"] if item["effects"] == sorted(scope[1]))
            if row["policy"] == "width_two":
                assert decision["status"] == "conflict" and not decision["witness_ids"]
                assert quality["results"] == withdrawn["results"]
            elif decision["status"] == "resolved":
                assert decision["hypotheses"] == (expected,)
            for (v, _), previous, new in zip(panel, withdrawn["results"], quality["results"], strict=True):
                if v != variant:
                    assert previous == new
    return dict(world=world, case=case, family=family, policies=rows,
                controls=dict(Counter(item.control for _, item in panel)))


def evaluate(protocol):
    previous = read_protocol(MANIFEST.with_name(protocol["previous_manifest"]), protocol["previous_sha256"])
    blind = read_protocol(MANIFEST.with_name(previous["blind_manifest"]), previous["blind_sha256"])
    base = read_protocol(MANIFEST.with_name(blind["base_manifest"]), blind["base_sha256"])
    return [run_world(protocol, blind, base, family, case)
            for family in base["families"] for case in protocol["worlds"]]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    if args.compare:
        left, right = (json.loads(path.read_text()) for path in (args.output, args.compare))
        if comparable_payload(left) != comparable_payload(right):
            raise SystemExit("non-timing results differ")
        print(len(left), "worlds match")
    else:
        report = evaluate(json.loads(MANIFEST.read_text()))
        for row in report:
            for policy in row["policies"]:
                result = policy["stages"][-1]["metrics"]["partial"]["quality"]
                print(row["world"], row["case"]["menu"], row["case"]["width"], policy["policy"],
                      policy["observation_cost"], result["solved"], result["false_accepts"])
        args.output.write_text(json.dumps(report, sort_keys=True) + "\n")
