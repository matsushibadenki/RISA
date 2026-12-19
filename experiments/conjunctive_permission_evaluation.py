"""Relearn a withdrawn permission rule from discriminating matched observations."""
import argparse
from dataclasses import replace
from functools import partial
import json
from pathlib import Path
import random
from time import process_time

from experiments.blind_permission_evaluation import fixture
from experiments.competing_signatures_evaluation import OPTIONS, measure
from experiments.conjunctive_permission import (
    ConjunctionOffer, choose_conjunction_lookahead, choose_conjunction_offer, relearn_conjunction,
)
from experiments.discovered_plan_evaluation import replay_valid
from experiments.permission_inference import transition_scope
from experiments.permission_recovery_evaluation import read_protocol, verify_disjoint
from experiments.plan_payback_evaluation import comparable_payload
from experiments.targeted_permission_evaluation import EvaluationArm, compare_phase, make_pair, reconcile, replay_archived
from risa.core.state import RisaState
from risa.engine.runtime import train_events

MANIFEST = Path(__file__).with_name("g3_conjunctive_permission_manifest.json")


def prepare_world(protocol, blind, base, family, scenario, seed, background):
    world, actions, truth, history, masks, references, test, origins = fixture(blind, base, family, seed, background)
    rng = random.Random(f"conjunction:{world}")
    taken = {label for group in masks.values() for label in group}
    fresh_labels = [label for label in (f"signal_{n}" for n in rng.sample(range(100000, 999999), 9))
                    if label not in taken]
    guard, *decoys = fresh_labels[:3]
    guards = {guard, *decoys}
    variant, disputed, affected = next(iter(references.values()))
    sibling, sibling_event, _ = next(value for value in references.values() if value[0] != variant)
    step = blind["required_from_step"]
    bound = protocol["recovered_step_energy_min"]
    truth[variant]["steps"][step]["energy_min"] = bound
    disputed = replace(disputed, numeric_preconditions={"energy": bound})
    history = [replace(event, numeric_preconditions=disputed.numeric_preconditions)
               if event.id in affected else event for event in history]
    scope = transition_scope(disputed)
    permission, lamp, shadow = masks[variant]
    sibling_permission, sibling_lamp, _ = masks[sibling]
    core = set(disputed.preconditions) - {lamp}
    sibling_core = set(sibling_event.preconditions) - {sibling_lamp}
    initial = []
    for index in range(protocol["minimum_pairs"]):
        initial.append(make_pair(
            disputed, core, guards | {shadow}, {permission}, {lamp}, world,
            f"initial_focus_{index}", len(history) + 2 * index + 1,
        ))
        initial.append(make_pair(
            sibling_event, sibling_core, set(), {sibling_permission}, {sibling_lamp}, world,
            f"initial_sibling_{index}", len(history) + 2 * index + 1,
        ))
    late = make_pair(
        disputed, core, {permission, shadow}, guards, {lamp}, world, "late", len(history) + 1,
    )
    menu, outcomes = [], {}
    order = protocol["offers"][scenario].copy()
    if scenario == "mixed":
        rng.shuffle(order)
    for index, spec in enumerate(order):
        left = guards if spec["probe"] == "all" else {sorted(guards)[spec["rank"]]}
        right = guards - left
        menu.append(ConjunctionOffer(index, frozenset(left | {permission}), frozenset(right | {permission}),
                                     spec["cost"]))
        yes, no = (left, right) if guard in left else (right, left)
        outcomes[index] = make_pair(
            disputed, core, {permission, shadow, lamp}, yes, no, world, f"offer_{index}",
            len(history) + 100 + 2 * index,
        )
    prefix, audited_panel = make_panels(truth, actions, test, variant, step, guard, decoys)
    verify_disjoint(history + [e for p in [*initial, late, *outcomes.values()] for e in (p.success, p.blocked)],
                    [(test, origins)])
    return (world, actions, truth, history, scope, guard, permission, variant, initial, late, menu, outcomes,
            prefix, audited_panel)


def make_panels(truth, actions, test, variant, step, guard, decoys):
    return make_guarded_panels(truth, actions, test, variant, step, (guard,), decoys)


def make_guarded_panels(truth, actions, test, variant, step, guards, decoys, *, distractor_target=None):
    before, after = [], []
    for v, case in test:
        if v != variant:
            before.append((v, case))
            after.append((v, case))
            continue
        with_guard = replace(case, id=f"{case.id}:guard",
                             query=dict(case.query, start_states=[*case.query["start_states"], *guards]))
        before.append((v, with_guard))
        after.append((v, with_guard))
        if case.control == "valid":
            prefix = truth[v]["steps"][:step]
            limit = truth[v]["steps"][step]["energy_min"]
            low = limit - 1 - sum(item["delta"] for item in prefix)
            balance = low
            for earlier in prefix:
                assert earlier["energy_min"] <= balance
                balance += earlier["delta"]
                assert 0 <= balance <= truth[v]["max_energy"]
            assert balance == limit - 1
            for guard in guards:
                omitted = [item for item in guards if item != guard]
                suffix = f":{guard}" if len(guards) > 1 else ""
                after.append((v, replace(case, control="missing_guard", id=f"{case.id}:missing_guard{suffix}",
                                         query=dict(case.query, start_states=[*case.query["start_states"], *omitted]))))
            wrong_guard_states = list(case.query["start_states"])
            if distractor_target is not None:
                wrong_guard_states.extend(guard for guard in guards if guard != distractor_target)
            wrong_guard_states.extend(sorted(decoys))
            for control, changes in (
                ("wrong_guard", dict(start_states=wrong_guard_states)),
                ("late_resource", dict(start_states=with_guard.query["start_states"],
                                       start_variables={"energy": low})),
                ("target_role", dict(start_states=with_guard.query["start_states"], target_roles=["visitor"])),
            ):
                after.append((v, replace(case, control=control, id=f"{case.id}:{control}",
                                         query=dict(case.query, **changes))))
    true_contracts = list(truth)
    focus = truth[variant]
    steps = [dict(item) for item in focus["steps"]]
    steps[step]["requires"] = [*steps[step]["requires"], *guards]
    true_contracts[variant] = dict(focus, steps=steps)
    for v, case in after:
        applicable = replay_valid(true_contracts[v], actions, case.query, actions) is not None
        assert applicable == (case.control == "valid")
    return before, (true_contracts, after)


def recovery_replay(history, attempts, batches, minimum, *, scope, limits):
    split = sum(batches[:2])
    base, archive, excluded = replay_archived(history, attempts[:split], batches[:2], minimum)
    decisions = base.copy()
    offset = split
    for index, count in enumerate(batches[2:]):
        offset += count
        if count or index == 0:
            decisions = dict(base)
            decisions[scope] = relearn_conjunction(history, attempts[:offset], scope, base[scope], **limits)
            _, excluded = reconcile(decisions, archive)
    assert offset == len(attempts)
    return decisions, archive, excluded


def run_policy(protocol, name, source, training_cpu, history, scope, initial, late, menu, outcomes,
               early_queries, incident_queries, *, forced_rounds=None):
    minimum = protocol["minimum_pairs"]
    limits = {k: protocol[k] for k in ("minimum_pairs", "maximum_width", "maximum_predicates")}
    limits["inclusion_minimal"] = protocol.get("inclusion_minimal", False)
    arms = {kind: EvaluationArm(history, source, minimum, selective=kind == "partial")
            for kind in ("partial", "full")}
    acquired, batches = [], []
    rows = [compare_phase("prior_rule", initial, arms, acquired, batches, early_queries, training_cpu, minimum)]
    assert arms["partial"].decisions[scope].status == "resolved"
    rows.append(compare_phase("withdrawn", late, arms, acquired, batches, incident_queries, training_cpu, minimum))
    base = arms["partial"].decisions.copy()
    assert base[scope].status == "conflict"
    sibling_scope, = base.keys() - {scope}
    replay = partial(recovery_replay, scope=scope, limits=limits)
    start = process_time()
    indexed = [event for event in history if transition_scope(event) == scope]
    current = relearn_conjunction(indexed, acquired, scope, base[scope], **limits)
    if forced_rounds is None:
        assert current.status == "ambiguous" and len(current.hypotheses) == protocol.get("guard_count", 3)
    else:
        assert current.status == "conflict" and not current.replacements
    decision_cpu = process_time() - start
    acquisition_cpu = 0.0
    bought = []
    remaining = menu.copy()
    budget = protocol["followup_budget"]
    for index in range(protocol["followup_rounds"]):
        start = process_time()
        if forced_rounds is not None:
            offer = next((item for item in remaining if item.id == forced_rounds.get(index)), None)
        elif current.status == "resolved":
            offer = None
        elif name == "lookahead":
            offer = choose_conjunction_lookahead(
                remaining, current.hypotheses, budget=budget,
                depth=min(protocol["lookahead_depth"], protocol["followup_rounds"] - index),
                max_offers=protocol["lookahead_max_offers"],
            )
        else:
            offer = choose_conjunction_offer(
                remaining, current.hypotheses, budget=budget, targeted=name == "targeted",
            )
        decision_cpu += process_time() - start
        start = process_time()
        fresh = []
        if offer is not None:
            fresh = [outcomes[offer.id]]
            assert offer.cost <= budget
            bought.append(dict(round=index, id=offer.id, cost=offer.cost))
            remaining.remove(offer)
            budget -= offer.cost
        acquisition_cpu += process_time() - start

        def update(arm, attempts):
            start = process_time()
            decisions = arm.decisions
            recompute = bool(fresh) or index == 0
            if recompute:
                decisions = base.copy()
                old = indexed if arm.inference is not None else history
                decisions[scope] = relearn_conjunction(old, attempts, scope, base[scope], **limits)
            return arm.apply_decisions(decisions, inference_cpu=process_time() - start, scopes=int(recompute))

        rows.append(compare_phase(
            f"recovery_{index + 1}", fresh, arms, acquired, batches, incident_queries,
            training_cpu + decision_cpu + acquisition_cpu, minimum, update=update, replay=replay,
        ))
        current = arms["partial"].decisions[scope]
        assert arms["partial"].decisions[sibling_scope] == base[sibling_scope]
    return dict(policy=name, observations=bought, observation_cost=sum(probe["cost"] for probe in bought),
                total_observation_cost=len(initial) * protocol["initial_pair_unit_cost"]
                + sum(probe["cost"] for probe in bought),
                decision_cpu=decision_cpu, acquisition_cpu=acquisition_cpu, stages=rows)


def run_world(protocol, blind, base, family, scenario, seed, background):
    (world, actions, truth, history, scope, guard, permission, variant, initial, late, menu,
     outcomes, prefix, (final_truth, test)) = prepare_world(protocol, blind, base, family, scenario, seed, background)
    earlier = partial(measure, contracts=truth, actions=actions, panel=prefix, enabled=False)
    later = partial(measure, contracts=final_truth, actions=actions, panel=test, enabled=False)
    start = process_time()
    source = train_events(RisaState(), history, OPTIONS)
    training_cpu = process_time() - start
    order = ("fixed", "targeted") if sum(world.encode()) % 2 else ("targeted", "fixed")
    policies = [run_policy(protocol, name, source, training_cpu, history, scope, initial, [late], menu, outcomes,
                           earlier, later) for name in order]
    policies.sort(key=lambda result: result["policy"])
    for policy in policies:
        stages = policy["stages"]
        prior, revoked, final = (stages[position]["metrics"]["partial"]["quality"] for position in (0, 1, -1))
        assert prior["solved"] > revoked["solved"]
        affected = next(d for d in stages[-1]["decisions"] if d["effects"] == sorted(scope[1]))
        if affected["status"] == "resolved":
            assert affected["hypotheses"] == (tuple(sorted((permission, guard))),)
        for stage in stages[1:]:
            quality = stage["metrics"]["partial"]["quality"]
            assert not (quality["false_accepts"] or quality["invalid_plans"] or quality["over_budget"])
        for (v, _), original, recovered in zip(test, revoked["results"], final["results"], strict=True):
            if v != variant:
                assert original == recovered
    controls = {}
    for _, case in test:
        controls[case.control] = controls.get(case.control, 0) + 1
    return dict(world=world, scenario=scenario, background=background, policies=policies, controls=controls)


def evaluate(protocol):
    blind = read_protocol(MANIFEST.with_name(protocol["blind_manifest"]), protocol["blind_sha256"])
    base = read_protocol(MANIFEST.with_name(blind["base_manifest"]), blind["base_sha256"])
    return [run_world(protocol, blind, base, family, scenario, seed, background)
            for family in base["families"] for scenario, seeds in protocol["seeds"].items()
            for seed, background in zip(seeds, protocol["background_events"], strict=True)]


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
                stages = policy["stages"]
                print(row["world"], row["scenario"], policy["policy"], policy["observation_cost"],
                      [stage["metrics"]["partial"]["quality"]["solved"] for stage in stages])
        args.output.write_text(json.dumps(report, sort_keys=True) + "\n")
