"""Compare second-use cache replacement with fixed incumbents after a hotspot shift."""
import argparse
from collections import Counter
from copy import deepcopy
from hashlib import sha256
import gc
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import process_time, perf_counter
import tracemalloc
from unittest.mock import patch

from experiments.grounding_representation_evaluation import support_ids, timed
from experiments.observation_cache_admission import run_queries
from experiments.observation_cache_cadence import fixture
from experiments.observation_correction_evaluation import snapshot
from risa.core.state import RisaState
from risa.engine import episode_observation
from risa.engine.episode_observation import EpisodeCompositionQuery, EpisodeObservationSearch, IntermediateObservation
from risa.engine.persistence import SnapshotValidationCache
from risa.engine.runtime import TrainingOptions, train_events

MANIFEST = Path(__file__).with_name('g3_observation_cache_replacement_manifest.json')
ARMS = ('uncached', 'deferred', 'replacement')


def workload(spec, manifest):
    events, _, _ = fixture(spec)
    observations, queries = {}, {}
    for i in range(spec['observations']):
        key = f"heldout:{spec['seed']}:{i:02d}"
        ticket = ('a', 'b')[i % 2]
        observations[key] = IntermediateObservation(('staged', f'ticket_{ticket}'))
        queries[key] = EpisodeCompositionQuery(f"g{i % spec['groups']}_bridge",
            f'done_{ticket}', key, f'device:{key}', ('operator',), ('remote_unit',), (('energy', 2),), 2)
    ids = list(queries)
    n = manifest['shift_hot_keys']
    length = manifest['requests_per_window']
    before = ids[:n]
    moved = ids[12:12 + spec.get('pressure_keys', n)]

    def requests(hot, window):
        cold = ids[24:]
        if hot == moved and spec.get('pattern') == 'cycle':
            return [hot[i % len(hot)] for i in range(length)]
        if hot == moved and spec.get('pattern') == 'skew':
            head, tail = hot[:n], hot[n:]
            return [tail[(window + i // 4) % len(tail)] if i % 4 == 3 else head[i % n]
                    for i in range(length)]
        return [hot[i % n] for i in range(length - n)] + [cold[(window * n + i) % len(cold)] for i in range(n)]

    # Repeat more distinct incumbents than either cache can hold. The remainder
    # of the warmup returns to the small original hot set.
    fill = [key for key in ids[:9] for _ in range(2)]
    fill += [before[i % n] for i in range(length - len(fill))]
    streams = [fill] + [requests(before, i) for i in range(1, manifest['warm_windows'])]
    for i in range(spec['shift_windows'] + spec['return_windows']):
        streams.append(requests(moved if i < spec['shift_windows'] else before, i))
    last = before if spec['return_windows'] else moved
    cold = [requests(last, i) for i in range(manifest['cold_prefixes'])]
    assert not {event.actor for event in events} & observations.keys()
    return events, observations, queries, streams, cold


def configure(state, spec, observations, arm):
    search = EpisodeObservationSearch(state, max_entries=0 if arm == 'uncached' else len(observations),
        enable_candidate_concepts=False, track_rule_dependencies=True, cache_budget_bytes=spec['budget_bytes'],
        defer_admission=arm != 'uncached', replace_on_reuse=arm in ('replacement', 'guarded'),
        replacement_min_uses=spec.get('replacement_min_uses', 2) if arm == 'guarded' else 2)
    for key, value in observations.items():
        search.replace(key, value)
    return search


def lifecycle(initial, spec, data, arm, directory, warm_windows):
    observations, queries, streams, cold = data
    state = deepcopy(initial)
    metrics, work, accounting, outputs = {}, Counter(), {}, []
    support = support_ids(state)
    search = timed(metrics, 'setup', lambda: configure(state, spec, observations, arm))
    compose = episode_observation.compose_to_effect
    remove = EpisodeObservationSearch._remove_result
    phase = 'setup'

    def counted(*args, **kwargs):
        work[f'{phase}:planner'] += 1
        return compose(*args, **kwargs)

    with patch.object(episode_observation, 'compose_to_effect', counted):
        for i, ids in enumerate(streams):
            phase = f'window_{i}'
            outputs.append(timed(metrics, phase, lambda: run_queries(state, search, queries, ids, support)))
            accounting[phase] = search.cache_accounting
        restored, restored_observations, payload = snapshot(
            directory, observations, state, metrics, validation_cache=SnapshotValidationCache())
        reference = configure(state, spec, observations, 'uncached')
        search = timed(metrics, 'cold_setup', lambda: configure(restored, spec, restored_observations, arm))
        restored_support = timed(metrics, 'cold_evidence', lambda: support_ids(restored))
        for i, ids in enumerate(cold):
            phase = f'cold_{i}'
            actual = timed(metrics, phase, lambda: run_queries(restored, search, queries, ids, restored_support))
            with patch.object(episode_observation, 'compose_to_effect', compose):
                assert actual == run_queries(state, reference, queries, ids, support)
            accounting[phase] = search.cache_accounting
    assert all(result_bytes + marker_bytes <= spec['budget_bytes']
               for _, _, result_bytes, marker_bytes in accounting.values())
    metrics['total'] = {clock: sum(stage[clock] for stage in metrics.values()) for clock in ('cpu', 'wall')}

    # Replay the same query sequence for isolated planner and removal CPU.
    # Measuring every call here keeps those timers out of lifecycle totals.
    eviction = dict(count=0, cpu=0.0, wall=0.0)
    recompute = dict(count=0, cpu=0.0, wall=0.0)
    search = configure(state, spec, observations, arm)

    def record(counter, callback, *args, **kwargs):
        cpu, wall = process_time(), perf_counter()
        result = callback(*args, **kwargs)
        if phase >= warm_windows:
            counter['cpu'] += process_time() - cpu
            counter['wall'] += perf_counter() - wall
            counter['count'] += 1
        return result

    def timed_remove(*args):
        return record(eviction, remove, *args)

    def timed_compose(*args, **kwargs):
        return record(recompute, compose, *args, **kwargs)

    with patch.object(EpisodeObservationSearch, '_remove_result', timed_remove), patch.object(
            episode_observation, 'compose_to_effect', timed_compose):
        for phase, ids in enumerate(streams):
            run_queries(state, search, queries, ids, support)
    return (outputs, payload), dict(metrics=metrics, calls=dict(work), accounting=accounting,
                                    eviction=eviction, recompute=recompute)


def retained(initial, spec, data, arm, warm_windows):
    observations, queries, streams, _ = data
    support = support_ids(initial)
    search = configure(initial, spec, observations, arm)
    gc.collect()
    tracemalloc.start()
    try:
        for ids in streams[:warm_windows + 1]:
            run_queries(initial, search, queries, ids, support)
        gc.collect()
        warm = tracemalloc.get_traced_memory()[0]
        search.clear()
        gc.collect()
        return warm - tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()


def evaluate(manifest_path=MANIFEST):
    manifest = json.loads(manifest_path.read_text())
    rows = []
    for spec in manifest['worlds']:
        arms = ARMS if 'pressure_keys' not in spec else ('uncached', 'replacement', 'guarded')
        if 'pressure_keys' in spec:
            spec = dict(spec, replacement_min_uses=manifest['replacement_min_uses'])
        events, *data = workload(spec, manifest)
        initial = train_events(RisaState(), events, TrainingOptions(enable_metabolism=False, enable_replay=False))
        warm = manifest['warm_windows']
        memory = {arm: retained(initial, spec, data, arm, warm) for arm in arms}
        runs = []
        for i in range(manifest['rounds']):
            row, expected = {}, None
            with TemporaryDirectory() as directory:
                for arm in arms if i % 2 == 0 else reversed(arms):
                    outputs, row[arm] = lifecycle(initial, spec, data, arm, Path(directory) / arm, warm)
                    if expected is None:
                        expected = outputs
                    assert outputs == expected
            for arm in arms[1:]:
                assert 0 < row[arm]['accounting'][f'window_{warm - 1}'][0] < 9
                if 'pressure_keys' in spec:
                    assert all(count < spec['pressure_keys']
                               for count, _, _, _ in row[arm]['accounting'].values())
            assert row['replacement']['eviction']['count'] > 0
            runs.append(row)
        rows.append(dict(spec=spec, runs=runs, retained_bytes=memory))
        print(spec['seed'], flush=True)
    return dict(manifest_sha256=sha256(manifest_path.read_bytes()).hexdigest(), rows=rows)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--manifest', type=Path, default=MANIFEST)
    args = parser.parse_args()
    args.output.write_text(json.dumps(evaluate(args.manifest), sort_keys=True, separators=(',', ':')) + '\n')
