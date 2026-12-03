"""Measure cache payback after cold load and simultaneous local corrections."""
import argparse
from collections import Counter
from copy import deepcopy
from dataclasses import replace
import gc
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import tracemalloc
from unittest.mock import patch

from experiments.compositional_holdout import training_episode
from experiments.grounding_representation_evaluation import grounding_proof, support_ids, timed
from experiments.observation_correction_evaluation import snapshot
from risa.core.state import RisaState
from risa.engine import episode_observation
from risa.engine.episode_observation import EpisodeCompositionQuery, EpisodeObservationSearch, IntermediateObservation
from risa.engine.persistence import SnapshotValidationCache
from risa.engine.runtime import TrainingOptions, train_events

MANIFEST = Path(__file__).with_name('g3_observation_cache_cadence_manifest.json')
ARMS = ('current', 'full', 'scoped')


def fixture(spec):
    events, observations, queries = [], {}, {}
    for group in range(spec['groups']):
        prefix = f'g{group}_'
        for i in range(spec['training_episodes']):
            for event in training_episode(spec['seed'] + group, 'coupled', i):
                events.append(replace(event, action=prefix + event.action))
        for ticket in ('a', 'b'):
            actor = f"heldout:{spec['seed']}:{group}:{ticket}"
            observations[actor] = IntermediateObservation(('staged', f'ticket_{ticket}'))
            queries[actor] = tuple(EpisodeCompositionQuery(
                prefix + 'bridge', f'done_{goal}', actor, f'device:{actor}',
                ('operator',), ('remote_unit',), (('energy', 2),), 2) for goal in ('a', 'b'))
    return events, observations, queries


def configure(state, observations, arm, count):
    search = EpisodeObservationSearch(state, max_entries=count if arm != 'current' else 0,
                                      enable_candidate_concepts=False, track_rule_dependencies=arm == 'scoped')
    for key, observation in observations.items():
        search.replace(key, observation)
    return search


def corrections(state, observations, search, originals, spec, window, arm):
    changed = []
    for group in range(spec['changed_groups']):
        action = f'g{group}_finish_a'
        for key, original in originals[action]:
            old = state.structural_primitives[key]
            if window % 2:
                rule = replace(original, input_state_conditions=
                               (original.input_state_conditions - {'state:ticket_a'}) | {'state:ticket_b'},
                               evidence_event_ids=original.evidence_event_ids - {min(original.evidence_event_ids)})
            else:
                rule = original
            state.structural_primitives[key] = rule
            changed.extend((old, rule))
        actor = f"heldout:{spec['seed']}:{group}:a"
        observations[actor] = IntermediateObservation(('staged', 'ticket_b' if window % 2 else 'ticket_a'))
        search.replace(actor, observations[actor])
    if arm == 'full':
        search.clear()
    elif arm == 'scoped':
        search.invalidate_rules(changed)


def proof_panel(state, search, queries, supports):
    answers = []
    for key, panel in queries.items():
        for query in panel:
            answer = search.query(key, query)
            binding = dict(actor=query.actor, target=query.target, actor_roles=query.actor_roles,
                           target_roles=query.target_roles, scope='episode')
            answers.append((answer, grounding_proof(state, answer.result, binding, supports)))
    return answers


def lifecycle(spec, initial_state, observations, queries, sweeps, interval, windows, arm, directory):
    metrics = {}
    state = deepcopy(initial_state)
    observations = observations.copy()
    validation_cache = SnapshotValidationCache()
    count = sum(map(len, queries.values()))
    search = timed(metrics, 'setup', lambda: configure(state, observations, arm, count))
    originals = {f'g{g}_finish_a': [(k, p) for k, p in state.structural_primitives.items()
                 if f'process:g{g}_finish_a' in p.input_conditions] for g in range(spec['changed_groups'])}
    assert all(originals.values())
    results, saved, cold_timings, planner_calls = [], [], [], Counter()
    phase = 'warmup'
    compose = episode_observation.compose_to_effect

    def counted(*args, **kwargs):
        planner_calls[phase] += 1
        return compose(*args, **kwargs)

    with patch.object(episode_observation, 'compose_to_effect', counted):
        initial = timed(metrics, phase, lambda: proof_panel(state, search, queries, support_ids(state)))
        for window in range(1, windows + 1):
            phase = f'window_{window}'
            def update():
                corrections(state, observations, search, originals, spec, window, arm)
                return support_ids(state)
            supports = timed(metrics, f'{phase}_update', update)
            panels = timed(metrics, phase, lambda: [
                proof_panel(state, search, queries, supports) for _ in range(sweeps)])
            assert all(panel == panels[0] for panel in panels)
            if window == 1:
                assert panels[0] != initial and any(a[1] != b[1] for a, b in zip(panels[0], initial))
            results.append(panels[0])
            if window % interval:
                continue
            phases = {}
            state, observations, payload = snapshot(directory / phase, observations, state, phases,
                                                   validation_cache=validation_cache)
            saved.append(payload)
            search, supports = timed(phases, 'setup', lambda: (
                configure(state, observations, arm, count), support_ids(state)))
            phase = f'{phase}_cold'
            cold = {}
            for sweep in range(sweeps):
                assert timed(cold, str(sweep + 1), lambda: proof_panel(
                    state, search, queries, supports)) == panels[0]
            cold_timings.append(dict(setup=phases['setup'], sweeps=cold))
            metrics.update({f'{phase}_{name}': value for name, value in (phases | cold).items()})
    metrics['total'] = {k: sum(stage[k] for stage in metrics.values()) for k in ('cpu', 'wall')}
    return (results, saved), metrics, dict(planner_calls), cold_timings


def retained(state, observations, queries, arm):
    supports = support_ids(state)
    search = configure(state, observations, arm, sum(map(len, queries.values())))
    gc.collect()
    tracemalloc.start()
    try:
        proof_panel(state, search, queries, supports)
        gc.collect()
        warm = tracemalloc.get_traced_memory()[0]
        search.clear()
        gc.collect()
        return warm - tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()


def evaluate():
    manifest = json.loads(MANIFEST.read_text())
    rows = []
    for spec in manifest['worlds']:
        events, observations, queries = fixture(spec)
        state = train_events(RisaState(), events, TrainingOptions(enable_metabolism=False, enable_replay=False))
        memory = {arm: retained(state, observations, queries, arm) for arm in ARMS}
        for interval in manifest['save_intervals']:
            for sweeps in manifest['query_sweeps']:
                timings, cold, calls = [], [], []
                for i in range(manifest['rounds']):
                    timing, reload, work = {}, {}, {}
                    with TemporaryDirectory() as root:
                        expected = None
                        for arm in ARMS if i % 2 == 0 else reversed(ARMS):
                            output, timing[arm], work[arm], reload[arm] = lifecycle(
                                spec, state, observations, queries, sweeps, interval, manifest['windows'], arm, Path(root) / arm)
                            if expected is None:
                                expected = output
                            assert output == expected
                    timings.append(timing)
                    cold.append(reload)
                    calls.append(work)
                rows.append(dict(spec=spec, interval=interval, sweeps=sweeps, timings=timings,
                                 cold=cold, calls=calls, retained_bytes=memory))
                print(spec['seed'], interval, sweeps, flush=True)
    return dict(manifest_sha256=sha256(MANIFEST.read_bytes()).hexdigest(), rows=rows)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(evaluate(), sort_keys=True, separators=(',', ':')) + '\n')
