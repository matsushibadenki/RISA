"""Measure retained witness budgets and payback across correction trajectories."""
import argparse
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from experiments.grounding_frequency_evaluation import OPTIONS
from experiments.grounding_payback_evaluation import content_digest, timed
from experiments.grounding_reverse_delta import make_event, panel
from risa.core.state import RisaState
from risa.engine.grounding_corrections import GroundingCorrectionTracker
from risa.engine.persistence import load_state, save_state
from risa.engine.runtime import train_events


POLICIES = (
    ('off', 0, False),
    ('96k_legacy', 96 * 1024, False),
    ('96k_delta', 96 * 1024, True),
    ('2m_legacy', 2 * 1024 * 1024, False),
    ('2m_delta', 2 * 1024 * 1024, True),
)


def make_fixture(shape):
    state = RisaState()
    train_events(state, [make_event(p, k) for p in range(4) for k in range(12)], OPTIONS)
    keys = {p: next(k for k, primitive in state.structural_primitives.items()
                    if f'{p}-0' in primitive.evidence_event_ids) for p in range(4)}
    for p, size in ((0, 2048), (1, 1024)):
        supports = state.structural_primitives[keys[p]].evidence_event_ids
        for k in range(1000, 1000 + size):
            item = make_event(p, k)
            if shape == 'repeated':
                item.target = item.actor
                item.target_roles = ['t1-0']
            state.events_by_id[item.id] = item
            supports.add(item.id)
    reserve = make_event(0, 99)
    shared = make_event(0, 100)
    state.events_by_id.update({reserve.id: reserve, shared.id: shared})
    for primitive in state.structural_primitives.values():
        primitive.evidence_event_ids.add(shared.id)
    state.structural_primitives[keys[2]].evidence_event_ids.add('1-0')
    return state.to_dict(), keys[0]


def edit(state, primary, pattern, step):
    if pattern == 'local':
        removed, added = ('0-0', '0-99') if step % 2 else ('0-99', '0-0')
        supports = state.structural_primitives[primary].evidence_event_ids
        supports.remove(removed)
        supports.add(added)
        return [], {primary: ([added], [removed])}
    eid = '1-0' if pattern == 'medium' else '0-100'
    item = state.events_by_id[eid]
    item.target = item.actor if step % 2 else 'corrected-target'
    return [eid], {}


def run():
    rows = []
    for shape in ('repeated', 'diverse'):
        snapshot, primary = make_fixture(shape)
        for pattern in ('local', 'medium', 'shared'):
            arms = {}
            for name, budget, guard in POLICIES:
                state = RisaState.from_dict(deepcopy(snapshot))
                state._primitive_grounding_total_lookup_budget = 4096

                def setup():
                    return GroundingCorrectionTracker(
                        state, incremental_supports=True, witness_count_min_supports=512,
                        witness_cache_budget_bytes=budget, witness_delta_guard=guard)

                tracker, timing = timed(setup)
                arms[name] = dict(tracker=tracker, setup=timing, budget=budget,
                                  initial_bytes=tracker.index['witness_cache_bytes_used'],
                                  initial_cached=sum('witness_counts' in e for e in tracker.index['entries'].values()),
                                  steps=[])
            for step in range(1, 13):
                expected = None
                checkpoint = {}
                names = list(arms)
                offset = step % len(names)
                with TemporaryDirectory() as directory:
                    for name in names[offset:] + names[:offset]:
                        arm = arms[name]
                        tracker = arm['tracker']
                        state = tracker.state
                        (ids, links), editing = timed(lambda: edit(state, primary, pattern, step))
                        report, update = timed(lambda: tracker.refresh(ids, support_link_changes=links))
                        index = tracker.index
                        charged = index['witness_cache_bytes_used']
                        assert charged == sum(e.get('witness_cache_bytes', 0)
                                              for e in index['entries'].values()) <= arm['budget']
                        assert index['lookup_bytes_used'] <= 4096
                        arm['steps'].append(dict(edit=editing, refresh=update, report=report, charged=charged))
                        if step not in (1, 4, 12):
                            continue
                        answers, query = timed(lambda: panel(state, (0, 1, 2, 3), True))
                        assert answers == panel(state, (0, 1, 2, 3), False)
                        path = Path(directory) / name
                        _, save = timed(lambda: save_state(state, path))
                        saved = (path / 'state.json').read_bytes()
                        loaded, load = timed(lambda: load_state(path))
                        assert loaded.to_dict() == state.to_dict()
                        assert panel(loaded, (0, 1, 2, 3), True) == answers
                        if expected is None:
                            expected = saved, answers
                        assert (saved, answers) == expected
                        checkpoint[name] = dict(
                            setup=arm['setup'], initial_bytes=arm['initial_bytes'],
                            initial_cached=arm['initial_cached'], steps=list(arm['steps']),
                            query=query, save=save, load=load)
                if checkpoint:
                    rows.append(dict(shape=shape, pattern=pattern, frequency=step, arms=checkpoint,
                                     digest=content_digest(saved), checks=80 * len(arms)))
    return rows


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(run(), indent=2) + '\n')
