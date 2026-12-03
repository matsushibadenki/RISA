"""Compare shift-aware forecasts and grouped witness promotion on new worlds."""
import argparse
from collections import Counter
from copy import deepcopy
import json
from pathlib import Path
import random
from tempfile import TemporaryDirectory

from experiments.grounding_frequency_evaluation import OPTIONS
from experiments.grounding_payback_evaluation import content_digest, timed
from experiments.grounding_reverse_delta import make_event, panel
from risa.core.state import RisaState
from risa.engine.grounding_corrections import GroundingCorrectionTracker
from risa.engine.persistence import load_state, save_state
from risa.engine.runtime import train_events

BUDGET = 32 * 1024
A = (0, 8, 5, 8)
B = (9, 1, 1, 1)
PATTERNS = {
    'pack': [A, A, A, A, A, A],
    'shift': [A, A, A, B, B, B],
    'reversal': [A, A, B, A, B, A],
}
POLICIES = ('id', 'current', 'shift', 'joint', 'combined', 'known')


def fixture(seed, shared):
    rng = random.Random(seed)
    state = RisaState()
    train_events(state, [make_event(p, k) for p in range(4) for k in range(12)], OPTIONS)
    by_id = {eid: p for p in state.structural_primitives.values() for eid in p.evidence_event_ids}
    for p, center in enumerate((310, 325, 850, 340)):
        primitive = by_id[f'{p}-0']
        for k in range(1000, 1000 + center + rng.randint(-12, 12)):
            item = make_event(p, k)
            item.target = item.actor
            item.target_roles = [f'cluster-{k % (2 + p)}']
            state.events_by_id[item.id] = item
            primitive.evidence_event_ids.add(item.id)
    if shared:
        # Vary fan-out with three shared links and correct one of them later.
        for k, owners in enumerate(((0, 1), (1, 3), (0, 2, 3)), 2200):
            item = make_event(0, k)
            state.events_by_id[item.id] = item
            for p in owners:
                by_id[f'{p}-0'].evidence_event_ids.add(item.id)
    return state.to_dict()


def setup(snapshot, budget):
    state = RisaState.from_dict(deepcopy(snapshot))
    state._primitive_grounding_total_lookup_budget = 4096
    return GroundingCorrectionTracker(state, incremental_supports=True,
                                      witness_count_min_supports=256,
                                      witness_cache_budget_bytes=budget,
                                      witness_delta_guard=True)


def evaluate(snapshot, seed, shared, pattern, budget, sparse_checkpoints=False):
    rng = random.Random(seed)
    arms = {}
    initialization = {}
    for name in POLICIES[:-1]:
        arms[name], initialization[name] = timed(lambda: setup(snapshot, budget))
    past = []
    windows = []
    for number, distribution in enumerate(PATTERNS[pattern]):
        checkpoint = not sparse_checkpoints or number in (2, len(PATTERNS[pattern]) - 1)
        edits = [f'{p}-0' for p, amount in enumerate(distribution)
                 for _ in range(max(0, amount + rng.choice((-1, 0, 1))))]
        if shared and number % 2:
            edits.append(f'0-{2200 + (number % 3)}')
        rng.shuffle(edits)
        observed = Counter(key for eid in edits for key in arms['id'].reverse[eid])
        current = dict(arms, known=deepcopy(arms['combined']))
        offset = (seed + number) % len(POLICIES)
        expected = None
        timings = {}
        with TemporaryDirectory() as directory:
            for name in POLICIES[offset:] + POLICIES[:offset]:
                tracker = current[name]
                state = tracker.state
                if name == 'known':
                    report, allocation = timed(lambda: tracker.rebalance_witness_caches(
                        observed, minimum_corrections=1, expected_remaining_corrections=observed,
                        joint_selection=True))
                elif name == 'id':
                    report, allocation = None, dict(cpu=0, wall=0)
                else:
                    report, allocation = timed(lambda: tracker.rebalance_witness_caches_from_windows(
                        past[-2] if len(past) > 1 else {}, past[-1] if past else {},
                        suppress_stale=name in ('shift', 'combined'),
                        joint_selection=name in ('joint', 'combined')))
                updates = []
                for eid in edits:
                    event = state.events_by_id[eid]
                    event.target = event.actor if event.target != event.actor else 'changed-target'
                    refresh, cost = timed(lambda: tracker.refresh([eid], support_link_changes={}))
                    updates.append(dict(cost=cost, event_reads=refresh['event_reads']))
                    assert tracker.index['witness_cache_bytes_used'] <= budget
                    assert tracker.index['lookup_bytes_used'] <= 4096
                selection = (0, 1, 2, 3)
                answers, query = timed(lambda: panel(state, selection, True))
                saved = None
                save = load = dict(cpu=0, wall=0)
                if checkpoint:
                    folder = Path(directory) / name
                    _, save = timed(lambda: save_state(state, folder))
                    saved = (folder / 'state.json').read_bytes()
                    loaded, load = timed(lambda: load_state(folder))
                    assert loaded.to_dict() == state.to_dict()
                    assert panel(loaded, selection, True) == answers
                if expected is None:
                    expected = answers, saved
                assert (answers, saved) == expected
                timings[name] = dict(report=report, allocation=allocation, updates=updates,
                                     query=query, save=save, load=load)
        # Every arm had the same complete answers and saved bytes. A single
        # scan of the fixed-ID state is enough to audit the common result.
        assert expected[0] == panel(arms['id'].state, selection, False)
        past.append(observed)
        windows.append(dict(arms=timings, actual=observed,
                            digest=content_digest(saved) if checkpoint else None,
                            checks=(80 if checkpoint else 40) * len(POLICIES)))
    return dict(seed=seed, shared=shared, pattern=pattern, budget=budget, windows=windows,
                initialization=initialization)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--budget-kib', type=int, default=BUDGET // 1024)
    parser.add_argument('--patterns', nargs='+', choices=PATTERNS)
    parser.add_argument('--sparse-checkpoints', action='store_true')
    args = parser.parse_args()
    patterns = args.patterns or (list(PATTERNS) if args.budget_kib == 32 else ['pack', 'shift'])
    worlds = [(seed, shared, fixture(seed, shared)) for seed, shared in ((59, False), (83, True))]
    rows = []
    for seed, shared, snapshot in worlds:
        for pattern in patterns:
            rows.append(evaluate(snapshot, seed, shared, pattern, args.budget_kib * 1024,
                                 sparse_checkpoints=args.sparse_checkpoints))
            print(f'completed world={seed} pattern={pattern}', flush=True)
    args.output.write_text(json.dumps(rows, indent=2) + '\n')
