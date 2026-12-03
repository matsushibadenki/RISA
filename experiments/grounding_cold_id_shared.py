"""Frozen cold-ID workloads with shared supports and competing witness/lookup budgets."""
import argparse
from collections import Counter
from contextlib import nullcontext
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import random
from tempfile import TemporaryDirectory
from unittest.mock import patch

from experiments.grounding_frequency_evaluation import OPTIONS
from experiments.grounding_payback_evaluation import content_digest, timed
from experiments.grounding_return_guard import measure_decision
from experiments.grounding_reverse_delta import make_event, panel
from risa.core.state import RisaState
from risa.engine import primitive_grounding as grounding
from risa.engine.grounding_corrections import GroundingCorrectionTracker, _correction_distribution_shifted
from risa.engine.grounding_shift_history import CorrectionShiftHistory
from risa.engine.persistence import load_state, save_state
from risa.engine.runtime import train_events


WITNESS_BUDGET = 56 * 1024
LOOKUP_BUDGET = 4096
POLICIES = ('id', 'frequency', 'defer', 'cumulative', 'recent', 'recent_rebuild')
WORLDS = (
    (907, False, 'return_to_hold', 'HH' + 'AH' * 4, 'AAHH' * 3),
    (953, True, 'hold_to_return', 'HH' + 'AAHH' * 4, 'AH' * 5),
)
ZERO = dict(cpu=0, wall=0)


def world(seed, wide):
    rng = random.Random(seed)
    state = RisaState()
    train_events(state, [make_event(p, k) for p in range(6) for k in range(12)], OPTIONS)
    primitives = {p: next(item for item in state.structural_primitives.values()
                          if f'{p}-0' in item.evidence_event_ids) for p in range(6)}
    for p, primitive in primitives.items():
        for k in range(1000, 1000 + rng.randint(325, 384)):
            event = make_event(p, k)
            event.target_roles = [f't{k % 8}-0']
            state.events_by_id[event.id] = event
            primitive.evidence_event_ids.add(event.id)
    for actor, first, count, owners in (
        (4, 2000, 144, (2, 4)), (5, 2200, 160, (3, 5)),
        (4, 2400, 72 if wide else 36, (2, 3, 4, 5) if wide else (2, 5)),
    ):
        for k in range(first, first + count):
            event = make_event(actor, k)
            # Every role has both identity variants before a correction.
            event.target_roles = [f't{(k // 2) % 8}-0']
            state.events_by_id[event.id] = event
            for p in owners:
                primitives[p].evidence_event_ids.add(event.id)
    return state.to_dict()


def make_manifest():
    rows = []
    for seed, wide, direction, pre, post in WORLDS:
        windows = []
        for i, label in enumerate(pre + post):
            rng = random.Random(seed * 100 + i)
            major, minor = ('4-2000', '5-2200') if label == 'H' else ('5-2200', '4-2000')
            private = '4-0' if label == 'H' else '5-0'
            edits = [major] * rng.randint(6, 8) + [minor] + [private] * 2
            if wide and i % 3 == 1:
                edits.append('4-2400')
            rng.shuffle(edits)
            windows.append(edits)
        rows.append(dict(seed=seed, wide=wide, direction=direction, boundary=len(pre), edits=windows,
                         checkpoints=[0, len(pre)-1, len(pre)+3, len(windows)-1]))
    return dict(worlds=rows, witness_budget=WITNESS_BUDGET, lookup_budget=LOOKUP_BUDGET,
                history_limit=4)


def setup(snapshot):
    state = RisaState.from_dict(deepcopy(snapshot))
    state._primitive_grounding_total_lookup_budget = LOOKUP_BUDGET
    return GroundingCorrectionTracker(
        state, incremental_supports=True, witness_count_min_supports=256,
        witness_cache_budget_bytes=WITNESS_BUDGET, witness_delta_guard=True,
        profile_build_cpu=True)


def assert_cold_start(tracker, row):
    entries = tracker.index['entries']
    assert 0 < sum(e['lookup'] is not None for e in entries.values()) < len(entries)
    cached = {key for key, entry in entries.items() if 'witness_counts' in entry}
    affected = {key for eid in row['edits'][0] for key in tracker.reverse[eid]}
    assert cached and cached.isdisjoint(affected)
    return sorted(cached), sorted(affected)


def update_window(tracker, edits):
    updates = []
    for eid in edits:
        def edit():
            item = tracker.state.events_by_id[eid]
            item.target = item.actor if item.target != item.actor else 'changed-target'
            return tracker.refresh([eid], support_link_changes={})
        report, cost = timed(edit)
        updates.append(dict(cost=cost, report=report))
        index = tracker.index
        assert index['lookup_bytes_used'] <= LOOKUP_BUDGET
        assert index['witness_cache_bytes_used'] <= WITNESS_BUDGET
    return updates


def linear_probe(state, selection, expected):
    entries = state._primitive_grounding_index['entries']
    saved = [(entry, entry['lookup']) for entry in entries.values()]
    try:
        for entry, _ in saved:
            entry['lookup'] = None
        result, cost = timed(lambda: panel(state, selection, True))
        assert result == expected
        return cost
    finally:
        for entry, lookup in saved:
            entry['lookup'] = lookup


def evaluate(row):
    snapshot = world(row['seed'], row['wide'])
    trackers, initialization = {}, {}
    for name in POLICIES:
        tracker, cost = timed(lambda: setup(snapshot))
        trackers[name] = tracker
        index = tracker.index
        initialization[name] = dict(cost=cost, profile=index['build_cpu_profile'])
    cold_cached, first_affected = assert_cold_start(trackers['id'], row)
    histories = dict(cumulative=CorrectionShiftHistory(),
                     recent=CorrectionShiftHistory(4), recent_rebuild=CorrectionShiftHistory(4))
    past, results = [], []
    for number, edits in enumerate(row['edits']):
        expected = None
        outcomes = {}
        before = past[-2] if len(past) > 1 else {}
        latest = past[-1] if past else {}
        known_window = number >= row['boundary'] and _correction_distribution_shifted(before, latest)
        checkpoint = number in row['checkpoints']
        actual = Counter(k for eid in edits for k in trackers['id'].reverse[eid])
        selection = (2, 3, 4, 5)
        offset = number % len(POLICIES)
        with TemporaryDirectory() as directory:
            for name in POLICIES[offset:] + POLICIES[:offset]:
                tracker = trackers[name]
                shadow = deepcopy(tracker) if known_window else None
                context = (patch.object(grounding, '_reusable_lookup', new=lambda *args: False)
                           if name == 'recent_rebuild' else nullcontext())
                with context:
                    if name in histories:
                        decision, allocation = measure_decision(lambda: histories[name].rebalance(tracker, latest))
                    elif name == 'id':
                        decision, allocation = None, dict(ZERO, judgment_cpu=0, construction_cpu=0)
                    elif name == 'frequency':
                        decision, allocation = measure_decision(lambda: tracker.rebalance_witness_caches(latest))
                    else:
                        decision, allocation = measure_decision(lambda: tracker.rebalance_witness_caches_from_windows(
                            before, latest, suppress_stale=True, joint_selection=True,
                            promotion_confirmation_windows=2))
                    updates = update_window(tracker, edits)
                    state = tracker.state
                    answers, query = timed(lambda: panel(state, selection, True))
                    saved = None
                    save = load = ZERO
                    linear = None
                    if checkpoint:
                        linear = linear_probe(state, selection, answers)
                        folder = Path(directory) / name
                        _, save = timed(lambda: save_state(state, folder))
                        saved = (folder / 'state.json').read_bytes()
                        restored, load = timed(lambda: load_state(folder))
                        assert restored.to_dict() == state.to_dict()
                        assert panel(restored, selection, True) == answers
                    if expected is None:
                        expected = answers, saved
                    assert (answers, saved) == expected
                    known = None
                    if shadow is not None:
                        ideal, ideal_allocation = measure_decision(lambda: shadow.rebalance_witness_caches(
                            actual, minimum_corrections=1, expected_remaining_corrections=actual,
                            joint_selection=True))
                        ideal_updates = update_window(shadow, edits)
                        assert panel(shadow.state, selection, True) == answers
                        known = dict(decision=ideal, allocation=ideal_allocation, updates=ideal_updates)
                index = tracker.index
                outcomes[name] = dict(decision=decision, allocation=allocation, updates=updates, query=query,
                                      linear=linear, save=save, load=load, known=known,
                                      count_cached=sum('witness_counts' in e for e in index['entries'].values()),
                                      lookup_cached=sum(e['lookup'] is not None for e in index['entries'].values()),
                                      lookup_bytes=index['lookup_bytes_used'],
                                      count_bytes=index['witness_cache_bytes_used'])
        assert panel(trackers['id'].state, selection, False) == expected[0]
        past.append(actual)
        results.append(dict(arms=outcomes, actual=actual, digest=content_digest(saved) if checkpoint else None,
                            checks=40 * len(POLICIES) * (1 + 2 * checkpoint + known_window)))
    return dict(seed=row['seed'], boundary=row['boundary'], direction=row['direction'],
                cold_cached=cold_cached, first_affected=first_affected,
                source_digest=content_digest(json.dumps(snapshot)),
                initialization=initialization, windows=results)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--manifest', type=Path, required=True)
    args = parser.parse_args()
    manifest = make_manifest()
    for row in manifest['worlds']:
        assert_cold_start(setup(world(row['seed'], row['wide'])), row)
    if args.manifest.exists():
        assert json.loads(args.manifest.read_text()) == manifest
    else:
        args.manifest.write_text(json.dumps(manifest, indent=2) + '\n')
    rows = []
    for spec in manifest['worlds']:
        rows.append(evaluate(spec))
        print(f"completed world={spec['seed']}", flush=True)
    args.output.write_text(json.dumps(rows, separators=(',', ':')) + '\n')
