"""Compare bounded admission policies on fixed sparse-reuse query streams."""
import argparse
from collections import Counter
from copy import deepcopy
import gc
from hashlib import sha256
import json
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
import tracemalloc
from unittest.mock import patch

from experiments.grounding_representation_evaluation import support_ids, timed
from experiments.observation_cache_cadence import fixture, proof_panel
from experiments.observation_correction_evaluation import snapshot
from risa.core.state import RisaState
from risa.engine import episode_observation
from risa.engine.episode_observation import EpisodeCompositionQuery, EpisodeObservationSearch, IntermediateObservation
from risa.engine.persistence import SnapshotValidationCache
from risa.engine.runtime import TrainingOptions, train_events

MANIFEST = Path(__file__).with_name('g3_observation_cache_admission_manifest.json')
ARMS = ('current', 'immediate', 'deferred')


def plan(spec, manifest):
    events, _, _ = fixture(spec)
    observations, queries = {}, {}
    for i in range(spec['observations']):
        key = f"holdout:{spec['seed']}:{i}"
        ticket = ('a', 'b')[i % 2]
        group = i % spec['groups']
        observations[key] = IntermediateObservation(('staged', f'ticket_{ticket}'))
        queries[key] = EpisodeCompositionQuery(f'g{group}_bridge', f'done_{ticket}', key,
            f'device:{key}', ('operator',), ('remote_unit',), (('energy', 2),), 2)
    hot = list(queries)[:2]
    cold = list(queries)[2:]
    Random(spec['seed']).shuffle(cold)
    per_window = manifest['queries_per_window'] - manifest['hot_queries_per_window']

    def requests(window):
        return ([hot[window % len(hot)]] * manifest['hot_queries_per_window']
                + [cold[(window * per_window + i) % len(cold)] for i in range(per_window)])

    updates = {}
    for window in range(manifest['windows']):
        if (window + 1) % spec['correction_every'] == 0:
            start = window * manifest['corrected_observations']
            updates[window] = [cold[(start + i) % len(cold)]
                               for i in range(manifest['corrected_observations'])]
    streams = [requests(i) for i in range(manifest['windows'] + manifest['cold_prefix_windows'])]
    return events, observations, queries, streams, updates


def search_for(state, observations, spec, arm):
    search = EpisodeObservationSearch(state, enable_candidate_concepts=False, track_rule_dependencies=True,
        max_entries=0 if arm == 'current' else spec['observations'],
        cache_budget_bytes=spec['budget_bytes'], defer_admission=arm == 'deferred')
    for key, value in observations.items():
        search.replace(key, value)
    return search


def update(search, observations, ids):
    for key in ids:
        old = observations[key]
        states = ('staged', 'ticket_b' if 'ticket_a' in old.states else 'ticket_a')
        observations[key] = IntermediateObservation(states)
        search.replace(key, observations[key])


def run_queries(state, search, queries, ids, supports):
    # Keep duplicates and their original ordering in the measured stream.
    return [proof_panel(state, search, {key: (queries[key],)}, supports)[0] for key in ids]


def lifecycle(spec, manifest, initial_state, workload, arm, directory):
    initial_observations, queries, streams, updates = workload
    state = deepcopy(initial_state)
    observations = initial_observations.copy()
    metrics, outputs, cold, saved = {}, [], [], []
    peak_charge = peak_results = peak_markers = 0
    search, supports = timed(metrics, 'setup', lambda: (
        search_for(state, observations, spec, arm), support_ids(state)))
    validation_cache = SnapshotValidationCache()
    work = Counter()
    phase = ''
    compose = episode_observation.compose_to_effect

    def counted(*args, **kwargs):
        work[phase] += 1
        return compose(*args, **kwargs)

    def measure_charge():
        nonlocal peak_charge, peak_results, peak_markers
        results, markers, result_bytes, marker_bytes = search.cache_accounting
        amount = result_bytes + marker_bytes
        assert amount <= spec['budget_bytes']
        peak_charge = max(peak_charge, amount)
        peak_results = max(peak_results, results)
        peak_markers = max(peak_markers, markers)

    with patch.object(episode_observation, 'compose_to_effect', counted):
        for i in range(manifest['windows']):
            phase = f'window_{i}'
            timed(metrics, f'{phase}_correction', lambda: update(search, observations, updates.get(i, ())))
            panel = timed(metrics, phase, lambda: run_queries(state, search, queries, streams[i], supports))
            outputs.append(panel)
            measure_charge()
            if (i + 1) % manifest['save_every']:
                continue
            stages = {}
            restored, restored_observations, payload = snapshot(directory / phase, observations, state, stages,
                                                               validation_cache=validation_cache)
            metrics.update({f'{phase}_{key}': value for key, value in stages.items()})
            saved.append(payload)
            reference = search_for(state, observations, spec, 'current')
            before_load = state
            state, observations = restored, restored_observations
            fresh = {}
            search, restored_supports = timed(fresh, 'setup', lambda: (
                search_for(state, observations, spec, arm), support_ids(state)))
            phase = f'{phase}_cold'
            for j in range(manifest['cold_prefix_windows']):
                ids = streams[i + j + 1]
                restored_panel = timed(fresh, str(j), lambda: run_queries(
                    state, search, queries, ids, restored_supports))
                with patch.object(episode_observation, 'compose_to_effect', compose):
                    assert restored_panel == run_queries(before_load, reference, queries, ids, supports)
                measure_charge()
            supports = restored_supports
            metrics.update({f'{phase}_{key}': value for key, value in fresh.items()})
            cold.append(fresh)
    metrics['total'] = {clock: sum(stage[clock] for stage in metrics.values()) for clock in ('cpu', 'wall')}
    return (outputs, saved), dict(metrics=metrics, cold=cold, planner_calls=dict(work),
        peak_sampled_charge=peak_charge, peak_sampled_results=peak_results, peak_sampled_markers=peak_markers)


def traced_retention(spec, manifest, state, workload, arm):
    initial, queries, streams, edits = workload
    observations = initial.copy()
    search = search_for(state, observations, spec, arm)
    supports = support_ids(state)
    gc.collect()
    tracemalloc.start()
    try:
        for i in range(manifest['save_every']):
            update(search, observations, edits.get(i, ()))
            run_queries(state, search, queries, streams[i], supports)
        gc.collect()
        before = tracemalloc.get_traced_memory()[0]
        search.clear()
        gc.collect()
        return tracemalloc.get_traced_memory()[0], before
    finally:
        tracemalloc.stop()


def evaluate():
    manifest = json.loads(MANIFEST.read_text())
    rows = []
    for spec in manifest['worlds']:
        events, *workload = plan(spec, manifest)
        state = train_events(RisaState(), events, TrainingOptions(enable_metabolism=False, enable_replay=False))
        retention = {arm: traced_retention(spec, manifest, state, workload, arm) for arm in ARMS}
        observations, queries, streams, edits = workload
        assert not {event.actor for event in events} & observations.keys()
        runs = []
        for i in range(manifest['rounds']):
            row = {}
            with TemporaryDirectory() as directory:
                expected = None
                for arm in ARMS if i % 2 == 0 else reversed(ARMS):
                    output, row[arm] = lifecycle(spec, manifest, state, workload, arm, Path(directory) / arm)
                    if expected is None:
                        expected = output
                    assert output == expected
            runs.append(row)
        rows.append(dict(spec=spec, runs=runs, retention_after_prefix=retention,
                         distinct_queries=len(set(key for ids in streams[:manifest['windows']] for key in ids))))
        print(spec['seed'], flush=True)
    return dict(manifest_sha256=sha256(MANIFEST.read_bytes()).hexdigest(), rows=rows)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(evaluate(), sort_keys=True, separators=(',', ':')) + '\n')
