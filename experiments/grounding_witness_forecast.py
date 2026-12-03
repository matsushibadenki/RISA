"""Audit causal correction forecasts and reverse-dependency construction memory."""
import argparse
from collections import Counter
from copy import deepcopy
import json
from pathlib import Path
import random
from tempfile import TemporaryDirectory
import tracemalloc

from experiments.grounding_frequency_evaluation import OPTIONS
from experiments.grounding_payback_evaluation import content_digest, timed
from experiments.grounding_reverse_delta import make_event, panel
from risa.core.state import RisaState
from risa.engine.grounding_corrections import GroundingCorrectionTracker
from risa.engine.persistence import load_state, save_state
from risa.engine.runtime import train_events


BUDGET = 44 * 1024
LOOKUP_BUDGET = 4096
PATTERNS = {
    'persistent': [(1, 1, 5, 4)] * 6,
    'shift': [(1, 1, 5, 4)] * 3 + [(5, 4, 1, 1)] * 3,
    'burst': [(1, 1, 5, 4), (1, 1, 5, 4), (5, 4, 1, 1),
              (1, 1, 5, 4), (5, 4, 1, 1), (5, 4, 1, 1)],
}


def fixture(seed, shared):
    rng = random.Random(seed)
    base = RisaState()
    train_events(base, [make_event(p, k) for p in range(4) for k in range(12)], OPTIONS)
    keys = {p: next(k for k, primitive in base.structural_primitives.items()
                    if f'{p}-0' in primitive.evidence_event_ids) for p in range(4)}
    for p, key in keys.items():
        supports = base.structural_primitives[key].evidence_event_ids
        for k in range(1000, 1000 + rng.randint(400, 500)):
            item = make_event(p, k)
            item.target = item.actor
            item.target_roles = [f'group-{k % (3 + p)}']
            base.events_by_id[item.id] = item
            supports.add(item.id)
    if shared:
        shared_ids = []
        for k in range(2000, 2128):
            item = make_event(0, k)
            item.target_roles = ['shared']
            base.events_by_id[item.id] = item
            shared_ids.append(item.id)
        for primitive in base.structural_primitives.values():
            primitive.evidence_event_ids.update(shared_ids)
    return base.to_dict()


def make_state(snapshot):
    state = RisaState.from_dict(deepcopy(snapshot))
    state._primitive_grounding_total_lookup_budget = LOOKUP_BUDGET
    return state


def setup(state, tracker_cls=GroundingCorrectionTracker, budget=BUDGET):
    return tracker_cls(state, incremental_supports=True, witness_count_min_supports=256,
                       witness_cache_budget_bytes=budget, witness_delta_guard=True)


def memory(snapshot):
    class TracedTracker(GroundingCorrectionTracker):
        def _capture(self):
            before, self.index_peak = tracemalloc.get_traced_memory()
            tracemalloc.reset_peak()
            self._build_dependencies()
            retained, peak = tracemalloc.get_traced_memory()
            self.dependency_peak = peak - before
            self.dependency_retained = retained - before
            self.total_peak = max(self.index_peak, peak)

        def _build_dependencies(self):
            super()._capture()

    class ListTracker(TracedTracker):
        def _build_dependencies(self):
            self.index = self.state._primitive_grounding_index
            self.references = dict(self.state.structural_primitives)
            self.supports = {k: set(p.evidence_event_ids) for k, p in self.references.items()}
            self.reverse = {}
            for key, ids in self.supports.items():
                for eid in ids:
                    self.reverse.setdefault(eid, []).append(key)

    results = []
    for repeat in range(5):
        for cls in (TracedTracker, ListTracker)[::1 if repeat % 2 else -1]:
            state = make_state(snapshot)
            tracemalloc.start()
            try:
                tracker = setup(state, cls)
            finally:
                tracemalloc.stop()
            results.append(dict(mode='list' if cls is ListTracker else 'compact',
                                dependency_peak=tracker.dependency_peak,
                                dependency_retained=tracker.dependency_retained,
                                total_peak=tracker.total_peak))
    return results


def evaluate(snapshot, seed, pattern, shared, budget=BUDGET, window_limit=6):
    rng = random.Random(seed)
    trackers = {name: setup(make_state(snapshot), budget=budget)
                for name in ('id', 'latest', 'history')}
    past = []
    result = []
    initial = len([e for e in trackers['id'].index['entries'].values() if 'witness_counts' in e])
    assert 0 < initial < 4
    for window, schedule in enumerate(PATTERNS[pattern][:window_limit]):
        edits = [f'{p}-0' for p, count in enumerate(schedule)
                 for _ in range(max(0, count + rng.choice((-1, 0, 1))))]
        if shared:
            edits.append('0-2000')
        rng.shuffle(edits)
        actual = Counter(key for eid in edits for key in trackers['id'].reverse[eid])
        # The reference sees upcoming edits, starting at the exact history-arm state.
        arms = dict(trackers, oracle=deepcopy(trackers['history']))
        cases = ('id', 'latest', 'history', 'oracle')
        offset = (seed + window) % len(cases)
        expected = None
        measurements = {}
        with TemporaryDirectory() as directory:
            for name in cases[offset:] + cases[:offset]:
                tracker = arms[name]
                state = tracker.state
                decision = dict(cpu=0, wall=0)
                move = None
                if name == 'latest' and past:
                    move, decision = timed(lambda: tracker.rebalance_witness_caches(past[-1]))
                elif name == 'history':
                    previous = past[-2] if len(past) > 1 else {}
                    latest = past[-1] if past else {}
                    move, decision = timed(lambda: tracker.rebalance_witness_caches_from_windows(previous, latest))
                elif name == 'oracle':
                    move, decision = timed(lambda: tracker.rebalance_witness_caches(
                        actual, expected_remaining_corrections=actual, minimum_corrections=1))
                updates = []
                observed = Counter()
                for eid in edits:
                    item = state.events_by_id[eid]
                    item.target = item.actor if item.target != item.actor else 'changed-target'
                    report, cost = timed(lambda: tracker.refresh([eid], support_link_changes={}))
                    observed.update(report['affected_primitives'])
                    updates.append(dict(cost=cost, reads=report['event_reads']))
                    assert tracker.index['witness_cache_bytes_used'] <= budget
                    assert tracker.index['lookup_bytes_used'] <= LOOKUP_BUDGET
                assert observed == actual
                answers, query = timed(lambda: panel(state, (0, 1, 2, 3), True))
                assert answers == panel(state, (0, 1, 2, 3), False)
                path = Path(directory) / name
                _, save = timed(lambda: save_state(state, path))
                saved = (path / 'state.json').read_bytes()
                restored, load = timed(lambda: load_state(path))
                assert restored.to_dict() == state.to_dict()
                assert panel(restored, (0, 1, 2, 3), True) == answers
                if expected is None:
                    expected = (answers, saved)
                assert expected == (answers, saved)
                measurements[name] = dict(decision=decision, move=move, updates=updates,
                                          query=query, save=save, load=load)
        history = measurements['history']['move']
        oracle = measurements['oracle']['move']
        forecast = history['forecast']
        result.append(dict(arms=measurements, actual=actual,
                           l1_error=sum(abs(forecast.get(k, 0)-actual[k])
                                        for k in forecast.keys() | actual.keys()),
                           extra_promotions=sorted(set(history['promoted']) - set(oracle['promoted'])),
                           missed_promotions=sorted(set(oracle['promoted']) - set(history['promoted'])),
                           checks=320, digest=content_digest(saved)))
        past.append(observed)
    return dict(seed=seed, pattern=pattern, shared=shared, budget=budget,
                initial_cached=initial, windows=result)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--two-slots', action='store_true')
    args = parser.parse_args()
    worlds = [(seed, shared, fixture(seed, shared)) for seed, shared in ((17, False), (43, True))]
    if args.two_slots:
        rows = [evaluate(snapshot, seed, 'persistent', shared, budget=52 * 1024, window_limit=4)
                for seed, shared, snapshot in worlds]
        assert all(row['initial_cached'] == 2 and any(
            len(w['arms']['history']['move']['promoted']) == 2 for w in row['windows']) for row in rows)
        allocation = []
    else:
        rows = [evaluate(snapshot, seed, pattern, shared) for seed, shared, snapshot in worlds
                for pattern in PATTERNS]
        allocation = [dict(seed=seed, shared=shared, samples=memory(snapshot))
                      for seed, shared, snapshot in worlds]
    args.output.write_text(json.dumps(dict(rows=rows, memory=allocation), indent=2) + '\n')
