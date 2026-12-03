"""Compare per-witness support counts with rebuilding large grounding entries."""
import argparse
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


def setup(state, budget, mode):
    state._primitive_grounding_total_lookup_budget = budget
    return GroundingCorrectionTracker(state, max_fraction=1, incremental_supports=True,
                                      witness_count_min_supports=1024 if mode == 'counts' else None)


def memory(snapshot, budget, mode, key):
    state = RisaState.from_dict(deepcopy(snapshot))
    tracemalloc.start()
    try:
        tracker = setup(state, budget, mode)
        retained, peak = tracemalloc.get_traced_memory()
        tracemalloc.reset_peak()
        state.structural_primitives[key].evidence_event_ids.remove('0-1')
        tracker.refresh([], support_link_changes={key: ([], ['0-1'])})
        after, update_peak = tracemalloc.get_traced_memory()
        return dict(retained=retained, setup_peak=peak, after_update=after,
                    update_peak=update_peak, update_extra_peak=update_peak-retained)
    finally:
        tracemalloc.stop()


def run():
    results = []
    for shape in ('repeated', 'diverse'):
        base = RisaState()
        train_events(base, [make_event(p, k) for p in range(4) for k in range(12)], OPTIONS)
        key = next(k for k, p in base.structural_primitives.items() if '0-0' in p.evidence_event_ids)
        heavy = [make_event(0, k) for k in range(1000, 5096)]
        if shape == 'repeated':
            for item in heavy:
                item.target = item.actor
                item.target_roles = ['t1-0']
        base.events_by_id.update((item.id, item) for item in heavy)
        base.structural_primitives[key].evidence_event_ids.update(item.id for item in heavy)
        unique = make_event(0, 99)
        missing = make_event(0, 100)
        base.events_by_id[unique.id] = unique
        snapshot = base.to_dict()
        modes = ('rebuild', 'counts')
        for budget in (0, 4096, None):
            states = {name: RisaState.from_dict(deepcopy(snapshot)) for name in modes}
            trackers, initialization = {}, {}
            for name in modes:
                trackers[name], initialization[name] = timed(lambda: setup(states[name], budget, name))
            memory_cost = {name: memory(snapshot, budget, name, key) for name in modes}
            init_rows = len(trackers['counts'].index['entries'][key]['rows'])
            steps = ('remove_one', 'add_unique', 'remove_last', 'add_missing',
                     'arrive', 'edit_event', 'delete_event', 'remove_missing')
            rows = []
            for number, step in enumerate(steps):
                expected = None
                measured = {}
                with TemporaryDirectory() as directory:
                    for name in modes[::1 if number % 2 == 0 else -1]:
                        state = states[name]
                        supports = state.structural_primitives[key].evidence_event_ids
                        added, removed, edited = [], [], []
                        if step == 'remove_one':
                            removed = ['0-1']
                        elif step == 'add_unique':
                            added = [unique.id]
                        elif step == 'remove_last':
                            removed = [unique.id]
                        elif step == 'add_missing':
                            added = [missing.id]
                        elif step == 'arrive':
                            state.events_by_id[missing.id] = deepcopy(missing)
                            edited = [missing.id]
                        elif step == 'edit_event':
                            state.events_by_id[missing.id].target = 'shared'
                            edited = [missing.id]
                        elif step == 'delete_event':
                            del state.events_by_id[missing.id]
                            edited = [missing.id]
                        else:
                            removed = [missing.id]
                        supports.difference_update(removed)
                        supports.update(added)
                        report, refresh = timed(lambda: trackers[name].refresh(
                            edited, support_link_changes={key: (added, removed)}))
                        assert report['mode'] == 'partial'
                        assert report['witness_delta_entries'] == (name == 'counts')
                        index = state._primitive_grounding_index
                        assert budget is None or index['lookup_bytes_used'] <= budget
                        assert (missing.id in index['missing_event_ids']) == (step in ('add_missing', 'delete_event'))
                        entry = index['entries'][key]
                        assert ('t99-0' in entry['targets']) == (step == 'add_unique')
                        assert ('t1-0' in entry['targets']) == (shape == 'repeated')
                        if name == 'counts':
                            assert sum(entry['witness_counts'].values()) == len(supports) - len(index['missing_event_ids'])
                        query, search = timed(lambda: panel(state, (0, 1, 2, 3), True))
                        assert query == panel(state, (0, 1, 2, 3), False)
                        folder = Path(directory) / name
                        _, save = timed(lambda: save_state(state, folder))
                        saved = (folder / 'state.json').read_bytes()
                        restored, load = timed(lambda: load_state(folder))
                        assert restored.to_dict() == state.to_dict()
                        assert panel(restored, (0, 1, 2, 3), True) == query
                        result = (saved, query, entry['rows'], entry['targets'])
                        if expected is None:
                            expected = result
                        assert result == expected
                        measured[name] = dict(refresh=refresh, query=search, save=save, load=load,
                                              report=report, lookup_bytes=index['lookup_bytes_used'])
                rows.append(dict(step=step, measured=measured, checks=160, digest=content_digest(saved)))
            results.append(dict(shape=shape, budget=budget, distinct_rows=init_rows,
                                initialization=initialization, memory=memory_cost, rows=rows))
    return results


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(run(), indent=2) + '\n')
