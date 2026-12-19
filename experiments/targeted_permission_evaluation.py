"""Compare acquisition policies and replay a delayed permission counterexample."""
import argparse
from dataclasses import replace
from functools import partial
import json
from pathlib import Path
import random
from time import process_time

from experiments.blind_permission_evaluation import fixture, sample_evidence
from experiments.competing_signatures_evaluation import OPTIONS, measure
from experiments.discovered_plan_evaluation import compare_roundtrip
from experiments.factorized_table import IncrementalFactorizedTable
from experiments.permission_acquisition import ObservationOffer, choose_observation
from experiments.permission_inference import IncrementalPermissionInference, MatchedAttempts, infer_corrections
from experiments.permission_recovery_evaluation import read_protocol, verify_disjoint
from experiments.plan_payback_evaluation import comparable_payload
from risa.core.state import RisaState
from risa.engine.runtime import train_events

MANIFEST = Path(__file__).with_name("g3_targeted_permission_manifest.json")


def make_pair(reference, core, fixed, success, blocked, seed, tag, timestamp):
    rng = random.Random(f"{seed}:{tag}")
    scene = f"scene_{rng.getrandbits(96):024x}"
    common = dict(actor=f"{scene}_actor", target=f"{scene}_target", episode_id=scene,
                  preconditions=[], source=f"matched:{scene}")
    yes = replace(reference, **common, id=f"{scene}_success", timestamp=timestamp,
                  observed_states_before=sorted(core | fixed | success))
    no = replace(reference, **common, id=f"{scene}_blocked", timestamp=timestamp + 1,
                 observed_states_before=sorted(core | fixed | blocked), transition_succeeded=False,
                 observed_effects=[], consumed_states=[], state_group_updates={}, state_variable_deltas={})
    resources = {"energy": rng.randint(10, 18)}
    return MatchedAttempts(yes, no, resources, resources.copy())


def acquisition_fixture(protocol, scenario, world, history_size, masks, references):
    """Materialize every possible offer and the late incident before selection."""
    outstanding, outcomes, initial = {}, {}, []
    rng = random.Random(world)
    existing = {name for group in masks.values() for name in group}

    def new_signal():
        while True:
            label = f"signal_{rng.randrange(100000, 999999)}"
            if label not in existing:
                existing.add(label)
                return label

    late_scope = next(iter(references))
    for scope, (variant, ref, _) in references.items():
        permission, lamp, shadow = masks[variant]
        names = frozenset((permission, shadow, new_signal()))
        guard = new_signal()
        core = set(ref.preconditions) - {lamp}
        fixed = {guard}
        for index in range(protocol["initial_pairs_per_signature"]):
            initial.append(make_pair(ref, core, fixed, names, {lamp}, world,
                                     f"{variant}:initial:{index}", history_size + 1 + 2 * len(initial)))
        if scope == late_scope:
            late = make_pair(ref, core, set(), {guard, permission}, {permission, lamp}, world,
                             f"{variant}:late", history_size + 1)
            affected_variant, late_guard = variant, guard
        order = list(protocol["offers"][scenario])
        if scenario == "mixed":
            rng.shuffle(order)
        ranked_names = sorted(names)
        offers = []
        for index, spec in enumerate(order):
            left = names if spec["probe"] == "all" else frozenset((ranked_names[spec["rank"]],))
            right = names - left
            success, blocked = (left, right) if permission in left else (right, left)
            offers.append(ObservationOffer(index, left, spec["cost"]))
            outcomes[scope, index] = make_pair(
                ref, core, fixed, success | {lamp}, blocked | {lamp}, world,
                f"{variant}:offer:{index}", history_size + 100 + 2 * index,
            )
        outstanding[scope] = offers
    return initial, outstanding, outcomes, late, late_scope, affected_variant, late_guard


def measurement_panels(test, affected_variant, guard):
    steady, incident = [], []
    for variant, case in test:
        if variant != affected_variant:
            steady.append((variant, case))
            incident.append((variant, case))
            continue
        present = replace(case, id=f"{case.id}:guard",
                          query=dict(case.query, start_states=[*case.query["start_states"], guard]))
        steady.append((variant, present))
        failed = replace(case, control="late_guard") if case.control == "valid" else case
        incident.extend(((variant, failed), (variant, present)))
    return steady, incident


def reconcile(decisions, archive):
    """Keep the original Events and every emitted repair. Exclude inactive support."""
    active = {event.id: event for result in decisions.values() for event in result.replacements}
    additions = []
    for event_id, event in active.items():
        if event_id not in archive:
            additions.append(event)
        elif archive[event_id] != event:
            raise ValueError("a prior repair cannot be rewritten under the same ID")
    archive.update((event.id, event) for event in additions)
    excluded = {event_id for result in decisions.values() for event_id in result.excluded}
    excluded.update(archive.keys() - active.keys())
    return additions, excluded


def replay_archived(history, pairs, batch_sizes, minimum):
    archive, decisions, excluded = {}, {}, set()
    offset = 0
    for count in batch_sizes:
        offset += count
        if count:
            decisions = infer_corrections(history, pairs[:offset], minimum_pairs=minimum)
            _, excluded = reconcile(decisions, archive)
    assert offset == len(pairs)
    return decisions, archive, excluded


class EvaluationArm:
    def __init__(self, history, seed_state, minimum, *, selective):
        self.history = history
        self.minimum = minimum
        start = process_time()
        self.inference = IncrementalPermissionInference(history, minimum_pairs=minimum) if selective else None
        self.source = RisaState(graph=seed_state.graph, state_variable_specs=seed_state.state_variable_specs,
                                exclusive_state_groups=seed_state.exclusive_state_groups,
                                events_by_id=dict(seed_state.events_by_id))
        self.archive, self.decisions, self.excluded = {}, {}, set()
        self.tracker = IncrementalFactorizedTable()
        self.view, _, _ = self.tracker.refresh(self.source, self.source.events_by_id)
        self.cpu = process_time() - start

    def ingest(self, fresh, acquired):
        start = process_time()
        scopes = 0
        if fresh and self.inference is None:
            self.decisions = infer_corrections(self.history, acquired, minimum_pairs=self.minimum)
            scopes = len(self.decisions)
        elif fresh:
            self.decisions, scopes = self.inference.ingest(fresh)
        inference_cpu = process_time() - start
        return self.apply_decisions(self.decisions, inference_cpu=inference_cpu, scopes=scopes)

    def apply_decisions(self, decisions, *, inference_cpu, scopes):
        self.decisions = decisions
        start = process_time()
        additions, excluded = reconcile(self.decisions, self.archive)
        changed = bool(additions or excluded != self.excluded)
        self.source.events_by_id.update((event.id, event) for event in additions)
        self.excluded = excluded
        visited = 0
        if changed:
            if self.inference is None:
                self.tracker = IncrementalFactorizedTable()
                report = self.tracker.refresh(self.source, self.source.events_by_id, excluded_event_ids=excluded)
            else:
                report = self.tracker.refresh(self.source, [e.id for e in additions], excluded_event_ids=excluded)
            self.view, visited, rebuilt = report
            assert rebuilt == (self.inference is None)
        update_cpu = process_time() - start
        self.cpu += inference_cpu + update_cpu
        return dict(scopes=scopes, visited=visited, inference_cpu=inference_cpu, update_cpu=update_cpu)


def compare_phase(phase, fresh, arms, acquired, batches, run_queries, common_cpu, minimum, *,
                  update=None, replay=replay_archived):
    acquired.extend(fresh)
    batches.append(len(fresh))
    ledger, restored = sample_evidence(acquired, batch_sizes=batches)
    metrics = {}
    ordered = tuple(arms.items())
    if len(batches) % 2 == 0:
        ordered = ordered[::-1]
    for name, arm in ordered:
        work = arm.ingest(fresh, acquired) if update is None else update(arm, acquired)

        def query_and_audit(model):
            old = [model.events_by_id[e.id] for e in arm.history]
            decisions, archive, excluded = replay(old, restored, batches, minimum)
            assert (decisions, archive, excluded) == (arm.decisions, arm.archive, arm.excluded)
            links = {eid for row in model.structural_primitives.values() for eid in row.evidence_event_ids}
            assert links == set(model.events_by_id) - excluded
            assert all(model.events_by_id[event_id] == event for event_id, event in archive.items())
            return run_queries(model)

        quality = compare_roundtrip(arm.view, query_and_audit)
        arm.cpu += sum(quality[k] for k in ("query_cpu", "save_cpu", "restore_cpu"))
        arm.cpu += ledger["evidence_save_cpu"] + ledger["evidence_restore_cpu"]
        metrics[name] = dict(work, quality=quality, total_cpu=arm.cpu + common_cpu)
    full, delta = arms["full"], arms["partial"]
    assert (delta.decisions, delta.archive, delta.excluded) == (full.decisions, full.archive, full.excluded)
    assert comparable_payload(metrics["partial"]["quality"]) == comparable_payload(metrics["full"]["quality"])
    decisions = [dict(action=scope[0], effects=sorted(scope[1]), status=decision.status,
                      hypotheses=decision.hypotheses, observations=decision.observations,
                      witness_ids=[e.id for e in decision.replacements])
                 for scope, decision in delta.decisions.items()]
    return dict(phase=phase, metrics=metrics, ledger=ledger, excluded_ids=sorted(delta.excluded),
                decisions=decisions, observed_attempts=2 * len(acquired))


def run_policy(protocol, policy, seed_state, history, init_cpu, menu, outcomes, initial, late, late_scope,
               steady_queries, incident_queries):
    minimum = protocol["initial_pairs_per_signature"]
    arms = {name: EvaluationArm(history, seed_state, minimum, selective=name == "partial")
            for name in ("partial", "full")}
    acquired, batches, readings, rows = [], [], [], []
    pending = {scope: offers.copy() for scope, offers in menu.items()}
    left = dict.fromkeys(pending, protocol["acquisition_budget_per_signature"])
    delta = arms["partial"]
    common_cpu = init_cpu
    acquisition_cpu = selection_cpu = 0.0
    rows.append(compare_phase("initial", initial, arms, acquired, batches, steady_queries, common_cpu, minimum))
    for round_number in range(1, protocol["acquisition_rounds"] + 1):
        fresh = []
        for scope in pending:
            decision = delta.decisions[scope]
            if decision.status == "resolved":
                continue
            start = process_time()
            offer = choose_observation(pending[scope], decision.hypotheses, budget=left[scope],
                                       targeted=policy == "targeted")
            selection_cpu += process_time() - start
            if offer is None:
                continue
            start = process_time()
            pending[scope].remove(offer)
            left[scope] -= offer.cost
            fresh.append(outcomes[scope, offer.id])
            readings.append(dict(effect=sorted(scope[1]), id=offer.id, cost=offer.cost))
            acquisition_cpu += process_time() - start
        rows.append(compare_phase(f"followup_{round_number}", fresh, arms, acquired, batches, steady_queries,
                                  common_cpu + selection_cpu + acquisition_cpu, minimum))
    acquisition_cost = sum(reading["cost"] for reading in readings)
    rows.append(compare_phase("before_notice", [], arms, acquired, batches, incident_queries,
                              common_cpu + selection_cpu + acquisition_cpu, minimum))
    old = delta.decisions.copy()
    prior_exclusions = delta.excluded.copy()
    # The incident is delivered after earlier acquisitions even though its
    # timestamp is within the initial window. It updates observations, not order.
    after = compare_phase("after_notice", [late], arms, acquired, batches, incident_queries,
                          common_cpu + selection_cpu + acquisition_cpu, minimum)
    expected_revoked = {event.id for event in old[late_scope].replacements}
    assert delta.excluded - prior_exclusions == expected_revoked
    assert delta.decisions[late_scope].status == "conflict"
    assert all(delta.decisions[scope] is result for scope, result in old.items() if scope != late_scope)
    assert after["metrics"]["partial"]["quality"]["false_accepts"] == 0
    rows.append(after)
    return dict(policy=policy, acquisition_cost=acquisition_cost, paid_pairs=len(readings),
                total_observation_cost=acquisition_cost + len(initial) * protocol["initial_pair_unit_cost"],
                selection_cpu=selection_cpu, acquisition_cpu=acquisition_cpu, acquisitions=readings,
                revoked_ids=sorted(expected_revoked), stages=rows)


def run_world(protocol, blind, base, family, scenario, seed, background):
    world, actions, truth, history, masks, references, test, origins = fixture(blind, base, family, seed, background)
    initial, menu, outcomes, late, late_scope, variant, guard = acquisition_fixture(
        protocol, scenario, world, len(history), masks, references,
    )
    # The candidate sees offer states and prices. Outcomes remain behind the
    # acquisition lookup, and threshold checks never read measurement results.
    all_attempts = [*initial, *outcomes.values(), late]
    assert len({e.id for pair in all_attempts for e in (pair.success, pair.blocked)}) == 2 * len(all_attempts)
    verify_disjoint(history + [event for pair in all_attempts for event in (pair.success, pair.blocked)],
                    [(test, origins)])
    steady, incident = measurement_panels(test, variant, guard)
    steady_queries = partial(measure, contracts=truth, actions=actions, panel=steady, enabled=False)
    incident_queries = partial(measure, contracts=truth, actions=actions, panel=incident, enabled=False)
    start = process_time()
    seed_state = train_events(RisaState(), history, OPTIONS)
    init_cpu = process_time() - start
    policies = ("fixed", "targeted") if sum(world.encode()) % 2 else ("targeted", "fixed")
    results = [run_policy(protocol, policy, seed_state, history, init_cpu, menu, outcomes, initial, late, late_scope,
                          steady_queries, incident_queries) for policy in policies]
    results.sort(key=lambda result: result["policy"])
    for result in results:
        before, after = (stage["metrics"]["partial"]["quality"] for stage in result["stages"][-2:])
        for (queried_variant, _), older, newer in zip(incident, before["results"], after["results"], strict=True):
            if queried_variant != variant:
                assert older == newer
    return dict(world=world, scenario=scenario, background=background, policies=results)


def evaluate(protocol):
    blind = read_protocol(MANIFEST.with_name(protocol["blind_manifest"]), protocol["blind_sha256"])
    base = read_protocol(MANIFEST.with_name(blind["base_manifest"]), blind["base_sha256"])
    return [run_world(protocol, blind, base, family, scenario, seed, background)
            for family in base["families"] for scenario, seeds in protocol["seeds"].items()
            for seed, background in zip(seeds, protocol["background_events"], strict=True)]


def summarize(rows):
    for row in rows:
        for policy in row["policies"]:
            paid, before, after = policy["stages"][-3:]
            counts = [tuple(s["metrics"]["partial"]["quality"][k] for k in ("solved", "false_accepts"))
                      for s in (paid, before, after)]
            print(row["world"], row["scenario"], row["background"], policy["policy"],
                  policy["paid_pairs"], policy["acquisition_cost"], counts, len(policy["revoked_ids"]))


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
        summarize(report)
        args.output.write_text(json.dumps(report, sort_keys=True) + "\n")
