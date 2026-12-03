"""Measure intermediate fan-out and explicit support-link records."""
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


def fixture():
    state = RisaState()
    train_events(state, [make_event(p, k) for p in range(32) for k in range(12)], OPTIONS)
    return state


def trackers_for(base, modes, budget):
    snapshots = base.to_dict()
    trackers = {}
    for mode in modes:
        state = RisaState.from_dict(deepcopy(snapshots))
        state._primitive_grounding_total_lookup_budget = budget
        trackers[mode] = GroundingCorrectionTracker(
            state, max_fraction=0 if mode == 'full' else 1, incremental_supports=True)
    return trackers


def measure(trackers, edit, refresh_args, order):
    expected = None
    results = {}
    selection = (0, 1, 8, 16, 24, 31)
    with TemporaryDirectory() as directory:
        for mode in order:
            tracker = trackers[mode]
            state = tracker.state
            _, editing = timed(lambda: edit(state))
            ids, kwargs = refresh_args(mode)
            refresh, timing = timed(lambda: tracker.refresh(ids, **kwargs))
            query, search = timed(lambda: panel(state, selection, True))
            assert query == panel(state, selection, False)
            folder = Path(directory) / mode
            _, saving = timed(lambda: save_state(state, folder))
            saved = (folder / 'state.json').read_bytes()
            restored, loading = timed(lambda: load_state(folder))
            assert restored.to_dict() == state.to_dict()
            assert panel(restored, selection, True) == query
            if expected is None:
                expected = saved, query
            assert expected == (saved, query)
            budget = tracker.index['total_lookup_budget_bytes']
            assert budget is None or tracker.index['lookup_bytes_used'] <= budget
            results[mode] = dict(refresh=refresh, edit=editing, timing=timing, query=search,
                                 save=saving, load=loading)
    return dict(results=results, digest=content_digest(saved), checks=120 * len(order))


def fanout():
    rows = []
    modes = ('full', 'partial')
    for distribution in ('balanced', 'concentrated'):
        base = fixture()
        owners = sorted(base.structural_primitives)
        if distribution == 'concentrated':
            # The first quarter share a large background support set.
            heavy = [make_event(0, k) for k in range(500, 628)]
            base.events_by_id.update((item.id, item) for item in heavy)
            for key in owners[:8]:
                base.structural_primitives[key].evidence_event_ids.update(item.id for item in heavy)
        groups = []
        for number, count in enumerate((8, 12, 16, 20, 24)):
            item = make_event(0, 800 + number * 2)
            base.events_by_id[item.id] = item
            # Distribute the corrected witness across heavy and light owners.
            chosen = owners[::2] + owners[1::2]
            for key in chosen[:count]:
                base.structural_primitives[key].evidence_event_ids.add(item.id)
            groups.append((item.id, count))
        total = sum(len(p.evidence_event_ids) for p in base.structural_primitives.values())
        for budget in (0, 4096, None):
            trackers = trackers_for(base, modes, budget)
            for number, (eid, count) in enumerate(groups):
                fraction = sum(len(p.evidence_event_ids) for p in base.structural_primitives.values()
                               if eid in p.evidence_event_ids) / total

                def edit(state):
                    state.events_by_id[eid].target = 'shared'

                row = measure(trackers, edit, lambda _: ([eid], dict(changed_support_ids=[])),
                              modes[::1 if number % 2 else -1])
                assert row['results']['full']['refresh']['mode'] == 'full'
                assert row['results']['partial']['refresh']['mode'] == 'partial'
                rows.append(dict(row, distribution=distribution, budget=budget, fanout=count,
                                 support_fraction=fraction))
    return rows


def links():
    base = fixture()
    key = next(k for k, p in base.structural_primitives.items() if '0-0' in p.evidence_event_ids)
    heavy = [make_event(0, k) for k in range(1000, 5096)]
    base.events_by_id.update((item.id, item) for item in heavy)
    base.structural_primitives[key].evidence_event_ids.update(item.id for item in heavy[:-1])
    modes = ('sets', 'links')
    trackers = trackers_for(base, modes, 4096)
    validation = []
    for repetition in range(40):
        costs = {}
        for mode in modes[::1 if repetition % 2 else -1]:
            kwargs = (dict(changed_support_ids=[key]) if mode == 'sets'
                      else dict(support_link_changes={key: ((), ())}))
            report, costs[mode] = timed(lambda: trackers[mode].refresh([], **kwargs))
            assert report['mode'] == 'noop'
        validation.append(costs)
    rows = []
    for repetition in range(4):
        old, new = ('0-0', heavy[-1].id)[::1 if repetition % 2 == 0 else -1]

        def edit(state):
            supports = state.structural_primitives[key].evidence_event_ids
            supports.remove(old)
            supports.add(new)

        def args(mode):
            return [], (dict(changed_support_ids=[key]) if mode == 'sets'
                        else dict(support_link_changes={key: ([new], [old])}))

        row = measure(trackers, edit, args, modes[::1 if repetition % 2 else -1])
        for costs in row['results'].values():
            report = costs['refresh']
            assert report['mode'] == 'partial'
            assert report['reverse_links_added'] == report['reverse_links_removed'] == 1
        assert row['results']['sets']['refresh']['event_reads'] == row['results']['links']['refresh']['event_reads']
        rows.append(row)
    return dict(rows=rows, validation=validation)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(dict(fanout=fanout(), links=links()), indent=2) + '\n')
