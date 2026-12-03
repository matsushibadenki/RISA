"""Frozen matched-prefix worlds for causal witness promotion confidence."""
import argparse
from collections import Counter
from copy import deepcopy
import json
from pathlib import Path
import random
from tempfile import TemporaryDirectory

from experiments.grounding_joint_promotion import fixture, setup
from experiments.grounding_payback_evaluation import content_digest, timed
from experiments.grounding_return_guard import apply_window, measure_decision
from experiments.grounding_reverse_delta import panel
from risa.engine.grounding_shift_history import CorrectionShiftHistory
from risa.engine.persistence import load_state, save_state

BUDGET = 44 * 1024
HOME = (9, 5, 0, 1)
AWAY = (1, 0, 3, 10)
POLICIES = ('id', 'current', 'defer', 'retain', 'confidence')
WORLDS = (
    (211, False, 'frequent_returns', ('H', 'H', 'A', 'H', 'H', 'A', 'H', 'A', 'H', 'H', 'A')),
    (337, True, 'frequent_holds', ('H', 'H', 'A', 'A', 'H', 'H', 'A', 'A', 'A', 'H', 'H', 'A')),
)


def make_edits(seed, shared, number, label):
    rng = random.Random(seed * 100 + number)
    counts = HOME if label == 'H' else AWAY
    edits = [f'{p}-0' for p, count in enumerate(counts)
             for _ in range(max(0, count + rng.choice((-1, 0, 1))))]
    if shared and number % 2:
        edits.append('0-2200')
    rng.shuffle(edits)
    return edits


def manifest():
    rows = []
    for seed, shared, profile, prefix in WORLDS:
        rows.append(dict(
            seed=seed, shared=shared, profile=profile,
            prefix=[make_edits(seed, shared, i, label) for i, label in enumerate(prefix)],
            tails={name: [make_edits(seed, shared, len(prefix)+i, label) for i in range(3)]
                   for name, label in (('return', 'H'), ('hold', 'A'))}))
    return dict(worlds=rows, witness_budget=BUDGET, lookup_budget=4096,
                min_resolved_shifts=2, persistence_threshold=[2, 3],
                tail_save_checkpoints=[0, 2])


def evaluate_window(trackers, history, past, edits, number, checkpoint, counterfactual, seed):
    actual = Counter(key for eid in edits for key in trackers['id'].reverse[eid])
    previous = past[-2] if len(past) > 1 else {}
    latest = past[-1] if past else {}
    result = {}
    expected = None
    offset = (seed + number) % len(POLICIES)
    selection = (0, 1, 2, 3)
    with TemporaryDirectory() as directory:
        for name in POLICIES[offset:] + POLICIES[:offset]:
            tracker = trackers[name]
            known_tracker = deepcopy(tracker) if counterfactual else None
            if name == 'id':
                report, decision = None, dict(cpu=0, wall=0, judgment_cpu=0, construction_cpu=0)
            elif name == 'confidence':
                report, decision = measure_decision(lambda: history.rebalance(tracker, latest))
            else:
                report, decision = measure_decision(
                    lambda: tracker.rebalance_witness_caches_from_windows(
                        previous, latest, suppress_stale=True, joint_selection=True,
                        promotion_confirmation_windows=2 if name == 'defer' else 1,
                        incumbent_grace_windows=1 if name == 'retain' else 0))
            updates = apply_window(tracker, edits)
            state = tracker.state
            answers, query = timed(lambda: panel(state, selection, True))
            saved = None
            save = load = dict(cpu=0, wall=0)
            if checkpoint:
                path = Path(directory) / name
                _, save = timed(lambda: save_state(state, path))
                saved = (path / 'state.json').read_bytes()
                restored, load = timed(lambda: load_state(path))
                assert restored.to_dict() == state.to_dict()
                assert panel(restored, selection, True) == answers
            if expected is None:
                expected = (answers, saved)
            assert expected == (answers, saved)

            known = None
            if known_tracker is not None:
                ideal, decision_known = measure_decision(
                    lambda: known_tracker.rebalance_witness_caches(
                        actual, minimum_corrections=1,
                        expected_remaining_corrections=actual, joint_selection=True))
                known_updates = apply_window(known_tracker, edits)
                assert panel(known_tracker.state, selection, True) == answers
                known = dict(report=ideal, decision=decision_known, updates=known_updates)
            result[name] = dict(report=report, decision=decision, updates=updates, known=known,
                                query=query, save=save, load=load)
    assert panel(trackers['id'].state, selection, False) == expected[0]
    past.append(actual)
    return dict(arms=result, actual=actual, digest=content_digest(saved) if checkpoint else None,
                checks=40 * len(POLICIES) * (1 + checkpoint + counterfactual))


def evaluate(row, settings):
    seed = row['seed']
    snapshot = fixture(seed, row['shared'])
    trackers, setup_times = {}, {}
    for name in POLICIES:
        trackers[name], setup_times[name] = timed(lambda: setup(snapshot, BUDGET))
    history = CorrectionShiftHistory()
    past = []
    prefix = [evaluate_window(trackers, history, past, edits, i, i == len(row['prefix'])-1,
                              False, seed) for i, edits in enumerate(row['prefix'])]
    tails = {}
    for label, windows in row['tails'].items():
        branch, branch_history, observations = deepcopy((trackers, history, past))
        tails[label] = [evaluate_window(branch, branch_history, observations, edits,
                                        len(prefix)+i, i in settings['tail_save_checkpoints'],
                                        True, seed) for i, edits in enumerate(windows)]
    # Both tails must make precisely the same first decision, before an
    # observation exists that separates the two possible futures.
    for name in POLICIES:
        assert tails['return'][0]['arms'][name]['report'] == tails['hold'][0]['arms'][name]['report']
    return dict(seed=seed, profile=row['profile'], setup=setup_times, prefix=prefix, tails=tails,
                source_digest=content_digest(json.dumps(snapshot)))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--manifest', type=Path, required=True)
    args = parser.parse_args()
    settings = manifest()
    # Freeze both identical prefixes and both continuations before timing.
    if args.manifest.exists():
        assert json.loads(args.manifest.read_text()) == settings
    else:
        args.manifest.write_text(json.dumps(settings, indent=2) + '\n')
    rows = []
    for world in settings['worlds']:
        rows.append(evaluate(world, settings))
        print(f"completed world={world['seed']}", flush=True)
    args.output.write_text(json.dumps(rows, indent=2) + '\n')
