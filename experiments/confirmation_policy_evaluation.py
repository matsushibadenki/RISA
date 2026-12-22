"""Compare confirmation policies for fixed authored and Event-derived rules."""
import argparse
from collections import Counter
from dataclasses import dataclass, replace
from functools import partial
import json
from pathlib import Path
import random
from time import process_time

from experiments.blind_permission_evaluation import sample_evidence
from experiments.competing_signatures_evaluation import OPTIONS, measure
from experiments.conjunctive_permission import relearn_conjunction
from experiments.discovered_plan_evaluation import compare_roundtrip, replay_valid
from experiments.factorized_table import IncrementalFactorizedTable
from experiments.permission_inference import Correction, transition_scope
from experiments.permission_recovery_evaluation import read_protocol, verify_disjoint
from experiments.plan_payback_evaluation import comparable_payload
from experiments.prerequisite_confirmation import (
    ConfirmationOffer, choose_confirmation, classify_confirmation, outstanding_conditions,
)
from experiments.targeted_permission_evaluation import make_pair, reconcile, replay_archived
from experiments.wide_permission_evaluation import build_workload
from risa.core.state import RisaState
from risa.engine.runtime import train_events

MANIFEST = Path(__file__).with_name("g3_confirmation_policy_manifest.json")
POLICIES = ("none", "reserved", "automatic")
SOURCES = ("authored", "learned")


@dataclass(frozen=True)
class Workload:
    world: str
    actions: list
    history: list
    scope: tuple
    nominal_slots: dict
    core: frozenset
    discovery: list
    offers: tuple
    observations: dict
    truths: list
    panel: list
    audit_cases: dict
    affected_variant: int
    common_units: int


def confirmation_reading(reference, signal, world, tag, timestamp, *, required):
    reading = set(reference.observed_states_before) | {signal}
    pair = make_pair(reference, set(), set(), reading, reading - {signal}, world, tag, timestamp)
    if required:
        return pair
    return replace(pair, blocked=replace(
        pair.success, id=pair.blocked.id, timestamp=pair.blocked.timestamp,
        observed_states_before=pair.blocked.observed_states_before,
    ))


def build_world(protocol, wide, blind, base, family, case):
    condition, seed = case["condition"], case["seed"]
    config = dict(seed=seed, background=0, width=3, menu="low_price",
                  truth={family: case["guard_position"]})
    (world, actions, _, truth, _, queries, history, scope, variant, expected,
     initial, late, menu, outcomes) = build_workload(wide, blind, base, family, config)
    reference = initial[0].success
    assert transition_scope(reference) == scope
    core = frozenset(truth[variant]["steps"][blind["required_from_step"]]["requires"]) - set(expected)
    permission, = set(reference.observed_states_before) - set(initial[0].blocked.observed_states_before)
    fixed = menu[0].left & menu[0].right
    anchor, = fixed - {permission}
    guard, = set(expected) - fixed

    rng = random.Random(f"confirm:{world}")
    original = [initial, late, list(outcomes.values())]
    observed_labels = {s for part in original for pair in part for event in (pair.success, pair.blocked)
                       for s in event.observed_states_before}
    samples = rng.sample(range(100000, 999999), len(observed_labels) + 2)
    suspect, distractor = [f"signal_{n}" for n in samples if f"signal_{n}" not in observed_labels][:2]
    observable = condition != "unobservable"
    sources = (ConfirmationOffer("distractor", distractor, True, protocol["pair_unit_cost"]),
               ConfirmationOffer("suspect", suspect, observable, protocol["pair_unit_cost"]))
    if case["reservation"] == "suspect":
        sources = sources[::-1]

    def annotate(event, states):
        return replace(event, observed_states_before=sorted(set(event.observed_states_before) | states))

    discovery = []
    common = {suspect} if observable else set()
    for phase, pairs in enumerate(original):
        discovery.append([
            replace(pair, success=annotate(pair.success, common if phase == i == 0 else common | {distractor}),
                    blocked=annotate(pair.blocked, common | {distractor}))
            if transition_scope(pair.success) == scope else pair for i, pair in enumerate(pairs)
        ])
    reference, blocked = discovery[0][0].success, discovery[0][0].blocked
    observations = {}
    since = len(history) + 250
    for i, offer in enumerate(sources):
        if offer.observable:
            observations[offer.name] = confirmation_reading(
                reference, offer.signal, world, offer.name, since + 2 * i,
                required=offer.name == "suspect" and condition == "required",
            )
    for i in range(protocol["followup_budget"]):
        tag = f"repeat_{i}"
        observations[tag] = make_pair(
            reference, set(), set(), set(reference.observed_states_before), set(blocked.observed_states_before),
            world, tag, since + 20 + 2 * i,
        )
    truths, panel, audit_cases = make_panel(truth, actions, queries, variant, blind["required_from_step"],
                                           suspect, condition)
    all_pairs = [pair for part in discovery for pair in part] + list(observations.values())
    evidence = [event for pair in all_pairs for event in (pair.success, pair.blocked)]
    assert len({e.id for e in evidence}) == len(evidence)
    verify_disjoint(history + evidence, [(panel, [])])
    return Workload(world, actions, history, scope, {"permission": permission, "anchor": anchor,
                    "configured_guard": guard}, core, discovery, sources, observations, truths, panel,
                    audit_cases, variant,
                    len(initial) * protocol["pair_unit_cost"] + sum(offer.cost for offer in menu))


def make_panel(truth, actions, queries, variant, step, suspect, condition):
    truths = list(truth)
    if condition != "irrelevant":
        rules = [dict(item) for item in truth[variant]["steps"]]
        rules[step]["requires"] = [*rules[step]["requires"], suspect]
        truths[variant] = dict(truth[variant], steps=rules)
    panel, audits = [], {}
    for v, query in queries:
        if v != variant:
            panel.append((v, query))
            continue
        full = dict(query.query, start_states=[*query.query["start_states"], suspect])
        present = replace(query, query=full)
        panel.append((v, query if condition == "unobservable" else present))
        if condition == "unobservable":
            audits[query.id] = present
        if query.control == "valid":
            missing = replace(query, id=f"{query.id}:suspect_absent",
                              control="valid" if condition == "irrelevant" else "missing_suspect")
            panel.append((v, missing))
            if condition == "unobservable":
                assert panel[-2][1].query == missing.query
    for v, query in panel:
        audit = audits.get(query.id, query)
        valid = replay_valid(truths[v], actions, audit.query, actions) is not None
        assert valid == (query.control == "valid")
    return truths, panel, audits


def focus_successes(scene, pairs):
    return [pair.success for pair in pairs if pair.comparable() and transition_scope(pair.success) == scene.scope]


def acquire(scene, discovery, policy, budget, unit):
    outstanding = outstanding_conditions(scene.offers, focus_successes(scene, discovery))
    named = []
    if policy == "reserved":
        reservation = next((offer for offer in scene.offers if offer.observable and offer.cost <= budget), None)
        if reservation is not None:
            named.append((reservation.name, reservation.cost))
            budget -= reservation.cost
    if policy == "automatic":
        remaining = list(scene.offers)
        while (offer := choose_confirmation(remaining, outstanding, budget)) is not None:
            named.append((offer.name, offer.cost))
            remaining.remove(offer)
            budget -= offer.cost
            pair = scene.observations[offer.name]
            if classify_confirmation(offer, pair, scene.scope) != "inconclusive":
                outstanding.discard(offer.name)
    else:
        named.extend((f"repeat_{i}", unit) for i in range(budget // unit))
    return named, [scene.observations[name] for name, _ in named]


def derive_rule(scene, history, discovery, purchased, names, source, policy, authored, limits):
    prefix = sum(len(part) for part in scene.discovery[:2])
    base, archive, _ = replay_archived(history, discovery[:prefix],
                                       [len(part) for part in scene.discovery[:2]], limits["minimum_pairs"])
    withdrawn = base[scene.scope]
    assert withdrawn.status == "conflict"
    outstanding = outstanding_conditions(scene.offers, focus_successes(scene, discovery))
    catalogue = {offer.name: offer for offer in scene.offers}
    matched = list(discovery)
    outcomes = {}
    for name, pair in zip(names, purchased, strict=True):
        if name not in catalogue:
            if pair.comparable():
                matched.append(pair)
            continue
        outcome = classify_confirmation(catalogue[name], pair, scene.scope)
        outcomes[name] = outcome
        if outcome != "inconclusive":
            outstanding.discard(name)
        if outcome == "required":
            matched.append(pair)
    blocked = policy != "none" and (bool(outstanding) or (source == "authored" and "required" in outcomes.values()))
    # Store confirmation references even if a frozen rule is withheld.
    evidence = tuple(sorted(event.id for pair in purchased for event in (pair.success, pair.blocked)))
    if blocked:
        decision = Correction("withheld", excluded=withdrawn.excluded, observations=evidence)
    elif source == "authored":
        nominal = tuple(sorted(scene.nominal_slots[name] for name in authored["conjuncts"]))
        required = sorted(scene.core | set(nominal))
        supports = tuple(replace(event, id=f"authored:{authored['id']}:{event.id}",
                                 source=f"authored:{authored['id']}:{event.source}", preconditions=required)
                         for event in focus_successes(scene, matched)
                         if set(required) <= set(event.observed_states_before))
        decision = Correction("resolved" if supports else "insufficient", (nominal,),
                              withdrawn.excluded, supports, evidence)
    else:
        decision = relearn_conjunction(history, matched, scene.scope, withdrawn, **limits)
        decision = replace(decision, observations=tuple(sorted(set(decision.observations) | set(evidence))))
    base[scene.scope] = decision
    _, excluded = reconcile(base, archive)
    return decision, archive, excluded, outcomes, sorted(outstanding)


def evaluate_arm(protocol, wide, scene, state, initial_cpu, source, policy):
    discovery = [pair for part in scene.discovery for pair in part]
    unit = protocol["pair_unit_cost"]
    limits = dict(minimum_pairs=wide["minimum_pairs"], maximum_width=wide["maximum_width"],
                  maximum_predicates=wide["maximum_predicates"], inclusion_minimal=True)
    start = process_time()
    orders, purchased = acquire(scene, discovery, policy, protocol["followup_budget"], unit)
    observation_cpu = process_time() - start
    names = [name for name, _ in orders]
    order_cost = sum(cost for _, cost in orders)
    assert order_cost <= protocol["followup_budget"]
    start = process_time()
    args = (names, source, policy, protocol["authored_rule"], limits)
    decision, archive, excluded, outcomes, outstanding = derive_rule(
        scene, scene.history, discovery, purchased, *args,
    )
    source_state = RisaState(graph=state.graph, state_variable_specs=state.state_variable_specs,
                             exclusive_state_groups=state.exclusive_state_groups,
                             events_by_id={**state.events_by_id, **archive})
    model, _, _ = IncrementalFactorizedTable().refresh(
        source_state, source_state.events_by_id, excluded_event_ids=excluded,
    )
    fit_cpu = process_time() - start
    ledger, restored = sample_evidence([*discovery, *purchased], batch_sizes=[
        *(len(part) for part in scene.discovery), len(purchased),
    ], metadata=dict(source=source, policy=policy, receipts=[list(order) for order in orders]))
    receipt = ledger["metadata"]
    restored_args = ([name for name, _ in receipt["receipts"]], receipt["source"], receipt["policy"],
                     protocol["authored_rule"], limits)

    def audit(snapshot):
        old = [snapshot.events_by_id[event.id] for event in scene.history]
        before, after = restored[:len(discovery)], restored[len(discovery):]
        assert derive_rule(scene, old, before, after, *restored_args) == (
            decision, archive, excluded, outcomes, outstanding,
        )
        supports = {eid for row in snapshot.structural_primitives.values() for eid in row.evidence_event_ids}
        assert supports == snapshot.events_by_id.keys() - excluded
        assert all(snapshot.events_by_id[eid] == event for eid, event in archive.items())
        return measure(snapshot, scene.truths, scene.actions, scene.panel, enabled=False, audit_cases=scene.audit_cases)

    quality = compare_roundtrip(model, audit)
    assert quality["over_budget"] == 0
    assert all(query.control == "missing_suspect" for (_, query), flagged
               in zip(scene.panel, quality["false_flags"], strict=True) if flagged)
    total_cpu = (initial_cpu + observation_cpu + fit_cpu + ledger["evidence_save_cpu"] + ledger["evidence_restore_cpu"]
                 + sum(quality[k] for k in ("query_cpu", "save_cpu", "restore_cpu")))
    return dict(source=source, policy=policy, followup_units=order_cost,
                total_observation_units=scene.common_units + order_cost, acquired=orders,
                observation_cpu=observation_cpu, fit_cpu=fit_cpu, total_cpu=total_cpu,
                status=decision.status, hypotheses=decision.hypotheses, outcomes=outcomes,
                outstanding=outstanding, ledger=ledger, quality=quality)


def evaluate_world(protocol, wide, blind, base, family, case):
    scene = build_world(protocol, wide, blind, base, family, case)
    start = process_time()
    seed_state = train_events(RisaState(), scene.history, OPTIONS)
    training_cpu = process_time() - start
    matrix = [(source, policy) for source in SOURCES for policy in POLICIES]
    offset = sum(scene.world.encode()) % len(matrix)
    rows = [evaluate_arm(protocol, wide, scene, seed_state, training_cpu, source, policy)
            for source, policy in matrix[offset:] + matrix[:offset]]
    rows.sort(key=lambda row: (row["source"], row["policy"]))
    reference = rows[0]["quality"]["results"]
    for row in rows[1:]:
        assert all(a == b for (variant, _), a, b in zip(scene.panel, reference,
                   row["quality"]["results"], strict=True) if variant != scene.affected_variant)
    return dict(world=scene.world, condition=case["condition"], reservation=case["reservation"],
                controls=dict(Counter(query.control for _, query in scene.panel)), arms=rows)


def evaluate(protocol):
    probe = read_protocol(MANIFEST.with_name(protocol["probe_manifest"]), protocol["probe_sha256"])
    wide = read_protocol(MANIFEST.with_name(probe["wide_manifest"]), probe["wide_sha256"])
    previous = read_protocol(MANIFEST.with_name(wide["previous_manifest"]), wide["previous_sha256"])
    blind = read_protocol(MANIFEST.with_name(previous["blind_manifest"]), previous["blind_sha256"])
    base = read_protocol(MANIFEST.with_name(blind["base_manifest"]), blind["base_sha256"])
    return [evaluate_world(protocol, wide, blind, base, family, config)
            for family in base["families"] for config in protocol["worlds"]]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    if args.compare:
        a, b = (json.loads(path.read_text()) for path in (args.output, args.compare))
        if comparable_payload(a) != comparable_payload(b):
            raise SystemExit("non-timing results differ")
        print(len(a), "worlds match")
    else:
        results = evaluate(json.loads(MANIFEST.read_text()))
        for condition in ("required", "irrelevant", "unobservable"):
            for source in SOURCES:
                for policy in POLICIES:
                    rows = [row for world in results if world["condition"] == condition
                            for row in world["arms"] if row["source"] == source and row["policy"] == policy]
                    print(condition, source, policy, sum(r["followup_units"] for r in rows),
                          *(sum(r["quality"][k] for r in rows) for k in ("solved", "false_accepts", "invalid_plans")))
        args.output.write_text(json.dumps(results, sort_keys=True) + "\n")
