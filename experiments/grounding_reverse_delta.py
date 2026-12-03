"""Compare recorded support deltas against conservative full rebuilds."""
import argparse
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from experiments.grounding_frequency_evaluation import OPTIONS, event
from experiments.grounding_payback_evaluation import timed, content_digest
from risa.core.state import RisaState
from risa.engine.composer import compose_to_effect
from risa.engine.grounding_corrections import GroundingCorrectionTracker
from risa.engine.persistence import load_state, save_state
from risa.engine.runtime import train_events


def make_event(p, k):
    item = event(0, k)
    item.id, item.action = f'{p}-{k}', f'go{p}'
    item.actor_roles = [f'a{p}']
    item.observed_effects = [f'done{p}']
    return item


def panel(state, primitive_ids, indexed):
    return [
        compose_to_effect(state, f'go{p}', f'done{p}', actor='new',
                          target='new' if same else 'other', actor_roles=[f'a{p}'],
                          target_roles=[f't{k}-0'], max_steps=1,
                          use_grounding_index=indexed)
        for p in primitive_ids for k in (0, 1, 11, 99, 100)
        for same in (False, True)
    ]


def run():
    results = []
    for size, shared_count in ((32, 16), (128, 64)):
        base = RisaState()
        train_events(base, [make_event(p, k) for p in range(size) for k in range(12)], OPTIONS)
        owners = sorted(base.structural_primitives.values(), key=lambda p: p.id)
        assert len(owners) == size
        hot_key = next(p.id for p in owners if '0-0' in p.evidence_event_ids)
        peer_key = next(p.id for p in owners if '1-0' in p.evidence_event_ids)
        shared = [make_event(0, 200 + k) for k in range(shared_count)]
        replacement = make_event(0, 99)
        missing = make_event(0, 100)
        base.events_by_id.update((e.id, e) for e in [*shared, replacement])
        for p in owners:
            p.evidence_event_ids.update(e.id for e in shared)
        snapshot = base.to_dict()
        for budget in (0, 4096, None):
            states = {name: RisaState.from_dict(deepcopy(snapshot)) for name in ('full', 'delta')}
            trackers = {}
            for name, state in states.items():
                state._primitive_grounding_total_lookup_budget = budget
                trackers[name] = GroundingCorrectionTracker(state, incremental_supports=name == 'delta')
            rows = []
            steps = ('add', 'remove', 'replace', 'missing_add', 'missing_share',
                     'missing_arrival', 'event_delete', 'missing_unshare',
                     'missing_remove', 'wide')
            for number, step in enumerate(steps):
                costs = {}
                expected = None
                for name in ('full', 'delta')[::1 if number % 2 == 0 else -1]:
                    state = states[name]
                    hot = state.structural_primitives[hot_key].evidence_event_ids
                    peer = state.structural_primitives[peer_key].evidence_event_ids
                    changed = [hot_key]
                    ids = []
                    if step == 'add':
                        hot.add(replacement.id)
                    elif step == 'remove':
                        hot.remove(replacement.id)
                    elif step == 'replace':
                        hot.remove('0-0')
                        hot.add(replacement.id)
                    elif step == 'missing_add':
                        hot.add(missing.id)
                    elif step == 'missing_share':
                        peer.add(missing.id)
                        changed = [peer_key]
                    elif step == 'missing_arrival':
                        state.events_by_id[missing.id] = deepcopy(missing)
                        changed, ids = [], [missing.id]
                    elif step == 'event_delete':
                        del state.events_by_id[missing.id]
                        changed, ids = [], [missing.id]
                    elif step == 'missing_unshare':
                        peer.remove(missing.id)
                        changed = [peer_key]
                    elif step == 'missing_remove':
                        hot.remove(missing.id)
                    elif step == 'wide':
                        state.events_by_id[shared[0].id].target = 'shared'
                        changed, ids = [], [shared[0].id]
                    report, refresh = timed(lambda: trackers[name].refresh(ids, changed_support_ids=changed))
                    assert report['mode'] == ('partial' if name == 'delta' and step != 'wide' else 'full')
                    index = state._primitive_grounding_index
                    assert budget is None or index['lookup_bytes_used'] <= budget
                    assert index['missing_event_ids'] == (
                        {missing.id} if step in ('missing_add', 'missing_share', 'event_delete',
                                                 'missing_unshare') else set())
                    assert index['support_counts'] == {k: len(p.evidence_event_ids)
                                                       for k, p in state.structural_primitives.items()}
                    for eid in (replacement.id, missing.id, '0-0', shared[0].id):
                        assert set(trackers[name].reverse.get(eid, ())) == {
                            k for k, p in state.structural_primitives.items() if eid in p.evidence_event_ids}
                    selection = (0, 1, size // 2, size - 1)
                    answers, search = timed(lambda: panel(state, selection, True))
                    assert answers == panel(state, selection, False)
                    with TemporaryDirectory() as folder:
                        _, save = timed(lambda: save_state(state, folder))
                        saved = (Path(folder) / 'state.json').read_bytes()
                        restored, load = timed(lambda: load_state(folder))
                        assert restored.to_dict() == state.to_dict()
                        assert panel(restored, selection, True) == answers
                    if expected is None:
                        expected = saved, answers
                    assert (saved, answers) == expected
                    costs[name] = dict(refresh=refresh, query=search, save=save, load=load, report=report,
                                       lookup_entries=sum(e['lookup'] is not None for e in index['entries'].values()))
                rows.append(dict(step=step, costs=costs, digest=content_digest(saved), comparisons=160))
            results.append(dict(primitives=size, shared=shared_count, budget=budget, rows=rows))
    return results


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(run(), indent=2) + '\n')
