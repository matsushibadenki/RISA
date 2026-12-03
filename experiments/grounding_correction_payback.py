"""Measure exact correction strategies over support fan-out and query counts."""
import argparse
from copy import deepcopy
import json
from pathlib import Path
import random
from tempfile import TemporaryDirectory

from experiments.grounding_frequency_evaluation import OPTIONS, event, query
from experiments.grounding_payback_evaluation import timed, content_digest
from risa.core.state import RisaState
from risa.engine.grounding_corrections import GroundingCorrectionTracker
from risa.engine.persistence import load_state, save_state
from risa.engine.primitive_grounding import build_primitive_grounding, grounding_payload_bytes
from risa.engine.runtime import train_events


ARMS = ('scan', 'full', 'partial', 'guarded')


def run(seed):
    rng = random.Random(seed)
    rows = []
    for width in (24, 64):
        base = RisaState()
        train_events(base, [event(p, k) for p in range(4) for k in range(width)], OPTIONS)
        snapshot = base.to_dict()
        for budget in (None, 4096):
            options = dict(total_lookup_budget_bytes=budget, measure_payload=False,
                           allocation_policy='id' if budget is None else 'frequency')
            for fanout in (0, 1, 2, 3, 4):
                groups = rng.sample(range(4), fanout)
                ids = [f'{p}-0' for p in groups]
                audit = [(p, k, v) for p in range(4) for k in (0, 1, width-1)
                         for v in range(3)]
                # Probe edited groups first, then cover all groups and variants.
                panel = [(p, 0, 0) for p in groups] + rng.sample(audit, len(audit))
                for count in (0, 1, 8, 32):
                    measurements = {}
                    expected = None
                    with TemporaryDirectory() as directory:
                        for arm in rng.sample(ARMS, len(ARMS)):
                            state = RisaState.from_dict(deepcopy(snapshot))
                            tracker = None
                            if arm in ('partial', 'guarded'):
                                state._primitive_grounding_total_lookup_budget = budget
                                state._primitive_grounding_allocation_policy = options['allocation_policy']
                                # Force scoped execution even at large fan-out to
                                # measure the crossover independently of the guard.
                                tracker, setup = timed(lambda: GroundingCorrectionTracker(
                                    state, max_fraction=1 if arm == 'partial' else 0.5))
                            elif arm == 'full':
                                _, setup = timed(lambda: build_primitive_grounding(state, **options))
                            else:
                                setup = dict(cpu=0, wall=0)

                            def edit():
                                for eid in ids:
                                    item = state.events_by_id[eid]
                                    item.target = item.actor
                                    item.target_roles = [*item.target_roles, 'corrected-target']

                            _, editing = timed(edit)
                            if tracker:
                                report, refresh = timed(lambda: tracker.refresh(ids))
                                expected_mode = 'noop' if not ids else 'partial'
                                if arm == 'guarded' and fanout > 2:
                                    expected_mode = 'full'
                                assert report['mode'] == expected_mode
                            elif arm == 'full' and ids:
                                index, refresh = timed(lambda: build_primitive_grounding(state, **options))
                                report = dict(event_reads=index['build_event_reads'])
                            else:
                                refresh = dict(cpu=0, wall=0)
                                report = dict(event_reads=0)

                            indexed = arm != 'scan'
                            answers, queries = timed(lambda: [
                                query(state, *case, indexed) for case in panel[:count]])
                            path = Path(directory) / arm
                            _, saving = timed(lambda: save_state(state, path))
                            restored, loading = timed(lambda: load_state(path))
                            saved = (path / 'state.json').read_bytes()
                            payload = state.to_dict()
                            assert restored.to_dict() == payload
                            reference = [query(state, *case, False) for case in audit]
                            assert [query(state, *case, indexed) for case in audit] == reference
                            assert [query(restored, *case, indexed) for case in audit] == reference
                            if expected is None:
                                expected = (payload, saved, reference, answers)
                            assert (payload, saved, reference, answers) == expected
                            if indexed and budget is not None:
                                assert state._primitive_grounding_index['lookup_bytes_used'] <= budget
                            measurements[arm] = dict(setup=setup, edit=editing, refresh=refresh,
                                                     query=queries, save=saving, load=loading,
                                                     event_reads=report['event_reads'])
                    rows.append(dict(width=width, budget=budget, fanout=fanout, queries=count,
                                     changed_ids=ids, saved_digest=content_digest(saved),
                                     measurements=measurements))
    return rows


def fallback_overhead():
    report = []
    for width in (24, 64):
        base = RisaState()
        train_events(base, [event(p, k) for p in range(4) for k in range(width)], OPTIONS)
        snapshot = base.to_dict()
        variants = ('reuse', 'recapture', 'eager_payload')
        trackers = {name: GroundingCorrectionTracker(RisaState.from_dict(deepcopy(snapshot)))
                    for name in variants}
        ids = [f'{p}-0' for p in range(4)]
        for iteration in range(40):
            costs = {}
            for offset in range(len(variants)):
                name = variants[(iteration + offset) % len(variants)]
                tracker = trackers[name]
                for eid in ids:
                    tracker.state.events_by_id[eid].target = 'shared' if iteration % 2 else 'other0'

                def refresh():
                    result = tracker.refresh(ids)
                    assert result['reason'] == 'wide_fanout'
                    if name == 'recapture':
                        tracker._capture()
                    elif name == 'eager_payload':
                        tracker.index['payload_bytes'] = grounding_payload_bytes(tracker.index)

                _, costs[name] = timed(refresh)
            assert all(t.reverse == trackers['reuse'].reverse for t in trackers.values())
            report.append(dict(width=width, costs=costs))
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('seed', type=int)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(dict(rows=run(args.seed), fallback=fallback_overhead()), indent=2) + '\n')
