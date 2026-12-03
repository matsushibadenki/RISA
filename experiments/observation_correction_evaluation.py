"""Paired G3.4 replay of missing and corrected intermediate observations."""
import argparse
from collections import Counter
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from experiments.episode_observation_evaluation import fixture
from experiments.grounding_representation_evaluation import grounding_proof, support_ids, timed
from risa.core.state import RisaState
from risa.engine import episode_observation
from risa.engine.episode_observation import (
    EpisodeCompositionQuery, EpisodeObservationSearch, IntermediateObservation,
)
from risa.engine.persistence import load_state, save_state
from risa.engine.runtime import TrainingOptions, train_events

MANIFEST = Path(__file__).with_name('g3_observation_correction_manifest.json')
ARMS = ('current', 'full', 'scoped')


def phase_inputs(spec, round_index, source):
    ids = tuple(source)
    start = round_index % len(ids)
    edited = tuple(ids[(start + i) % len(ids)] for i in range(spec['changed']))
    initial = {key: IntermediateObservation(tuple(value)) for key, value in source.items()}
    missing = {key: IntermediateObservation(('staged',), complete=False) for key in edited}
    corrected = {key: IntermediateObservation(
        ('staged', 'ticket_b' if 'ticket_a' in source[key] else 'ticket_a')) for key in edited}
    phases = dict(initial=initial, missing=missing, corrected=corrected, unchanged={})
    return edited, phases


def batch(state, session, cases, queries, repeats, supports):
    outputs = []
    for _ in range(repeats):
        for case, query in zip(cases, queries):
            answer = session.query(case['observed'], query)
            proof = grounding_proof(state, answer.result, case, supports)
            outputs.append((answer, proof))
    return outputs


def snapshot(directory, observations, state, metrics, *, validation_cache=None):
    timed(metrics, 'save', lambda: save_state(state, directory, validation_cache=validation_cache))
    path = directory / 'observations.json'
    disk_observations = {key: asdict(value) for key, value in observations.items()}
    timed(metrics, 'save_observations',
          lambda: path.write_text(json.dumps(disk_observations, sort_keys=True), encoding='utf-8'))
    restored = timed(metrics, 'load', lambda: load_state(directory, validation_cache=validation_cache))
    payload = timed(metrics, 'load_observations', lambda: json.loads(path.read_text(encoding='utf-8')))
    restored_observations = {key: IntermediateObservation(tuple(value['states']), value['complete'])
                             for key, value in payload.items()}
    original = (directory / 'state.json').read_bytes()
    timed(metrics, 'resave', lambda: save_state(restored, directory, validation_cache=validation_cache))
    assert original == (directory / 'state.json').read_bytes() == (directory / 'state.json.bak').read_bytes()
    assert state.to_dict() == restored.to_dict()
    assert restored_observations == observations
    return restored, restored_observations, (original, path.read_bytes())


def prepare(state, capacity, observations):
    session = EpisodeObservationSearch(state, max_entries=capacity, enable_candidate_concepts=False)
    for key, value in observations.items():
        session.replace(key, value)
    return session, support_ids(state)


def lifecycle(events, cases, queries, phases, arm, repeats, directory):
    metrics, outputs, calls = {}, {}, {}
    state = RisaState()
    capacity = 0 if arm == 'current' else len(queries)
    timed(metrics, 'train', lambda: train_events(state, events,
          TrainingOptions(enable_metabolism=False, enable_replay=False)))
    session, supports = timed(metrics, 'prepare', lambda: prepare(state, capacity, {}))
    observations = {}
    planner_calls = 0
    compose = episode_observation.compose_to_effect

    def counted_compose(*args, **kwargs):
        nonlocal planner_calls
        planner_calls += 1
        return compose(*args, **kwargs)

    def apply(edits):
        if edits and arm == 'full':
            session.clear()
        for key, value in edits.items():
            session.replace(key, value)
        observations.update(edits)

    with patch.object(episode_observation, 'compose_to_effect', counted_compose):
        for phase, edits in phases.items():
            before = planner_calls
            timed(metrics, f'{phase}_update', lambda: apply(edits))
            outputs[phase] = timed(metrics, f'{phase}_query',
                                   lambda: batch(state, session, cases, queries, repeats, supports))
            calls[phase] = planner_calls - before
        restored, restored_observations, payloads = snapshot(directory, observations, state, metrics)
        cold, restored_supports = timed(metrics, 'prepare_after_load',
                                        lambda: prepare(restored, capacity, restored_observations))
        before = planner_calls
        after = timed(metrics, 'query_after_load',
                      lambda: batch(restored, cold, cases, queries, repeats, restored_supports))
        calls['after_load'] = planner_calls - before
    assert after == outputs['corrected'] == outputs['unchanged']
    metrics['total'] = {key: sum(stage[key] for stage in metrics.values()) for key in ('cpu', 'wall')}
    return outputs, payloads, metrics, calls


def scores(spec, cases, outputs, edited):
    counts = {}
    independent = spec['rule'] == 'independent'
    for phase, items in outputs.items():
        stage = Counter()
        for case, (answer, _) in zip(cases, items):
            changed = case['observed'] in edited
            if phase == 'missing' and not changed:
                continue
            expected = case['expected']
            if changed and not independent and phase in ('corrected', 'unchanged'):
                expected = not expected
            accepted = bool(answer.result.primitive_ids)
            stage['queries'] += 1
            stage['correct'] += not answer.needs_observation and accepted == expected
            stage['false_accepts'] += accepted and not expected
            stage['false_rejects'] += not answer.needs_observation and not accepted and expected
            stage['needs_observation'] += answer.needs_observation
        counts[phase] = dict(stage)
    return counts


def evaluate():
    manifest = json.loads(MANIFEST.read_text())
    rows = []
    for spec in manifest['worlds']:
        events, cases, source = fixture(dict(spec, episodes=spec['training_episodes']), manifest)
        assert spec['query_episodes'] == len(source)
        queries = [EpisodeCompositionQuery('bridge', c['goal'], c['actor'], c['target'],
                    tuple(c['actor_roles']), tuple(c['target_roles']), (('energy', 2),), 2) for c in cases]
        timings, reads, outcomes = [], [], []
        count = len(cases) * manifest['query_repeats']
        for i in range(manifest['timing_rounds']):
            edited, phases = phase_inputs(spec, i, source)
            assert tuple(phases) == tuple(manifest['phases'])
            timing, calls = {}, {}
            with TemporaryDirectory() as tmp:
                measured = {}
                for arm in ARMS if i % 2 == 0 else ARMS[::-1]:
                    measured[arm], saved, timing[arm], calls[arm] = lifecycle(
                        events, cases, queries, phases, arm, manifest['query_repeats'], Path(tmp) / arm)
                    if len(measured) == 1:
                        expected_bytes = saved
                    assert saved == expected_bytes
                assert measured['current'] == measured['full'] == measured['scoped']
                row = scores(spec, cases, measured['current'], edited)
                assert row['initial']['correct'] == row['corrected']['correct'] == len(cases)
                outcomes.append(row)
            timings.append(timing)
            reads.append(calls)
        rounds = manifest['timing_rounds']
        rows.append(dict(spec=spec, timings=timings, calls=reads, scores=outcomes,
                         corrected_exact_checks=count * rounds * 2,
                         reload_checks=count * rounds * len(ARMS)))
        print(f"Completed {spec['seed']}/{spec['rule']}", flush=True)
    return dict(manifest_sha256=sha256(MANIFEST.read_bytes()).hexdigest(), rows=rows)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(evaluate(), sort_keys=True, separators=(',', ':')) + '\n')
