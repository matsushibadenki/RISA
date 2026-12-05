"""Paired G3.4 shared-resource correction audit."""
import argparse
from dataclasses import replace
import gc
from hashlib import sha256
import json
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
import tracemalloc

from experiments.grounding_representation_evaluation import timed
from risa.core.models import StateVariableSpec, StructuralPrimitive
from risa.core.state import RisaState
from risa.engine.ordered_transitions import TransitionRecord
from risa.engine.persistence import load_state, save_state
from risa.engine.shared_resource_replay import SharedResourceReplay, SharedResourceState

MANIFEST = Path(__file__).with_name('g3_shared_resource_replay_manifest.json')


class GlobalReplay(SharedResourceReplay):
    def states(self):
        return self._apply(SharedResourceState((), tuple(sorted(self._pools.items()))),
                           sorted(self._records.values(), key=lambda r: (r.position, r.event_id)))


def setup(spec):
    world = RisaState()
    for var in ('energy', 'stock'):
        world.state_variable_specs[var] = StateVariableSpec(minimum=0)
    rules = {'idle': ({}, {}), 'drain': ({'energy': 1}, {'energy': -1}),
             'add': ({}, {'energy': 1}), 'move-e': ({'energy': 1}, {'energy': -1, 'stock': 1}),
             'move-s': ({'stock': 1}, {'stock': -1, 'energy': 1})}
    for key, (pre, delta) in rules.items():
        world.structural_primitives[key] = StructuralPrimitive(key, 'transition', 'local',
            numeric_preconditions=pre, state_variable_deltas=delta, adopted=True)
    entities = [f'e{i:02d}' for i in range(spec['entities'])]
    bindings, pools = {e: {} for e in entities}, {}
    width = spec['component_size']
    for start in range(0, len(entities), width):
        for i in range(width - 1):
            name = ('energy', 'stock')[i % 2]
            pool = f'pool-{start}-{i}'
            pools[pool] = int(i == 0)
            for entity in entities[start + i:start + i + 2]:
                bindings[entity][name] = pool
    return world, dict(bindings=bindings, pools=pools, initial_variables={'energy': 0, 'stock': 0})


def stream(spec, manifest):
    rng = Random(spec['seed'])
    width = spec['component_size']
    directed = [TransitionRecord('drain-origin', 'e00', 0, 'drain')]
    directed.extend(TransitionRecord(f'chain-{i:02d}', f'e{i:02d}', i,
                    ('move-e', 'move-s')[(i - 1) % 2]) for i in range(1, width))
    corrected = replace(directed[0], rule_id='idle', revision=1)
    delivered = [*directed, corrected, directed[0], corrected]
    current = {r.event_id: r for r in [*directed, corrected]}
    rules = ('drain', 'add', 'move-e', 'move-s', 'idle')
    late = None
    for i in range(width, spec['length']):
        event = TransitionRecord(f'x{i:04d}', f'e{rng.randrange(spec["entities"]):02d}', i, rng.choice(rules))
        if late is not None:
            delivered.extend((event, late))
            current[late.event_id] = late
            late = None
        elif (i + 1) % manifest['late_every'] == 0:
            late = event
            continue
        else:
            delivered.append(event)
        current[event.event_id] = event
        if (i + 1) % manifest['correction_every'] == 0:
            old = current[rng.choice(sorted(current))]
            new = replace(old, rule_id=rules[(rules.index(old.rule_id) + 1) % len(rules)], revision=old.revision + 1)
            delivered.extend((new, old))
            current[old.event_id] = new
        if (i + 1) % manifest['retransmit_every'] == 0:
            delivered.append(event)
    if late is not None:
        delivered.append(late)
    return delivered


def lifecycle(spec, delivered, factory, budget, directory):
    world, options = setup(spec)
    replay = factory(world, **options, checkpoint_budget_bytes=budget)
    results, admissions, saved, metrics = [], [], [], {}
    peak = visits = 0
    phase = {}

    def submit_probe(record):
        admissions.append(replay.submit(record))
        results.append(replay.states())

    for i, record in enumerate(delivered):
        timed(phase, 'query', lambda: submit_probe(record))
        for clock, value in phase['query'].items():
            metrics.setdefault('query', {}).setdefault(clock, 0.0)
            metrics['query'][clock] += value
        peak = max(peak, replay.checkpoint_bytes + replay.prefix_bytes)
        if i not in (len(delivered) // 2, len(delivered) - 1):
            continue
        path = directory / str(i)
        timed(metrics, f'save_world_{i}', lambda: save_state(world, path))
        bundle = path / 'records.json'
        timed(metrics, f'save_log_{i}', lambda: bundle.write_text(json.dumps(replay.to_dict(), sort_keys=True)))
        payload = bundle.read_bytes()
        restored_world = timed(metrics, f'load_world_{i}', lambda: load_state(path))
        restored = timed(metrics, f'load_log_{i}', lambda: factory.from_dict(
            restored_world, json.loads(bundle.read_bytes()), checkpoint_budget_bytes=budget))
        assert restored_world.to_dict() == world.to_dict()
        assert json.dumps(restored.to_dict(), sort_keys=True).encode() == payload
        assert timed(metrics, f'cold_query_{i}', restored.states) == results[-1]
        saved.append((payload, (path / 'state.json').read_bytes()))
        visits += replay.replayed_events
        world, replay = restored_world, restored
    metrics['total'] = {clock: sum(stage[clock] for stage in metrics.values()) for clock in ('cpu', 'wall')}
    return (results, admissions, saved), dict(metrics=metrics, peak_checkpoint_bytes=peak,
        replayed_events=visits + replay.replayed_events, log_bytes=len(saved[-1][0]))


def retention(spec, delivered, budget):
    world, options = setup(spec)
    replay = SharedResourceReplay(world, **options, checkpoint_budget_bytes=budget)
    gc.collect()
    tracemalloc.start()
    try:
        for record in delivered:
            replay.submit(record)
            replay.states()
        gc.collect()
        warm = tracemalloc.get_traced_memory()[0]
        for scope in tuple(replay._checkpoints):
            replay._discard(scope)
        gc.collect()
        log = tracemalloc.get_traced_memory()[0]
        return dict(checkpoints=warm-log, log_and_index=log)
    finally:
        tracemalloc.stop()


def evaluate(manifest_path):
    manifest = json.loads(manifest_path.read_text())
    budget = manifest['checkpoint_budget_bytes']
    rows = []
    for spec in manifest['worlds']:
        delivered = stream(spec, manifest)
        runs = []
        for i in range(manifest['rounds']):
            policies = (('full', GlobalReplay, 0), ('scoped', SharedResourceReplay, budget))
            measured, outputs = {}, {}
            with TemporaryDirectory() as directory:
                for name, factory, limit in policies if not i % 2 else reversed(policies):
                    outputs[name], measured[name] = lifecycle(spec, delivered, factory, limit, Path(directory) / name)
            assert outputs['full'] == outputs['scoped']
            runs.append(measured)
        prefix = spec['component_size']
        prior, corrected = (dict(outputs['full'][0][k].entities) for k in (prefix - 1, prefix))
        propagated = sum(prior[e] != corrected[e] for e in prior if e != 'e00')
        assert propagated == prefix - 1
        rows.append(dict(spec=spec, prefixes=len(delivered), propagated=propagated,
                         accepted=sum(outputs['full'][1]), runs=runs, retained=retention(spec, delivered, budget)))
        print(spec, flush=True)
    return dict(manifest_sha256=sha256(manifest_path.read_bytes()).hexdigest(), rows=rows)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--manifest', type=Path, default=MANIFEST)
    args = parser.parse_args()
    args.output.write_text(json.dumps(evaluate(args.manifest), sort_keys=True, separators=(',', ':')) + '\n')
