"""Audit ordinary Primitive availability and joint grounding independently."""
from collections import Counter
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from experiments.independent_growth_evaluation import fixture, measure
from risa.core.models import Event, StructuralPrimitive
from risa.core.state import RisaState
from risa.engine import composer
from risa.engine.persistence import load_state, save_state
from risa.engine.runtime import TrainingOptions, train_events

MANIFEST = Path(__file__).with_name('g3_early_transfer_manifest.json')


def panel(state, cases, floor):
    snapshot = state.to_dict()
    view = RisaState.from_dict(snapshot)
    if floor is not None:
        for primitive in view.structural_primitives.values():
            primitive.adopted = not primitive.superseded_by and len(primitive.evidence_event_ids) >= floor
    result, outputs = measure(view, cases, False)
    result['adopted'] = sum(p.adopted for p in view.structural_primitives.values())
    with TemporaryDirectory() as tmp:
        save_state(view, tmp)
        restored = load_state(tmp)
        before = (Path(tmp) / 'state.json').read_bytes()
        assert measure(restored, cases, False)[1] == outputs
        save_state(restored, tmp)
        assert (Path(tmp) / 'state.json').read_bytes() == before
        result['stored_bytes'] = len(before)
    return result


def context_probe(distractors, compose=composer.compose_to_effect):
    state = RisaState()
    for i in range(distractors + 1):
        identifier = str(i)
        context = 'other' if i < distractors else 'current'
        state.events_by_id[identifier] = Event(
            id=identifier, timestamp=i, actor='trainer', target='device', action='go',
            actor_roles=['operator'], target_roles=['device'])
        state.structural_primitives[identifier] = StructuralPrimitive(
            identifier, 'transition', 'joint', input_conditions={'process:go'},
            context_tags={context}, evidence_event_ids={identifier}, output_states={'done'}, adopted=True)
    work = {}
    answer = compose(state, 'go', 'done', actor='tester', target='new', actor_roles=['operator'],
                     target_roles=['device'], context_tags=['current'], search_diagnostics=work,
                     enable_candidate_concepts=False)
    assert answer.primitive_ids == [str(distractors)]
    with TemporaryDirectory() as tmp:
        save_state(state, tmp)
        restored = load_state(tmp)
        assert answer == compose(restored, 'go', 'done', actor='tester', target='new',
                                 actor_roles=['operator'], target_roles=['device'], context_tags=['current'],
                                 enable_candidate_concepts=False)
    return dict(work=work, output=answer.to_dict())


def evaluate():
    manifest = json.loads(MANIFEST.read_text())
    rows = []
    for spec in manifest['worlds']:
        state, prior = RisaState(), 0
        episodes, cases = fixture(spec, manifest['families'], balanced=True)
        assert not {case['actor'] for case in cases} & {e.actor for ep in episodes for e in ep}
        role_probes = [c for c in cases if c['category'] in ('wrong_identity', 'crossed_roles')]
        for count in manifest['checkpoints']:
            train_events(state, [e for ep in episodes[prior:count] for e in ep],
                         TrainingOptions(enable_metabolism=False, enable_replay=False))
            prior = count
            distribution = Counter()
            for p in state.structural_primitives.values():
                support = len(p.evidence_event_ids)
                if p.adopted:
                    reason = 'adopted'
                elif p.superseded_by:
                    reason = 'superseded'
                else:
                    reason = 'support' if support < 2 else 'score'
                distribution[reason] += 1
            fixed = {}
            for name, floor in [('native', None), ('support_floor', 2), ('all_observed', 1)]:
                metrics = panel(state, cases, floor)
                if floor == 1:
                    view = RisaState.from_dict(state.to_dict())
                    for primitive in view.structural_primitives.values():
                        primitive.adopted = bool(primitive.evidence_event_ids) and not primitive.superseded_by
                    typed = [c for c in role_probes if c['family'] == 'distinct']
                    repaired = []
                    for c in typed:
                        target = 'correct:' + c['actor']
                        repaired.append(dict(c, target=target, target_roles=['remote_unit'], expected=True))
                    metrics['joint_negatives'] = measure(view, typed, False)[0]['scores']
                    metrics['repaired_positives'] = measure(view, repaired, False)[0]['scores']
                fixed[name] = metrics
            rows.append(dict(spec=spec, events=count*3, status=dict(distribution), arms=fixed))
    return dict(manifest=manifest, rows=rows,
                contexts={n: context_probe(n) for n in manifest['context_distractors']})


if __name__ == '__main__':
    import sys
    Path(sys.argv[1]).write_text(json.dumps(evaluate(), sort_keys=True, separators=(',', ':'))+'\n')
