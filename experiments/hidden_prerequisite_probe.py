"""Compare a repeated observation with an intervention on a hidden prerequisite."""
import argparse
from dataclasses import replace
from functools import partial
import json
from pathlib import Path
import random

from experiments.competing_signatures_evaluation import OPTIONS, measure
from experiments.conjunctive_permission_evaluation import recovery_replay
from experiments.discovered_plan_evaluation import compare_roundtrip, replay_valid
from experiments.factorized_table import IncrementalFactorizedTable
from experiments.permission_inference import transition_scope
from experiments.permission_recovery_evaluation import read_protocol, verify_disjoint
from experiments.plan_payback_evaluation import comparable_payload
from experiments.targeted_permission_evaluation import make_pair
from experiments.wide_permission_evaluation import build_workload
from risa.core.state import RisaState
from risa.engine.runtime import train_events

MANIFEST = Path(__file__).with_name("g3_hidden_prerequisite_probe_manifest.json")


def probe_world(protocol, wide, blind, base, family, seed, position):
    case = dict(seed=seed, background=protocol["background_events"], width=protocol["width_before_intervention"],
                menu="low_price", truth={family: position})
    (world, actions, _, truth, _, queries, history, scope, variant, expected,
     initial, late, _, offers) = build_workload(wide, blind, base, family, case)
    phases = (initial, late, list(offers.values()))
    rng = random.Random(f"hidden:{world}")
    used = {state for phase in phases for pair in phase for event in (pair.success, pair.blocked)
            for state in event.observed_states_before}
    hidden = next(signal for value in rng.sample(range(100000, 999999), len(used) + 1)
                  if (signal := f"signal_{value}") not in used)

    def add_hidden(event):
        return replace(event, observed_states_before=sorted({*event.observed_states_before, hidden}))

    seeded = [[replace(pair, success=add_hidden(pair.success), blocked=add_hidden(pair.blocked))
               if transition_scope(pair.success) == scope else pair
               for pair in phase] for phase in phases]
    # Use a fresh entity pair under the same known transition and resource
    # contract. Repeated and intervention arms each pay for one matched pair.
    reference = seeded[0][0].success
    assert reference.action == scope[0]
    states = set(reference.observed_states_before)
    repeat_blocked = set(seeded[0][0].blocked.observed_states_before)
    repeated = make_pair(reference, set(), set(), states, repeat_blocked, world, "correlated_repeat",
                         len(history) + 200)
    intervention = make_pair(reference, set(), set(), states, states - {hidden}, world, "single_intervention",
                             len(history) + 202)

    measured_truth = list(truth)
    target = truth[variant]
    steps = [dict(step) for step in target["steps"]]
    step = blind["required_from_step"]
    steps[step]["requires"] = [*steps[step]["requires"], hidden]
    measured_truth[variant] = dict(target, steps=steps)
    panel = []
    for v, query in queries:
        if v != variant:
            panel.append((v, query))
            continue
        with_hidden = dict(query.query, start_states=[*query.query["start_states"], hidden])
        panel.append((v, replace(query, query=with_hidden)))
        if query.control == "valid":
            panel.append((v, replace(query, control="missing_hidden", id=f"{query.id}:missing_hidden")))
    evidence = [event for group in [*seeded, [repeated, intervention]] for matched in group
                for event in (matched.success, matched.blocked)]
    assert len({event.id for event in evidence}) == len(evidence)
    verify_disjoint(history + evidence, [(panel, [])])
    for v, query in panel:
        assert (replay_valid(measured_truth[v], actions, query.query, actions) is not None) == (query.control == "valid")

    limits = dict(minimum_pairs=wide["minimum_pairs"], maximum_width=protocol["maximum_width"],
                  maximum_predicates=wide["maximum_predicates"], inclusion_minimal=True)
    rows = []
    for name, followup in (("unconfirmed", []), ("repeat", [repeated]), ("intervention", [intervention])):
        blocks = [*seeded, followup]
        attempts = [pair for batch in blocks for pair in batch]
        decisions, archive, excluded = recovery_replay(
            history, attempts, [len(batch) for batch in blocks], limits["minimum_pairs"],
            scope=scope, limits=limits,
        )
        decision = decisions[scope]
        required = tuple(sorted((*expected, hidden))) if name == "intervention" else expected
        assert decision.status == "resolved" and decision.hypotheses == (required,)
        state = train_events(RisaState(), history, OPTIONS)
        state.events_by_id.update(archive)
        model, _, _ = IncrementalFactorizedTable().refresh(
            state, state.events_by_id, excluded_event_ids=excluded,
        )
        quality = compare_roundtrip(model, partial(
            measure, contracts=measured_truth, actions=actions, panel=panel, enabled=False,
        ))
        assert set(excluded).isdisjoint(eid for row in model.structural_primitives.values()
                                       for eid in row.evidence_event_ids)
        assert quality["false_accepts"] == (0 if name == "intervention" else 8)
        assert quality["solved"] == (24 if name == "intervention" else 16)
        assert not quality["over_budget"]
        rows.append(dict(mode=name, extra_pairs=len(followup), hypotheses=decision.hypotheses, quality=quality))
    return dict(world=world, variants=rows)


def evaluate(protocol):
    wide = read_protocol(MANIFEST.with_name(protocol["wide_manifest"]), protocol["wide_sha256"])
    previous = read_protocol(MANIFEST.with_name(wide["previous_manifest"]), wide["previous_sha256"])
    blind = read_protocol(MANIFEST.with_name(previous["blind_manifest"]), previous["blind_sha256"])
    base = read_protocol(MANIFEST.with_name(blind["base_manifest"]), blind["base_sha256"])
    return [probe_world(protocol, wide, blind, base, family, seed, position)
            for family in base["families"] for seed, position in zip(
                protocol["seeds"], protocol["guard_position"], strict=True,
            )]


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
        rows = evaluate(json.loads(MANIFEST.read_text()))
        for mode in ("unconfirmed", "repeat", "intervention"):
            variants = [v for row in rows for v in row["variants"] if v["mode"] == mode]
            print(mode, *(sum(v["quality"][key] for v in variants)
                          for key in ("solved", "false_accepts", "invalid_plans")))
        args.output.write_text(json.dumps(rows, sort_keys=True) + "\n")
