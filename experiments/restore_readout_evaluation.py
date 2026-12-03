"""Paired cold restoration with shared or independent Event normalization."""
import argparse
from copy import deepcopy
import gc
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import tracemalloc

from experiments.g3_relational_return_cue import relational_world
from experiments.grounding_cold_id_shared import world
from experiments.grounding_frequency_evaluation import OPTIONS
from experiments.grounding_payback_evaluation import content_digest, timed
from experiments.grounding_reverse_delta import panel
from risa.core.models import PredictionQuery
from risa.core.state import RisaState
from risa.engine.persistence import load_state, save_state
from risa.engine.predictor import predict_next_effect
from risa.engine.runtime import train_events

DERIVED = (
    'event_order', 'evidence_index', 'evidence_membership', 'activation_index',
    'actor_action_effect_counts', 'action_effect_counts', 'actor_action_context_effect_counts',
    'action_context_effect_counts', 'actor_action_target_context_effect_counts',
    'action_target_context_effect_counts', 'action_target_role_context_effect_counts',
    'candidate_inference_index', 'unnamed_concept_candidates',
)


def fixtures():
    for seed, wide in ((1249, False), (1321, True)):
        data = world(seed, wide)
        queries = [PredictionQuery(actor='shared', action=f'go{p}', target=target)
                   for p in range(6) for target in ('shared', 'other0', 'unseen')]
        yield f'shared-{seed}', data, queries, (2, 3, 4, 5)
    a, b, _, ap, bp = relational_world(1499, 300, 24)
    state = RisaState(target_role_readout_hops=2, context_conditioned_role_refinement=True)
    train_events(state, a + b, OPTIONS)
    yield 'induced-1499', state.to_dict(), [probe.query for probe in ap + bp], ()


def peak(encoded, shared):
    parsed = json.loads(encoded)
    tracemalloc.start()
    try:
        restored = RisaState.from_dict(parsed, _share_event_readouts=shared)
        retained, high = tracemalloc.get_traced_memory()
        return dict(retained=retained, peak=high, events=len(restored.events_by_id))
    finally:
        tracemalloc.stop()


def evaluate():
    rows = []
    for label, snapshot, queries, compositions in fixtures():
        encoded = json.dumps(snapshot, sort_keys=True, separators=(',', ':'))
        timings = []
        expected = None
        checks = 0
        for i in range(8):
            record = {}
            for shared in (False, True)[::1 if i % 2 else -1]:
                name = 'shared' if shared else 'separate'
                gc.collect()
                data, decode = timed(lambda: json.loads(encoded))
                state, restore = timed(lambda: RisaState.from_dict(data, _share_event_readouts=shared))
                predictions = [predict_next_effect(state, query) for query in queries]
                results = panel(state, compositions, True)
                assert results == panel(state, compositions, False)
                proof = (state.to_dict(), [getattr(state, field) for field in DERIVED],
                         predictions, results)
                if expected is None:
                    expected = proof
                assert proof == expected
                checks += len(predictions) + len(results)
                record[name] = dict(decode=decode, restore=restore)
            timings.append(record)
        with TemporaryDirectory() as directory:
            before = RisaState.from_dict(deepcopy(snapshot), _share_event_readouts=False)
            after = RisaState.from_dict(deepcopy(snapshot))
            for name, state in (('separate', before), ('shared', after)):
                save_state(state, Path(directory) / name)
            baseline = (Path(directory) / 'separate' / 'state.json').read_bytes()
            assert (Path(directory) / 'shared' / 'state.json').read_bytes() == baseline
            restored = load_state(Path(directory) / 'shared')
            assert restored.to_dict() == expected[0]
            assert [getattr(restored, field) for field in DERIVED] == expected[1]
            assert [predict_next_effect(restored, q) for q in queries] == expected[2]
            assert panel(restored, compositions, True) == expected[3]
            checks += len(queries) + len(expected[3])
        memory = {name: peak(encoded, shared) for name, shared in (('separate', False), ('shared', True))}
        rows.append(dict(label=label, events=len(snapshot['events']), timings=timings,
                         checks=checks, memory=memory, digest=content_digest(baseline)))
        print(f'completed {label}', flush=True)
    return rows


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(evaluate(), separators=(',', ':'))+'\n')
