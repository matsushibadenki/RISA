"""Measure witness-cache promotion payback after a correction hotspot shift."""
import argparse
from collections import Counter
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import tracemalloc

from experiments.grounding_payback_evaluation import content_digest, timed
from experiments.grounding_reverse_delta import panel
from experiments.grounding_witness_admission import fixture, setup
from risa.core.state import RisaState
from risa.engine.grounding_corrections import GroundingCorrectionTracker
from risa.engine.persistence import load_state, save_state


def correct(tracker, p):
    item = tracker.state.events_by_id[f'{p}-0']
    item.target = item.actor if item.target != item.actor else 'corrected-target'
    return tracker.refresh([item.id], support_link_changes={})


def payback(snapshot, keys):
    results = []
    names = ('hold', 'move', 'forecast')
    for case, (remaining, forecast) in enumerate(
            ((0, 0), (1, 1), (2, 2), (4, 4), (8, 8), (16, 16), (1, 8), (8, 1))):
        expected = None
        arms = {}
        offset = case % len(names)
        with TemporaryDirectory() as directory:
            for name in names[offset:] + names[:offset]:
                tracker = setup(snapshot)
                past = Counter()
                for _ in range(8):
                    past.update(correct(tracker, 1)['affected_primitives'])
                warmed = tracker.rebalance_witness_caches(past)
                assert warmed['promoted'] == [keys[1]]
                observed = Counter()
                for _ in range(2):
                    observed.update(correct(tracker, 0)['affected_primitives'])

                move, decision = None, dict(cpu=0, wall=0)
                if name != 'hold':
                    options = (dict(expected_remaining_corrections={keys[0]: forecast})
                               if name == 'forecast' else {})
                    move, decision = timed(
                        lambda: tracker.rebalance_witness_caches(observed, **options))
                updates = []
                for _ in range(remaining):
                    report, update = timed(lambda: correct(tracker, 0))
                    updates.append(dict(report=report, cost=update))
                    assert tracker.index['witness_cache_bytes_used'] <= tracker.witness_cache_budget_bytes
                    assert tracker.index['lookup_bytes_used'] <= 4096
                state = tracker.state
                answers, query = timed(lambda: panel(state, (0, 1, 2, 3), True))
                assert answers == panel(state, (0, 1, 2, 3), False)
                path = Path(directory) / name
                _, save = timed(lambda: save_state(state, path))
                saved = (path / 'state.json').read_bytes()
                loaded, load = timed(lambda: load_state(path))
                assert loaded.to_dict() == state.to_dict()
                assert panel(loaded, (0, 1, 2, 3), True) == answers
                if expected is None:
                    expected = answers, saved
                assert (answers, saved) == expected
                arms[name] = dict(decision=decision, move=move, updates=updates,
                                  query=query, save=save, load=load)
        results.append(dict(remaining=remaining, forecast=forecast, arms=arms,
                            digest=content_digest(saved), checks=80 * len(names)))
    return results


def repeat_rejection(snapshot, keys):
    results = []
    trackers = {name: setup(snapshot) for name in ('reprobe', 'memo')}
    observations = {keys[2]: 8}
    for i in range(40):
        paired = {}
        for name in ('memo', 'reprobe')[::1 if i % 2 else -1]:
            tracker = trackers[name]
            if name == 'reprobe':
                # Control: discard only the derived record of a failed attempt.
                tracker.index['entries'][keys[2]].pop('witness_rejected_budget', None)
            report, cost = timed(lambda: tracker.rebalance_witness_caches(observations))
            assert not report['promoted'] and report['event_reads'] == 0
            paired[name] = dict(report=report, cost=cost)
        results.append(paired)
    return results


def setup_memory(snapshot):
    class TracedTracker(GroundingCorrectionTracker):
        def _rebuild(self):
            if self.buffered:
                # ID order preserves the allocation while selecting the
                # builder path that stages all count caches before admission.
                self._witness_order = tuple(sorted(self.state.structural_primitives))
            return super()._rebuild()

        def _capture(self):
            self.index_peak = tracemalloc.get_traced_memory()[1]
            super()._capture()

    results = []
    for cap in (0, 48 * 1024, 2 * 1024 * 1024):
        for repeat in range(5):
            for buffered in (False, True)[::1 if repeat % 2 == 0 else -1]:
                state = RisaState.from_dict(deepcopy(snapshot))
                state._primitive_grounding_total_lookup_budget = 4096
                TracedTracker.buffered = buffered
                tracemalloc.start()
                try:
                    tracker = TracedTracker(
                        state, incremental_supports=True, witness_count_min_supports=512,
                        witness_cache_budget_bytes=cap, witness_delta_guard=True)
                    retained, high = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()
                results.append(dict(cap=cap, buffered=buffered, retained=retained, peak=high,
                                    index_peak=tracker.index_peak,
                                    charged=tracker.index['witness_cache_bytes_used']))
    return results


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    snapshot, keys = fixture()
    result = dict(payback=payback(snapshot, keys), rejection=repeat_rejection(snapshot, keys),
                  setup=setup_memory(snapshot))
    args.output.write_text(json.dumps(result, indent=2) + '\n')
