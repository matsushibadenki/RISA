"""Test an independent transition signal without changing adoption thresholds."""
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import process_time

from experiments.compositional_holdout import training_episode
from experiments.independent_growth_evaluation import fixture, measure
from risa.core.models import TransitionApplication
from risa.core.state import RisaState
from risa.engine.learner import refresh_primitive_adoption
from risa.engine.persistence import load_state, save_state
from risa.engine.primitive_validation import PrimitiveValidationCase, verify_primitive_transition
from risa.engine.runtime import TrainingOptions, train_events

MANIFEST = Path(__file__).with_name('g3_primitive_signal_manifest.json')


def controls(spec, seed, action, support):
    # Oracle uses the fixed task generator and independent entities, never the
    # Primitive's predicted effects or its score.
    group, step = action.split('_', 1)
    index = int(step.endswith('_b')) + (2 if support.actor == support.target else 0)
    expected = next(e for e in training_episode(seed, spec['rule'], index) if e.action == step)
    states = set(expected.observed_states_before)
    effects = {group+'_'+x if x.startswith('done_') else x for x in expected.observed_effects}
    removed = set(expected.consumed_states)
    outcome = TransitionApplication(sorted(effects), sorted(removed), sorted((states-removed)|effects),
                                    {'energy': -1.0}, {'energy': 1.0})
    actor = f'validation:{seed}:{action}:{index}'
    assert actor != support.actor
    target = actor if support.actor == support.target else 'target:' + actor
    positive = PrimitiveValidationCase(actor, target, tuple(expected.actor_roles), tuple(expected.target_roles),
                                       tuple(sorted(states)), (('energy', 2.0),), outcome, action)
    return (positive, replace(positive, variables=(('energy', 0.0),), expected=None),
            replace(positive, actor_roles=('unrelated',), expected=None))


def run():
    manifest = json.loads(MANIFEST.read_text())
    rows = []
    for spec in manifest['worlds']:
        episodes, cases = fixture(spec, manifest['families'], balanced=True)
        state = train_events(RisaState(), [e for ep in episodes[:manifest['episodes']] for e in ep],
                             TrainingOptions(enable_metabolism=False, enable_replay=False))
        original = state.to_dict()
        row = {}
        for arm in ('baseline', 'verified', 'corrupted'):
            view = RisaState.from_dict(original)
            start = process_time()
            checks = accepted = 0
            for primitive in view.structural_primitives.values():
                if arm == 'baseline' or primitive.adopted or len(primitive.evidence_event_ids) < 2:
                    continue
                supports = sorted(primitive.evidence_event_ids)
                action = next(iter(primitive.input_conditions)).removeprefix('process:')
                probes = controls(spec, spec['seed'], action, view.events_by_id[supports[0]])
                if arm == 'corrupted':
                    probes = (replace(probes[0], expected=None), *probes[1:])
                decisions = [verify_primitive_transition(view, primitive, probe) for probe in probes]
                checks += len(decisions)
                if all(decisions):
                    primitive.replay_score = sum(decisions) / len(decisions)
                    refresh_primitive_adoption(primitive)
                    accepted += int(primitive.adopted)
            verify_cpu = process_time() - start
            result, output = measure(view, cases, False)
            with TemporaryDirectory() as tmp:
                save_state(view, tmp)
                path = Path(tmp) / 'state.json'
                saved = path.read_bytes()
                restored = load_state(tmp)
                assert output == measure(restored, cases, False)[1]
                save_state(restored, tmp)
                assert saved == path.read_bytes()
            row[arm] = dict(result, checks=checks, newly_adopted=accepted,
                            validation_cpu=verify_cpu, saved_bytes=len(saved))
        assert state.to_dict() == original
        rows.append(dict(spec=spec, arms=row))
    return dict(manifest=manifest, rows=rows)


if __name__ == '__main__':
    import sys
    Path(sys.argv[1]).write_text(json.dumps(run(), sort_keys=True, separators=(',', ':'))+'\n')
