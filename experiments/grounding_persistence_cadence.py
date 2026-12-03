"""Freeze correction/query/checkpoint cadence and separate persistence costs."""
import argparse
from contextlib import nullcontext
from copy import deepcopy
import cProfile
import json
from pathlib import Path
import pstats
from tempfile import TemporaryDirectory
from unittest.mock import patch

from experiments.grounding_cold_id_shared import setup, world
from experiments.grounding_payback_evaluation import content_digest, timed
from experiments.grounding_reverse_delta import panel
from risa.core.models import PredictionQuery
from risa.core.state import RisaState
from risa.engine import primitive_grounding as grounding
from risa.engine.composer import compose_to_effect
from risa.engine.persistence import SnapshotValidationCache, load_state, save_state
from risa.engine.predictor import predict_next_effect


WORLDS = ((1061, False), (1097, True))
CADENCES = (
    ('frequent_queries_low_save', 1, 16, 4, False),
    ('frequent_queries_high_save', 1, 16, 1, False),
    ('light_queries_low_save', 1, 2, 4, False),
    ('spaced_edits_high_save', 3, 16, 1, False),
    ('spaced_edits_low_save', 3, 16, 4, False),
    ('changed_rows', 1, 16, 4, True),
)
ARMS = ('baseline', 'reuse', 'cached', 'both')
ZERO = dict(cpu=0, wall=0)


def manifest():
    rows = []
    for seed, wide in WORLDS:
        for name, edit_every, queries, save_every, change_rows in CADENCES:
            windows = []
            for i in range(7):
                # For the changed-row control choose a Primitive which has a lookup.
                eid = ((('4-2000' if change_rows or i % 2 == 0 else '5-2200')
                        if i % edit_every == 0 else None))
                cases = [(p, k, same) for p in (2, 3, 4, 5)
                         for k in (0, 1, 11, 101, 102) for same in (False, True)]
                offset = (seed + 3 * i) % len(cases)
                windows.append(dict(event_id=eid, role_change=change_rows,
                                    queries=(cases[offset:] + cases[:offset])[:queries],
                                    checkpoint=i % save_every == 0 or i == 6))
            rows.append(dict(seed=seed, wide=wide, cadence=name, windows=windows))
    # Make the manifest compare identically before and after JSON encoding.
    return json.loads(json.dumps(dict(worlds=rows, lookup_budget=4096)))


def ask(state, p, k, same):
    return compose_to_effect(
        state, f'go{p}', f'done{p}', actor='new', target='new' if same else 'other',
        actor_roles=[f'a{p}'], target_roles=[f't{k}-0'], max_steps=1)


def apply(tracker, window):
    eid = window['event_id']
    if eid is None:
        return {}
    item = tracker.state.events_by_id[eid]
    if window['role_change']:
        item.target_roles = ['t102-0'] if item.target_roles == ['t101-0'] else ['t101-0']
    else:
        item.target = 'other' if item.target == item.actor else item.actor
    return tracker.refresh([eid], support_link_changes={})


def restore_evidence(state):
    return [predict_next_effect(state, PredictionQuery(actor='shared', action=f'go{p}'))
            for p in (2, 3, 4, 5)]


def evaluate(row, snapshot):
    trackers, startup = {}, {}
    for name in ARMS:
        trackers[name], startup[name] = timed(lambda: setup(snapshot))
    caches = {name: SnapshotValidationCache() if name in ('cached', 'both') else None
              for name in ARMS}
    result = []
    selection = (2, 3, 4, 5)
    with TemporaryDirectory() as directory:
        for i, window in enumerate(row['windows']):
            expected = None
            recorded = {}
            offset = (row['seed'] + i) % len(ARMS)
            for name in ARMS[offset:] + ARMS[:offset]:
                tracker = trackers[name]
                ablation = (patch.object(grounding, '_reusable_lookup', new=lambda *args: False)
                            if name in ('baseline', 'cached') else nullcontext())
                with ablation:
                    refresh, edit = timed(lambda: apply(tracker, window))
                state = tracker.state
                assert tracker.index['lookup_bytes_used'] <= 4096
                query, query_cost = timed(lambda: [ask(state, *q) for q in window['queries']])
                complete = panel(state, selection, True)
                snapshot_bytes = backup_bytes = restored_snapshot = restored_answers = evidence = None
                save_profile, load_profile = {}, {}
                save = load = first_index = ZERO
                if window['checkpoint']:
                    path = Path(directory) / name
                    _, save = timed(lambda: save_state(
                        state, path, validation_cache=caches[name], profile=save_profile))
                    snapshot_bytes = (path / 'state.json').read_bytes()
                    if (path / 'state.json.bak').exists():
                        backup_bytes = (path / 'state.json.bak').read_bytes()
                    restored, load = timed(lambda: load_state(path, profile=load_profile))
                    restored_snapshot = restored.to_dict()
                    assert restored_snapshot == state.to_dict()
                    _, first_index = timed(lambda: grounding.build_primitive_grounding(
                        restored, total_lookup_budget_bytes=4096, measure_payload=False))
                    restored_answers = panel(restored, selection, True)
                    assert restored_answers == complete
                    assert [ask(restored, *q) for q in window['queries']] == query
                    evidence = restore_evidence(restored)
                proof = (complete, query, snapshot_bytes, backup_bytes,
                         restored_snapshot, restored_answers, evidence)
                if expected is None:
                    expected = proof
                assert proof == expected
                recorded[name] = dict(refresh=refresh, edit=edit, query=query_cost,
                                      save=save, load=load, first_index=first_index,
                                      save_profile=save_profile, load_profile=load_profile)
            assert complete == panel(trackers['baseline'].state, selection, False)
            result.append(dict(
                arms=recorded, saved=content_digest(snapshot_bytes) if snapshot_bytes else None,
                backup=content_digest(backup_bytes) if backup_bytes else None,
                checks=len(ARMS) * (40 + len(window['queries']) +
                                   (44 + len(window['queries']) if window['checkpoint'] else 0))))
    return dict(seed=row['seed'], cadence=row['cadence'], startup=startup, windows=result)


def restore_profile(snapshot):
    encoded = json.dumps(snapshot, sort_keys=True, separators=(',', ':'))
    profiler = cProfile.Profile()
    parsed = json.loads(encoded)
    profiler.runcall(RisaState.from_dict, parsed)
    names = {'from_dict', 'rebuild_event_order', 'index_event_evidence',
             'rebuild_prediction_indexes', 'discover_unnamed_candidates',
             'rebuild_candidate_inference_index', 'apply_persisted_readout_compaction'}
    return [dict(file=Path(filename).name, function=name, calls=nc, cumulative=ct)
            for (filename, _, name), (_, nc, _, ct, _) in pstats.Stats(profiler).stats.items()
            if name in names]


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--manifest', type=Path, required=True)
    args = parser.parse_args()
    settings = manifest()
    if args.manifest.exists():
        assert json.loads(args.manifest.read_text()) == settings
    else:
        args.manifest.write_text(json.dumps(settings, indent=2) + '\n')
    snapshots = {seed: world(seed, wide) for seed, wide in WORLDS}
    rows = []
    for row in settings['worlds']:
        rows.append(evaluate(row, snapshots[row['seed']]))
        print(f"completed world={row['seed']} cadence={row['cadence']}", flush=True)
    profiles = {seed: restore_profile(snapshot) for seed, snapshot in snapshots.items()}
    args.output.write_text(json.dumps(dict(rows=rows, restore_profiles=profiles),
                                      separators=(',', ':'))+'\n')
