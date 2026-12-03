"""Predeclared changing return-rate worlds with causal witness history."""
import argparse
from collections import Counter
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from experiments.grounding_joint_promotion import fixture, setup
from experiments.grounding_payback_evaluation import content_digest, timed
from experiments.grounding_return_guard import apply_window, measure_decision
from experiments.grounding_reverse_delta import panel
from experiments.grounding_shift_confidence import make_edits
from risa.engine.grounding_corrections import _correction_distribution_shifted
from risa.engine.grounding_shift_history import CorrectionShiftHistory
from risa.engine.persistence import load_state, save_state

BUDGET = 44 * 1024
LIMIT = 4
POLICIES = ('id', 'frequency', 'defer', 'retain', 'cumulative', 'recent')
WORLDS = ((601, False), (733, True))
PHASES = {
    'return_to_hold': ('HH' + 'AH' * 5, 'AAHH' * 3),
    'hold_to_return': ('HH' + 'AAHH' * 4, 'AH' * 6),
}
ZERO = dict(cpu=0, wall=0)


def make_manifest():
    streams = []
    for seed, shared in WORLDS:
        for direction, (first, second) in PHASES.items():
            streams.append(dict(
                seed=seed, shared=shared, direction=direction,
                boundary=len(first), checkpoints=[len(first)-1, len(first)+3, len(first+second)-1],
                edits=[make_edits(seed, shared, i, label) for i, label in enumerate(first+second)],
            ))
    return dict(streams=streams, witness_budget=BUDGET, lookup_budget=4096,
                recent_limit=LIMIT, persistence_threshold=[2, 3])


def allocate(name, tracker, history, previous, latest):
    if name == 'id':
        return None, dict(ZERO, judgment_cpu=0, construction_cpu=0)
    if name == 'frequency':
        return measure_decision(lambda: tracker.rebalance_witness_caches(latest))
    if name in ('cumulative', 'recent'):
        return measure_decision(lambda: history[name].rebalance(tracker, latest))
    return measure_decision(lambda: tracker.rebalance_witness_caches_from_windows(
        previous, latest, suppress_stale=True, joint_selection=True,
        promotion_confirmation_windows=2 if name == 'defer' else 1,
        incumbent_grace_windows=1 if name == 'retain' else 0))


def evaluate(snapshot, row):
    trackers, setup_times = {}, {}
    for name in POLICIES:
        trackers[name], setup_times[name] = timed(lambda: setup(snapshot, BUDGET))
    history = dict(cumulative=CorrectionShiftHistory(), recent=CorrectionShiftHistory(LIMIT))
    past = []
    windows = []
    for i, edits in enumerate(row['edits']):
        latest = past[-1] if past else {}
        previous = past[-2] if len(past) > 1 else {}
        checkpoint = i in row['checkpoints']
        # Counterfactual cost audits concentrate on observed shift boundaries
        # in the second phase. Detection uses no upcoming windows.
        compare = i >= row['boundary'] and _correction_distribution_shifted(previous, latest)
        actual = Counter(key for eid in edits for key in trackers['id'].reverse[eid])
        expected = None
        result = {}
        offset = (row['seed'] + i) % len(POLICIES)
        selection = (0, 1, 2, 3)
        with TemporaryDirectory() as directory:
            for name in POLICIES[offset:] + POLICIES[:offset]:
                tracker = trackers[name]
                shadow = deepcopy(tracker) if compare else None
                report, decision = allocate(name, tracker, history, previous, latest)
                updates = apply_window(tracker, edits)
                state = tracker.state
                answers, query = timed(lambda: panel(state, selection, True))
                saved = None
                save = load = ZERO
                if checkpoint:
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
                    ideal, ideal_cost = measure_decision(lambda: shadow.rebalance_witness_caches(
                        actual, minimum_corrections=1, expected_remaining_corrections=actual,
                        joint_selection=True))
                    ideal_updates = apply_window(shadow, edits)
                    assert panel(shadow.state, selection, True) == answers
                    known = dict(report=ideal, decision=ideal_cost, updates=ideal_updates)
                result[name] = dict(report=report, decision=decision, updates=updates, query=query,
                                    save=save, load=load, known=known)
        assert panel(trackers['id'].state, selection, False) == expected[0]
        past.append(actual)
        windows.append(dict(arms=result, actual=actual,
                            digest=content_digest(saved) if checkpoint else None,
                            checks=40 * len(POLICIES) * (1 + checkpoint + compare)))
    return dict(seed=row['seed'], direction=row['direction'], boundary=row['boundary'],
                setup=setup_times, windows=windows,
                source_digest=content_digest(json.dumps(snapshot)))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--manifest', type=Path, required=True)
    args = parser.parse_args()
    manifest = make_manifest()
    if args.manifest.exists():
        assert json.loads(args.manifest.read_text()) == manifest
    else:
        args.manifest.write_text(json.dumps(manifest, indent=2) + '\n')
    worlds = {seed: fixture(seed, shared) for seed, shared in WORLDS}
    rows = []
    for stream in manifest['streams']:
        rows.append(evaluate(worlds[stream['seed']], stream))
        print(f"completed world={stream['seed']} direction={stream['direction']}", flush=True)
    args.output.write_text(json.dumps(rows, indent=2) + '\n')
