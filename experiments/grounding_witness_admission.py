"""Compare correction-driven count-cache admission with ID order."""
import argparse
from collections import Counter
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import tracemalloc

from experiments.grounding_frequency_evaluation import OPTIONS
from experiments.grounding_payback_evaluation import content_digest, timed
from experiments.grounding_reverse_delta import make_event, panel
from risa.core.state import RisaState
from risa.engine.grounding_corrections import GroundingCorrectionTracker
from risa.engine.persistence import load_state, save_state
from risa.engine.runtime import train_events

BUDGET = 48 * 1024


def fixture():
    base = RisaState()
    train_events(base, [make_event(p, k) for p in range(4) for k in range(12)], OPTIONS)
    keys = {p: next(k for k, primitive in base.structural_primitives.items()
                    if f'{p}-0' in primitive.evidence_event_ids) for p in range(4)}
    for p in (0, 1, 2):
        supports = base.structural_primitives[keys[p]].evidence_event_ids
        for k in range(1000, 2024):
            item = make_event(p, k)
            item.target = item.actor
            # The oversize candidate has reuse but too many distinct rows.
            item.target_roles = ['t1-0' if p != 2 else f'group-{k % 512}']
            base.events_by_id[item.id] = item
            supports.add(item.id)
    return base.to_dict(), keys


def setup(snapshot):
    state = RisaState.from_dict(deepcopy(snapshot))
    state._primitive_grounding_total_lookup_budget = 4096
    return GroundingCorrectionTracker(state, incremental_supports=True,
                                      witness_count_min_supports=512,
                                      witness_cache_budget_bytes=BUDGET,
                                      witness_delta_guard=True)


def peak(snapshot, observations):
    tracker = setup(snapshot)
    tracemalloc.start()
    try:
        report = tracker.rebalance_witness_caches(observations)
        retained, high = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return dict(report=report, new_retained=retained, allocation_peak=high)


def run():
    snapshot, keys = fixture()
    rows = []
    schedules = {
        'stable': [[1] * 8] * 4,
        'shift': [[1] * 8] * 2 + [[0] * 8] * 2,
        'short': [[1], [0], [1], [0]],
        'oversize': [[2] * 5 + [1] * 2] * 4,
    }
    for schedule, windows in schedules.items():
        arms = {}
        names = ('id', 'observed', 'guarded')
        for name in names:
            tracker, cost = timed(lambda: setup(snapshot))
            arms[name] = dict(tracker=tracker, setup=cost)
        result = []
        observations = Counter()
        for window, targets in enumerate(windows):
            measurements = {}
            expected = None
            with TemporaryDirectory() as directory:
                offset = window % len(names)
                for name in names[offset:] + names[:offset]:
                    tracker = arms[name]['tracker']
                    state = tracker.state
                    current = Counter()
                    allocation = dict(cpu=0, wall=0)
                    move = None
                    if name != 'id' and observations:
                        move, allocation = timed(lambda: tracker.rebalance_witness_caches(
                            observations, minimum_corrections=1 if name == 'observed' else 2))
                    updates = []
                    for p in targets:
                        item = state.events_by_id[f'{p}-0']
                        item.target = item.actor if item.target != item.actor else 'changed-target'
                        report, cost = timed(lambda: tracker.refresh([item.id], support_link_changes={}))
                        current.update(report['affected_primitives'])
                        updates.append(dict(cost=cost, reads=report['event_reads']))
                        assert tracker.index['witness_cache_bytes_used'] <= BUDGET
                        assert tracker.index['lookup_bytes_used'] <= 4096
                    assert current == Counter(keys[p] for p in targets)
                    answers, query = timed(lambda: panel(state, (0, 1, 2, 3), True))
                    assert answers == panel(state, (0, 1, 2, 3), False)
                    folder = Path(directory) / name
                    _, save = timed(lambda: save_state(state, folder))
                    saved = (folder / 'state.json').read_bytes()
                    loaded, load = timed(lambda: load_state(folder))
                    assert loaded.to_dict() == state.to_dict()
                    assert panel(loaded, (0, 1, 2, 3), True) == answers
                    if expected is None:
                        expected = (answers, saved)
                    assert expected == (answers, saved)
                    measurements[name] = dict(allocation=allocation, move=move, updates=updates,
                                              query=query, save=save, load=load,
                                              cached=sorted(k for k, entry in tracker.index['entries'].items()
                                                            if 'witness_counts' in entry))
            observations = Counter(keys[p] for p in targets)
            result.append(dict(measurements=measurements, digest=content_digest(saved),
                               checks=80 * len(names)))
        rows.append(dict(schedule=schedule, windows=result,
                         setup={name: data['setup'] for name, data in arms.items()}))
    return dict(rows=rows, peaks=dict(promote=peak(snapshot, {keys[1]: 8}),
                                    reject=peak(snapshot, {keys[2]: 5, keys[1]: 2})))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(run(), indent=2) + '\n')
