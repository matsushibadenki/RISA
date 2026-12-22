"""Compare selective rule-support invalidation with full factorized-table rebuilds."""
import argparse
from dataclasses import asdict, replace
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
import random
from tempfile import TemporaryDirectory
from time import process_time

from experiments.competing_signatures_evaluation import OPTIONS, measure
from experiments.discovered_plan_evaluation import compare_roundtrip
from experiments.factorized_table import IncrementalFactorizedTable
from experiments.offline_rehearsal_evaluation import build_world
from experiments.permission_inference import MatchedAttempts, infer_corrections, transition_scope
from experiments.permission_recovery_evaluation import read_protocol, verify_disjoint
from experiments.plan_payback_evaluation import comparable_payload
from experiments.scene_views_evaluation import render_panel, use_proxy
from risa.core.models import Event, StateVariableSpec
from risa.core.state import RisaState
from risa.engine.runtime import train_events

MANIFEST = Path(__file__).with_name("g3_blind_permission_manifest.json")


def fixture(protocol, base, family, seed, background):
    world, actions, original_truth, events, profiles, variants = build_world(protocol, base, family, seed)
    rng = random.Random(seed + 1)
    readings = iter(rng.sample(range(100000, 999999), 3 * len(profiles["external"])))
    masks = {v: tuple(f"signal_{next(readings)}" for _ in range(3)) for v in profiles["external"]}
    replacements = {f"{kind}_{v}": labels[i] for v, labels in masks.items()
                    for i, kind in enumerate(("token", "lamp"))}
    step = protocol["required_from_step"]
    use_proxy(original_truth, events, profiles["external"], step)
    def substitute(states):
        return [replacements.get(state, state) for state in states]

    truth = []
    for contract in original_truth:
        truth.append(dict(contract, start_states=substitute(contract["start_states"]),
                          steps=[dict(s, requires=substitute(s["requires"])) for s in contract["steps"]]))
    events = [replace(e, id=f"event_{rng.getrandbits(96):024x}", preconditions=substitute(e.preconditions),
                      observed_states_before=substitute(e.observed_states_before)) for e in events]
    size_start = len(events)
    # Separate actions also exercise untouched rows and shared witness sets.
    for i in range(background):
        suffix = i % 64
        events.append(Event(
            id=f"event_{rng.getrandbits(96):024x}", timestamp=size_start + i + 1,
            episode_id=f"background_{i}", actor=f"actor_{i}", target=f"target_{i}",
            action=f"background_{suffix}", preconditions=[f"input_{suffix}"],
            actor_roles=["operator"], target_roles=["device"], observed_effects=[f"output_{suffix}"],
        ))
    panel, origins = render_panel(protocol, base, original_truth, actions, variants, world, "measurement",
                                  protocol["measurement_repeats"], "lamp_off_on")
    test, test_origins = [], []
    for (variant, case), origin in zip(panel, origins):
        states = substitute(case.query["start_states"])
        shadows = [[], [masks[variant][2]]] if variant in masks else [[]]
        for shadow in shadows:
            test.append((variant, replace(case, id=case.id + (":shadow" if shadow else ""),
                                          query=dict(case.query, start_states=states + shadow))))
            test_origins.append(origin)
    references = {}
    for v, (_, lamp, _) in masks.items():
        disputed = [e for e in events if e.action == actions[step] and lamp in e.preconditions]
        references[transition_scope(disputed[0])] = (v, disputed[0], {e.id for e in disputed})
    return world, actions, truth, events, masks, references, test, test_origins


def acquire(scenario, batch, seed, references, masks, requested, start, pairs_per_batch):
    """Synthetic acquisition. The fixture alone uses the actual state names."""
    pairs = []
    for scope, (variant, reference, _) in references.items():
        if scope not in requested:
            continue
        permission, lamp, shadow = masks[variant]
        core = set(reference.preconditions) - {lamp}
        for repeat in range(pairs_per_batch):
            rng = random.Random(f"{seed}-{variant}-{batch}-{repeat}")
            episode = f"scene_{rng.getrandbits(96):024x}"
            shared = dict(episode_id=episode, actor=f"{episode}_actor", target=f"{episode}_target",
                          preconditions=[], source=f"matched:{episode}")
            yes = replace(
                reference, **shared, id=f"reading_{rng.getrandbits(96):024x}",
                timestamp=start + len(pairs) * 2 + 1,
                observed_states_before=sorted(core | {permission, shadow}),
            )
            off = core | {lamp}
            if scenario == "clear" or (scenario == "resolves" and batch > 0):
                off.add(shadow)
            elif scenario == "conflict" and batch > 0:
                off.update((permission, shadow))
            no = replace(
                reference, **shared, id=f"reading_{rng.getrandbits(96):024x}",
                timestamp=yes.timestamp + 1, observed_effects=[], consumed_states=[],
                state_group_updates={}, state_variable_deltas={}, transition_succeeded=False,
                observed_states_before=sorted(off),
            )
            energy = {"energy": rng.randint(10, 18)}
            pairs.append(MatchedAttempts(yes, no, energy, energy.copy()))
    return pairs


def sample_evidence(attempts, *, batch_sizes=None, metadata=None):
    """Persist matched observations and read them back for the planner audit."""
    def event_from_dict(raw):
        return Event(**dict(raw, state_variable_specs={name: StateVariableSpec(**spec)
                                                       for name, spec in raw["state_variable_specs"].items()}))

    with TemporaryDirectory() as root:
        path = Path(root) / "matched-observations.json"
        start = process_time()
        records = [asdict(pair) for pair in attempts]
        payload = records
        if batch_sizes is not None or metadata is not None:
            payload = dict(attempts=records, batch_sizes=batch_sizes)
            if metadata is not None:
                payload["metadata"] = metadata
        text = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        path.write_bytes(text)
        save_cpu = process_time() - start
        start = process_time()
        saved = json.loads(path.read_bytes())
        restored_metadata = None
        if batch_sizes is not None or metadata is not None:
            assert saved["batch_sizes"] == batch_sizes
            restored_metadata = saved.get("metadata")
            assert restored_metadata == metadata
            saved = saved["attempts"]
        restored = [MatchedAttempts(event_from_dict(raw["success"]), event_from_dict(raw["blocked"]),
                                    raw["success_variables"], raw["blocked_variables"]) for raw in saved]
        restore_cpu = process_time() - start
    assert restored == attempts
    ledger = dict(audit_sha256=sha256(text).hexdigest(), audit_bytes=len(text),
                  evidence_save_cpu=save_cpu, evidence_restore_cpu=restore_cpu)
    if metadata is not None:
        ledger["metadata"] = restored_metadata
    return ledger, restored


def run_world(protocol, base, family, scenario, seed, background):
    world, actions, truth, history, masks, references, test, origins = fixture(
        protocol, base, family, seed, background,
    )
    start = process_time()
    # Precedence is shared by both readouts. Correcting a prerequisite here
    # changes transition support, not the recorded order of actions.
    source = train_events(RisaState(), history, OPTIONS)
    initial_cpu = process_time() - start
    tracker = IncrementalFactorizedTable()
    run_queries = partial(measure, contracts=truth, actions=actions, panel=test, enabled=False)
    start = process_time()
    initial, _, _ = tracker.refresh(source, source.events_by_id)
    initial_table_cpu = process_time() - start
    verify_disjoint(history, [(test, origins)])
    baseline = compare_roundtrip(initial, run_queries)
    attempts, excluded, rows = [], set(), []
    requests = set(references)
    history_ids = tuple(e.id for e in history)
    full_view = initial
    cumulative_acquire = cumulative_inference = cumulative_apply = 0.0
    cumulative = dict.fromkeys(("partial", "full"), initial_cpu + initial_table_cpu)
    seen = {value for event in history for value in (event.id, event.episode_id, event.actor, event.target)}
    for batch in range(2):
        if not requests:
            break
        start = process_time()
        fresh = acquire(scenario, batch, seed, references, masks, requests,
                        len(history) + 2 * len(attempts), protocol["minimum_pairs"])
        acquisition_cpu = process_time() - start
        cumulative_acquire += acquisition_cpu
        for pair in fresh:
            ids = {pair.success.id, pair.blocked.id, pair.success.actor, pair.success.target, pair.success.episode_id}
            assert len(ids) == 5 and not seen.intersection(ids)
            seen.update(ids)
        attempts.extend(fresh)
        verify_disjoint(history + [event for pair in attempts for event in (pair.success, pair.blocked)],
                        [(test, origins)])
        start = process_time()
        decisions = infer_corrections(history, attempts, minimum_pairs=protocol["minimum_pairs"])
        inference_cpu = process_time() - start
        cumulative_inference += inference_cpu
        requests = {scope for scope in references
                    if scope not in decisions or decisions[scope].status != "resolved"}
        ledger, restored_attempts = sample_evidence(attempts)
        corrections, new_ids = [], []
        start = process_time()
        previous_exclusions = frozenset(excluded)
        for scope, decision in decisions.items():
            excluded.update(decision.excluded)
            corrections.append(dict(
                action=scope[0], effects=sorted(scope[1]), status=decision.status,
                hypotheses=decision.hypotheses, invalidated_ids=decision.excluded,
                matched_ids=decision.observations, replacement_ids=[event.id for event in decision.replacements],
            ))
            for event in decision.replacements:
                existing = source.events_by_id.get(event.id)
                if existing is None:
                    new_ids.append(event.id)
                    source.events_by_id[event.id] = event
                else:
                    assert existing == event
        application_cpu = process_time() - start
        cumulative_apply += application_cpu
        # Only the evaluator sees the held-out ground truth about names and IDs.
        for scope, decision in decisions.items():
            variant, _, expected = references[scope]
            assert set(decision.excluded) == expected
            if decision.status == "resolved":
                assert decision.hypotheses == (masks[variant][0],)
        changed = bool(new_ids or excluded != previous_exclusions)
        partial_build = partial(tracker.refresh, source, new_ids, excluded_event_ids=excluded)

        def audit_queries(model):
            old = (model.events_by_id[event_id] for event_id in history_ids)
            assert infer_corrections(old, restored_attempts, minimum_pairs=protocol["minimum_pairs"]) == decisions
            return run_queries(model)

        metrics = {}
        for arm in ("partial", "full"):
            start = process_time()
            if arm == "partial":
                view, visited, rebuilt = partial_build()
                assert not rebuilt
            elif changed:
                full_view, visited, _ = IncrementalFactorizedTable().refresh(
                    source, source.events_by_id, excluded_event_ids=excluded,
                )
                view = full_view
            else:
                view, visited = full_view, 0
            build_cpu = process_time() - start
            quality = compare_roundtrip(view, audit_queries)
            assert not (quality["false_accepts"] or quality["invalid_plans"] or quality["over_budget"])
            reachable = {event_id for row in view.structural_primitives.values()
                         for event_id in row.evidence_event_ids}
            assert not reachable.intersection(excluded) and not set(new_ids).difference(reachable)
            cumulative[arm] += (acquisition_cpu + inference_cpu + application_cpu + build_cpu
                                + ledger["evidence_save_cpu"] + ledger["evidence_restore_cpu"]
                                + sum(quality[k] for k in ("query_cpu", "save_cpu", "restore_cpu")))
            metrics[arm] = dict(visited=visited, build_cpu=build_cpu, total_cpu=cumulative[arm], quality=quality)
        assert comparable_payload(metrics["partial"]["quality"]) == comparable_payload(metrics["full"]["quality"])
        rows.append(dict(world=world, family=family, seed=seed, scenario=scenario, background=background,
                         batch=batch, observations=2 * len(attempts), correction=corrections,
                         acquisition_cpu=cumulative_acquire, inference_cpu=cumulative_inference,
                         application_cpu=cumulative_apply, ledger=ledger, metrics=metrics))
    return dict(baseline=baseline, stages=rows)


def evaluate(protocol):
    base = read_protocol(MANIFEST.with_name(protocol["base_manifest"]), protocol["base_sha256"])
    return [run_world(protocol, base, family, scenario, seed, background)
            for family in base["families"] for scenario, seeds in protocol["scenarios"].items()
            for seed, background in zip(seeds, protocol["background_events"], strict=True)]


def summarize(rows):
    for result in rows:
        stages = result["stages"]
        final = stages[-1]
        print(final["family"], final["scenario"], final["background"],
              "baseline", result["baseline"]["solved"], result["baseline"]["false_accepts"],
              "solved", [s["metrics"]["partial"]["quality"]["solved"] for s in stages],
              "observations", [s["observations"] for s in stages],
              "visited", [final["metrics"][a]["visited"] for a in ("partial", "full")],
              "total ms", [round(final["metrics"][a]["total_cpu"] * 1000, 2) for a in ("partial", "full")])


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
