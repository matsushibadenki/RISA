"""Compare observed intermediate state with same-contract episode swaps."""
import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from experiments.compositional_holdout import training_episode
from experiments.grounding_representation_evaluation import grounding_proof, support_ids, timed
from risa.core.state import RisaState
from risa.engine import composer
from risa.engine.graph_builder import normalize_label
from risa.engine.persistence import load_state, save_state
from risa.engine.role_induction import effective_event_target_roles
from risa.engine.runtime import TrainingOptions, train_events

MANIFEST = Path(__file__).with_name('g3_episode_observation_manifest.json')


def fixture(spec, manifest):
    seed, rule = spec['seed'], spec['rule']
    events = [event for index in range(spec['training_episodes'])
              for event in training_episode(seed, rule, index)]
    cases, observations = [], {}
    for binding in manifest['bindings']:
        for pair in range(manifest['pairs_per_binding']):
            actor = f'heldout:{seed}:{binding}:{pair}'
            self_bound = binding == 'self'
            for ticket in manifest['tickets']:
                observed, donor = (f'{actor}:episode:{value}'
                                   for value in (ticket, 'b' if ticket == 'a' else 'a'))
                observations[observed] = ['staged', f'ticket_{ticket}']
                for goal in manifest['goals']:
                    cases.append(dict(observed=observed, donor=donor, actor=actor,
                        target=actor if self_bound else f'device:{actor}',
                        actor_roles=['autonomous' if self_bound else 'operator'],
                        target_roles=['self_unit' if self_bound else 'remote_unit'],
                        scope='episode', goal=f'done_{goal}',
                        expected=rule == 'independent' or ticket == goal))
    assert not {event.episode_id for event in events} & observations.keys()
    assert not {event.actor for event in events} & {case['actor'] for case in cases}
    indexed_cases = {(case['observed'], case['goal']): case for case in cases}
    for case in cases:
        other = indexed_cases[case['donor'], case['goal']]
        assert other['donor'] == case['observed']
        assert all(case[key] == other[key] for key in
                   ('actor', 'target', 'actor_roles', 'target_roles', 'goal'))
        assert observations[case['observed']] != observations[other['observed']]
    return events, cases, observations


def eager_target_matches(state, primitive, target_roles, diagnostics=None, indexed=False):
    """Reference for the previous materialized target-role union."""
    evidence_roles = {
        normalize_label(role)
        for event in composer._grounding_events(state, primitive, diagnostics)
        for role in effective_event_target_roles(event)
    }
    return not evidence_roles or bool(evidence_roles & {normalize_label(role) for role in target_roles})


def batch(state, cases, observations, arm, repeats, supports):
    results = []
    work = Counter()
    for _ in range(repeats):
        for case in cases:
            observation = case[arm]
            states = observations[observation]
            diagnostic = {}
            result = composer.compose_to_effect(state, 'bridge', case['goal'],
                actor=case['actor'], target=case['target'], actor_roles=case['actor_roles'],
                target_roles=case['target_roles'], start_states=states, start_variables={'energy': 2},
                max_steps=2, enable_candidate_concepts=False, search_diagnostics=diagnostic)
            results.append((result, observation, tuple(states), grounding_proof(state, result, case, supports)))
            work.update(diagnostic)
    return results, work


def lifecycle(events, cases, observations, arm, mode, directory, repeats):
    metrics = {}
    state = RisaState()
    timed(metrics, 'train', lambda: train_events(state, events,
          TrainingOptions(enable_metabolism=False, enable_replay=False)))
    supports = timed(metrics, 'evidence_prep', lambda: support_ids(state))
    matcher = eager_target_matches if mode == 'eager' else composer._primitive_target_role_matches
    with patch.object(composer, '_primitive_target_role_matches', matcher):
        before, work = timed(metrics, 'query',
                             lambda: batch(state, cases, observations, arm, repeats, supports))
        timed(metrics, 'save', lambda: save_state(state, directory))
        observation_path = directory / 'observations.json'
        timed(metrics, 'save_observations',
              lambda: observation_path.write_text(json.dumps(observations, sort_keys=True)))
        restored = timed(metrics, 'restore', lambda: load_state(directory))
        restored_observations = timed(metrics, 'restore_observations',
                                      lambda: json.loads(observation_path.read_text()))
        restored_supports = timed(metrics, 'restore_evidence_prep', lambda: support_ids(restored))
        after, _ = timed(metrics, 'query_after_restore',
                         lambda: batch(restored, cases, restored_observations, arm, repeats, restored_supports))
        encoded = (directory / 'state.json').read_bytes()
        timed(metrics, 'resave', lambda: save_state(restored, directory))
    assert before == after and supports == restored_supports
    assert state.to_dict() == restored.to_dict() and observations == restored_observations
    assert encoded == (directory / 'state.json').read_bytes() == (directory / 'state.json.bak').read_bytes()
    metrics['total'] = {clock: sum(stage[clock] for stage in metrics.values()) for clock in ('cpu', 'wall')}
    return before, metrics, work, (encoded, observation_path.read_bytes())


def evaluate():
    manifest = json.loads(MANIFEST.read_text())
    rows = []
    for spec in manifest['worlds']:
        events, cases, observations = fixture(spec, manifest)
        timings, scores, reads, baseline = [], {}, {}, {}
        saved = None
        reload_checks = mode_checks = 0
        with TemporaryDirectory() as tmp:
            for round_index in range(manifest['timing_rounds']):
                timing = {}
                policies = [(arm, mode) for arm in ('observed', 'donor') for mode in ('eager', 'stream')]
                if round_index % 2:
                    policies.reverse()
                for arm, mode in policies:
                    label = f'{arm}_{mode}'
                    outputs, timing[label], work, payloads = lifecycle(
                        events, cases, observations, arm, mode, Path(tmp) / f'{round_index}-{label}',
                        manifest['query_repeats'])
                    assert baseline.setdefault(arm, outputs) == outputs
                    saved = payloads if saved is None else saved
                    assert saved == payloads
                    if mode == 'stream':
                        mode_checks += len(outputs)
                    reload_checks += len(outputs)
                    if round_index == 0:
                        reads[label] = work['grounding_event_reads']
                        scores[arm] = dict(Counter(
                            'correct' if bool(out[0].primitive_ids) == case['expected']
                            else 'false_accept' if out[0].primitive_ids else 'false_reject'
                            for case, out in zip(cases, outputs)))
                timings.append(timing)
        observed, donor = baseline['observed'][:len(cases)], baseline['donor'][:len(cases)]
        rows.append(dict(spec=spec, queries=len(cases), scores=scores, reads=reads,
            result_changes=sum(a[0] != b[0] for a, b in zip(observed, donor)),
            observation_changes=sum(a[1:3] != b[1:3] for a, b in zip(observed, donor)),
            rule_evidence_changes=sum(a[3] != b[3] for a, b in zip(observed, donor)),
            mode_checks=mode_checks, reload_checks=reload_checks,
            digests=[sha256(payload).hexdigest() for payload in saved], timings=timings))
        print(f"Completed {spec['seed']}/{spec['rule']}", flush=True)
    return dict(manifest_sha256=sha256(MANIFEST.read_bytes()).hexdigest(), rows=rows)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(evaluate(), sort_keys=True, separators=(',', ':')) + '\n')
