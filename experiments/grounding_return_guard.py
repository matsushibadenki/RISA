"""Predeclared correction-return workloads for witness-cache promotion guards."""
import argparse
from collections import Counter
from copy import deepcopy
import json
from pathlib import Path
import random
from sys import getsizeof
from tempfile import TemporaryDirectory
from time import process_time
from unittest.mock import patch

from experiments.grounding_joint_promotion import fixture, setup
from experiments.grounding_payback_evaluation import content_digest, timed
from experiments.grounding_reverse_delta import panel
from risa.engine import grounding_corrections as correction_engine
from risa.engine.persistence import load_state, save_state

HOME = (8, 6, 1, 0)
AWAY = (0, 1, 2, 9)
POLICIES = ('id', 'current', 'defer', 'retain')
BUDGET = 44 * 1024
# Fixed before timing. A durable shift checks the cost of delaying a useful move.
SCENARIOS = {
    'one_window_return': (HOME, HOME, AWAY, HOME, HOME, HOME),
    'two_window_return': (HOME, HOME, AWAY, AWAY, HOME, HOME),
    'durable_shift': (HOME, HOME, AWAY, AWAY, AWAY, AWAY),
}
CHECKPOINTS = (2, 3, 5)
WORLDS = ((113, False), (157, True))


def build_manifest():
    rows = []
    for seed, shared in WORLDS:
        for pattern, windows in SCENARIOS.items():
            rng = random.Random(seed)
            sequence = []
            for index, distribution in enumerate(windows):
                edits = [f'{p}-0' for p, count in enumerate(distribution)
                         for _ in range(max(0, count + rng.choice((-1, 0, 1))))]
                if shared and index % 2:
                    edits.append('0-2200')
                rng.shuffle(edits)
                sequence.append(edits)
            rows.append(dict(seed=seed, shared=shared, pattern=pattern, windows=sequence))
    return dict(budget=BUDGET, lookup_budget=4096, checkpoints=CHECKPOINTS, rows=rows,
                confirmation_windows=2, grace_windows=1)


def measure_decision(function):
    original = correction_engine._prepare_witness_cache
    construction = 0

    def prepare(*args):
        nonlocal construction
        start = process_time()
        try:
            return original(*args)
        finally:
            construction += process_time() - start

    with patch.object(correction_engine, '_prepare_witness_cache', prepare):
        report, elapsed = timed(function)
    return report, dict(elapsed, construction_cpu=construction,
                        judgment_cpu=max(0, elapsed['cpu'] - construction))


def apply_window(tracker, edits):
    timings = []
    for eid in edits:
        def refresh():
            event = tracker.state.events_by_id[eid]
            event.target = event.actor if event.target != event.actor else 'changed-target'
            return tracker.refresh([eid], support_link_changes={})
        report, cost = timed(refresh)
        index = tracker.index
        assert index['lookup_bytes_used'] <= 4096
        assert index['witness_cache_bytes_used'] <= BUDGET
        timings.append(dict(cost=cost, event_reads=report['event_reads'],
                            retained=index['witness_cache_bytes_used']))
    return timings


def evaluate(snapshot, row):
    trackers, setup_costs = {}, {}
    for name in POLICIES:
        trackers[name], setup_costs[name] = timed(lambda: setup(snapshot, BUDGET))
    past = []
    results = []
    for number, edits in enumerate(row['windows']):
        expected = None
        offset = (row['seed'] + number) % len(POLICIES)
        upcoming = Counter(key for eid in edits for key in trackers['id'].reverse[eid])
        window = {}
        selection = (0, 1, 2, 3)
        checkpoint = number in CHECKPOINTS
        with TemporaryDirectory() as directory:
            for name in POLICIES[offset:] + POLICIES[:offset]:
                tracker = trackers[name]
                shadow = deepcopy(tracker)
                previous = past[-2] if len(past) > 1 else {}
                latest = past[-1] if past else {}
                if name == 'id':
                    report, decision = None, dict(cpu=0, wall=0, construction_cpu=0, judgment_cpu=0)
                else:
                    report, decision = measure_decision(
                        lambda: tracker.rebalance_witness_caches_from_windows(
                            previous, latest, suppress_stale=True, joint_selection=True,
                            promotion_confirmation_windows=2 if name == 'defer' else 1,
                            incumbent_grace_windows=1 if name == 'retain' else 0))
                index = tracker.index
                retained = index['witness_cache_bytes_used']
                held = sum(index['entries'][key]['witness_cache_bytes']
                           for key in report['protected']) if report else 0
                policy_bytes = (sum(getsizeof(getattr(tracker, field)) for field in
                                    ('_promotion_controls', '_proposal_streaks', '_incumbent_active'))
                                if tracker._promotion_controls is not None else 0)
                assert retained <= BUDGET
                updates = apply_window(tracker, edits)
                state = tracker.state
                answers, query = timed(lambda: panel(state, selection, True))
                saved = None
                save = load = dict(cpu=0, wall=0)
                if checkpoint:
                    folder = Path(directory) / name
                    _, save = timed(lambda: save_state(state, folder))
                    saved = (folder / 'state.json').read_bytes()
                    restored, load = timed(lambda: load_state(folder))
                    assert restored.to_dict() == state.to_dict()
                    assert panel(restored, selection, True) == answers
                if expected is None:
                    expected = answers, saved
                assert expected == (answers, saved)

                # The comparator sees upcoming counts but starts from the
                # same incumbent. It uses the same heuristic, not an optimum.
                ideal, ideal_decision = measure_decision(
                    lambda: shadow.rebalance_witness_caches(
                        upcoming, minimum_corrections=1,
                        expected_remaining_corrections=upcoming, joint_selection=True))
                ideal_updates = apply_window(shadow, edits)
                assert panel(shadow.state, selection, True) == answers
                window[name] = dict(report=report, decision=decision, retention=retained,
                                    protected_bytes=held, policy_container_bytes=policy_bytes,
                                    updates=updates, query=query, save=save, load=load,
                                    known=dict(report=ideal, decision=ideal_decision, updates=ideal_updates))
        assert panel(trackers['id'].state, selection, False) == expected[0]
        past.append(upcoming)
        results.append(dict(arms=window, actual=upcoming, saved_digest=content_digest(saved) if checkpoint else None,
                            checks=(120 if checkpoint else 80) * len(POLICIES)))
    return dict(seed=row['seed'], shared=row['shared'], pattern=row['pattern'],
                setup=setup_costs, windows=results)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--manifest', type=Path, required=True)
    args = parser.parse_args()
    manifest = build_manifest()
    # Write the complete correction schedule before any timed runs.
    if args.manifest.exists():
        assert json.loads(args.manifest.read_text()) == json.loads(json.dumps(manifest))
    else:
        args.manifest.write_text(json.dumps(manifest, indent=2) + '\n')
    snapshots = {seed: fixture(seed, shared) for seed, shared in WORLDS}
    results = []
    for row in manifest['rows']:
        results.append(evaluate(snapshots[row['seed']], row))
        print(f"completed world={row['seed']} pattern={row['pattern']}", flush=True)
    args.output.write_text(json.dumps(dict(results=results,
                                            snapshot_digests={k: content_digest(json.dumps(v))
                                                              for k, v in snapshots.items()}),
                                       indent=2) + '\n')
