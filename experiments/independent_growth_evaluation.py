"""G3.4 fixed independent growth panels with one native planner."""
import argparse
from collections import Counter
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import process_time

from experiments.compositional_holdout import heldout_cases, training_episode
from experiments.temporal_candidate_evaluation import _paired_bootstrap_interval
from risa.core.models import StructuralPrimitive
from risa.core.state import RisaState
from risa.engine.candidate_discovery import evaluate_unnamed_candidate, rebuild_candidate_inference_index
from risa.engine.composer import compose_to_effect
from risa.engine.persistence import load_state, save_state
from risa.engine.runtime import TrainingOptions, train_events

MANIFEST = Path(__file__).with_name('g3_independent_growth_manifest.json')


def fixture(spec, families, *, balanced=False):
    seed, rule = spec['seed'], spec['rule']
    episodes = []
    for i in range(8 * families):
        group = f'g{i // 8}_'
        episodes.append([replace(e, action=group + e.action,
            observed_effects=[group + x if x.startswith('done_') else x for x in e.observed_effects])
            for e in training_episode(seed, rule, i)])
    panels = []
    for i in range(families):
        for row in heldout_cases(seed, rule):
            panels.append(dict(row, id=f"measure:{i}:{row['id']}", actor=f"measure:{i}:{row['actor']}",
                target=f"measure:{i}:{row['target']}", start_action=f"g{i}_{row['start_action']}",
                goal=f"g{i}_{row['goal']}"))
    if balanced:
        episodes = [episodes[family * 8 + repeat] for repeat in range(8) for family in range(families)]
        # Reassign timestamps to actual delivery order while preserving each episode.
        episodes = [[replace(event, timestamp=i * 3 + j + 1) for j, event in enumerate(episode)]
                    for i, episode in enumerate(episodes)]
        macro = []
        for case in panels:
            if case['category'] not in ('seen_path', 'wrong_identity', 'crossed_roles', 'shared_resource'):
                continue
            kind = case['category']
            actor = 'macro:' + case['actor']
            macro.append(dict(case, id='macro:' + case['id'], actor=actor,
                target='macro:' + case['target'], category='macro_transfer', max_steps=2,
                goal='ready', energy=1 if kind == 'shared_resource' else 2,
                expected=kind == 'seen_path'))
        panels += macro
    return episodes, panels


def compose(state, case, candidates, diagnostics=None):
    return compose_to_effect(state, case['start_action'], case['goal'], actor=case['actor'],
        target=case['target'], actor_roles=case['actor_roles'], target_roles=case['target_roles'],
        start_states=case['states'], start_variables={'energy': case['energy']},
        max_steps=case.get('max_steps', 3), enable_candidate_concepts=candidates,
        search_diagnostics=diagnostics)


def factorized_table(state):
    # Identical precedence and Event grounding inputs. Rows retain joint
    # applicability and concrete witness IDs; they never marginalize roles.
    table = RisaState()
    table.graph = deepcopy(state.graph)
    table.events_by_id = dict(state.events_by_id)
    table.state_variable_specs = dict(state.state_variable_specs)
    table.exclusive_state_groups = deepcopy(state.exclusive_state_groups)
    rows = {}
    for event in state.events_by_id.values():
        primitive = StructuralPrimitive('', 'transition', 'joint',
            input_conditions={'process:' + event.action},
            input_state_conditions={'state:' + x for x in event.preconditions},
            consumed_states={'state:' + x for x in event.consumed_states},
            state_group_updates=event.state_group_updates,
            numeric_preconditions=event.numeric_preconditions, state_variable_deltas=event.state_variable_deltas,
            output_states=set(event.observed_effects), adopted=True, adoption_score=1)
        signature = json.dumps(primitive.to_dict(), sort_keys=True)
        row = rows.setdefault(signature, primitive)
        row.evidence_event_ids.add(event.id)
    for signature, row in rows.items():
        row.id = 'table:' + sha256(signature.encode()).hexdigest()[:16]
        table.structural_primitives[row.id] = row
    return RisaState.from_dict(table.to_dict())


def adoption_cases(candidate, seed, checkpoint, partition):
    schema = candidate.structural_schema
    actor_role = schema['actor_role']
    target_role = schema['target_role']
    equal = schema['variable_constraints'][0]['relation'] == 'equal'
    rows = []
    for i in range(24):
        actor = f'{partition}:{seed}:{checkpoint}:{candidate.id}:{i}'
        kind = i % 4
        target = actor if equal ^ (kind == 3) else 'device:' + actor
        rows.append(dict(id=actor, actor=actor, target=target, actor_roles=[actor_role],
            target_roles=[target_role], states=schema['steps'][0]['requires'] if kind != 2 else [],
            energy=1 if kind == 1 else 2, expected=kind == 0, max_steps=2,
            start_action=schema['steps'][0]['action'], goal='ready'))
    return rows


def opportunity(state, seed, checkpoint, manifest):
    # Select using training evidence only, one structurally eligible proposal
    # per checkpoint. Its id never becomes a measurement query input.
    possible = [c for c in state.unnamed_concept_candidates.values()
        if c.structural_schema.get('kind') == 'temporal_sequence'
        and 'ready' in c.structural_schema.get('goal_effects', ())
        and c.structural_schema.get('actor_role')
        and c.structural_schema.get('variable_constraints')
        and c.description_length_delta > 0]
    if not possible:
        return dict(eligible=0, applicable=0, labels=0, outcome='unavailable')
    candidate = min(possible, key=lambda c: c.id)
    probe = RisaState.from_dict(state.to_dict())
    probe.unnamed_concept_candidates[candidate.id].lifecycle_status = 'adopted'
    rebuild_candidate_inference_index(probe)
    applicable = labels = 0
    for partition in ('development', 'final'):
        cases = adoption_cases(candidate, seed, checkpoint, partition)
        assert not {case['id'] for case in cases} & state.events_by_id.keys()
        proposed = [compose(probe, c, True) for c in cases]
        ordinary = [compose(probe, c, False) for c in cases]
        labels += len(cases)
        applicable = sum(any(candidate.id in p for p in result.primitive_ids) for result in proposed)
        on = [int(bool(r.primitive_ids) == c['expected']) for r, c in zip(proposed, cases)]
        off = [int(bool(r.primitive_ids) == c['expected']) for r, c in zip(ordinary, cases)]
        lower, _ = _paired_bootstrap_interval(on, off, manifest['bootstrap_samples'], seed+checkpoint)
        false_delta = sum((bool(a.primitive_ids)-bool(b.primitive_ids)) for a,b,c in
                          zip(proposed, ordinary, cases) if not c['expected']) / sum(not c['expected'] for c in cases)
        evaluate_unnamed_candidate(state, candidate.id, partition=partition,
            evaluation_event_ids=[c['id'] for c in cases], prediction_delta=0,
            composition_delta=(sum(on)-sum(off))/len(on), prediction_delta_ci_lower=0,
            composition_delta_ci_lower=lower, false_generalization_delta=false_delta,
            minimum_gain=manifest['minimum_gain'])
        if candidate.lifecycle_status != 'provisional':
            break
    return dict(eligible=len(possible), applicable=applicable, labels=labels,
                outcome=candidate.lifecycle_status)


def measure(state, cases, candidates):
    work, counts, results = Counter(), Counter(), []
    search_cpu = 0.0
    for case in cases:
        diagnostics = {}
        start = process_time()
        answer = compose(state, case, candidates, diagnostics)
        search_cpu += process_time() - start
        assert answer == compose(state, case, candidates)
        work.update(diagnostics)
        accepted = bool(answer.primitive_ids)
        counts['correct'] += accepted == case['expected']
        counts['false_accepts'] += accepted and not case['expected']
        if case['category'] == 'unseen_path':
            counts['unseen_cases'] += 1
            counts['unseen_correct'] += accepted == case['expected']
            counts['unseen_valid'] += case['expected']
            counts['unseen_solved'] += accepted and case['expected']
        if case['category'] == 'macro_transfer':
            counts['macro_cases'] += 1
            counts['macro_correct'] += accepted == case['expected']
            counts['macro_false_accepts'] += accepted and not case['expected']
        results.append(answer.to_dict())
    return dict(scores=dict(counts), work=dict(work), search_cpu=search_cpu), results


def evaluate(manifest):
    rows = []
    balanced = manifest.get('balanced', False)
    for spec in manifest['worlds']:
        state, prior = RisaState(), 0
        episodes, cases = fixture(spec, manifest['families'], balanced=balanced)
        assert not {r['actor'] for r in cases} & {e.actor for ep in episodes for e in ep}
        recorded_paths = {tuple(event.action for event in episode) for episode in episodes}
        for case in cases:
            if case['category'] == 'unseen_path':
                family = case['start_action'].split('_', 1)[0]
                crossed = (case['start_action'], family + '_bridge', family + '_finish_' + case['finish'])
                assert crossed not in recorded_paths
        for checkpoint in manifest['checkpoints']:
            if balanced:
                coverage = Counter(ep[0].action.split('_', 1)[0] for ep in episodes[:checkpoint])
                assert len(coverage) == manifest['families'] and len(set(coverage.values())) == 1
            train_events(state, [e for ep in episodes[prior:checkpoint] for e in ep],
                         TrainingOptions(enable_metabolism=False, enable_replay=False))
            prior = checkpoint
            adoption = opportunity(state, spec['seed'], checkpoint, manifest)
            table = factorized_table(state)
            metrics = {}
            with TemporaryDirectory() as tmp:
                off_payload = state.to_dict()
                off_payload['candidate_evaluations'] = {}
                off_payload['derived_candidates'] = {}
                off = RisaState.from_dict(off_payload)
                for arm, model, enabled in [('on', state, True), ('off', off, False), ('table', table, False)]:
                    destination = Path(tmp) / arm
                    save_state(model, destination)
                    restored = load_state(destination)
                    path = destination / 'state.json'
                    before = path.read_bytes()
                    save_state(restored, destination)
                    assert before == path.read_bytes()
                    data, results = measure(model, cases, enabled)
                    assert results == measure(restored, cases, enabled)[1]
                    metrics[arm] = dict(data, stored_bytes=len(before), snapshot_sha256=sha256(before).hexdigest(),
                                        result_sha256=sha256(json.dumps(results, sort_keys=True).encode()).hexdigest(),
                                        primitives=len(model.structural_primitives))
            rows.append(dict(spec=spec, episodes=checkpoint, events=checkpoint*3, cases=len(cases),
                             adopted=sum(c.lifecycle_status=='adopted' for c in state.unnamed_concept_candidates.values()),
                             adoption=adoption, arms=metrics))
    assert all(any(r['adoption']['applicable'] for r in rows if r['spec']==spec) for spec in manifest['worlds'])
    assert balanced or all(r['arms']['off']['scores']['correct'] < r['cases']
               for r in rows if r['episodes']==manifest['checkpoints'][0])
    return dict(manifest=manifest, rows=rows)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--manifest', type=Path, default=MANIFEST)
    args = parser.parse_args()
    args.output.write_text(json.dumps(evaluate(json.loads(args.manifest.read_text())), sort_keys=True, separators=(',', ':'))+'\n')
