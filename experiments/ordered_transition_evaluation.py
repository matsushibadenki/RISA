"""G3.4 ordered resource and exclusive-state replay audit."""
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
from risa.engine.ordered_transitions import OrderedTransitionReplay, TransitionRecord
from risa.engine.persistence import load_state, save_state

MANIFEST = Path(__file__).with_name('g3_ordered_transition_manifest.json')


class RuleSortedReplay(OrderedTransitionReplay):
    """Diagnostic that forgets causal order but keeps all event records."""
    def _apply(self, base, records):
        return super()._apply(base, sorted(records, key=lambda r: (r.rule_id, r.event_id)))


class ScanAdmittingReplay(OrderedTransitionReplay):
    def states(self):
        return {entity: self.entity_state(entity) for entity in sorted(self._by_entity)}

    def _retain(self, entity, result, *, evict=True):
        super()._retain(entity, result, evict=True)


def world():
    state = RisaState()
    state.state_variable_specs['energy'] = StateVariableSpec(minimum=0, maximum=1000)
    state.exclusive_state_groups['mode'] = {'state:armed', 'state:disarmed'}
    definitions = dict(refill=dict(state_variable_deltas={'energy': 1}),
                       spend=dict(state_variable_deltas={'energy': -1}, numeric_preconditions={'energy': 1}),
                       arm=dict(output_states={'armed'}, state_group_updates={'mode': 'armed'}),
                       disarm=dict(output_states={'disarmed'}, state_group_updates={'mode': 'disarmed'}))
    for name, fields in definitions.items():
        state.structural_primitives[name] = StructuralPrimitive(
            id=name, relation_type='transition', role_signature='entity-local', adopted=True, **fields)
    return state


def stream(spec, manifest):
    rng = Random(spec['seed'])
    delivered, current, withheld = [], {}, None
    rules = ('refill', 'spend', 'arm', 'disarm')
    for i in range(spec['length']):
        record = TransitionRecord(f'e{i:04d}', f'entity-{rng.randrange(spec["entities"]):03d}',
                                  i, rng.choice(rules))
        if withheld is not None:
            delivered.extend((record, withheld))
            current[withheld.event_id] = withheld
            withheld = None
        elif (i + 1) % manifest['late_every'] == 0:
            withheld = record
            continue
        else:
            delivered.append(record)
        current[record.event_id] = record
        if (i + 1) % manifest['correction_every'] == 0:
            previous = current[rng.choice(sorted(current))]
            change = replace(previous, revision=previous.revision + 1,
                             rule_id=rules[(rules.index(previous.rule_id) + 1) % len(rules)])
            delivered.extend((change, previous))
            current[change.event_id] = change
        if (i + 1) % manifest['retransmit_every'] == 0:
            delivered.append(record)
    if withheld is not None:
        delivered.append(withheld)
    return delivered


def tracker(factory, budget):
    return factory(world(), initial_states=('disarmed',), initial_variables={'energy': 0},
                   checkpoint_budget_bytes=budget)


def semantic(states):
    return {entity: (result.states, result.variables) for entity, result in states.items()}


def probes(manifest, budget):
    output = {}
    for name, pairs in manifest['pairs'].items():
        panels = []
        for order in pairs:
            replay = tracker(OrderedTransitionReplay, budget)
            for i, token in enumerate(order):
                entity, rule = token.split(':') if ':' in token else ('shared', token)
                replay.submit(TransitionRecord(token, entity, i, rule))
            panels.append(replay.states())
        assert (panels[0] == panels[1]) == (name == 'independent_entities')
        output[name] = [semantic(panel) for panel in panels]
    return output


def lifecycle(delivered, arm, budget, directory):
    factory = {'unordered': RuleSortedReplay, 'lru': ScanAdmittingReplay}.get(arm, OrderedTransitionReplay)
    replay = tracker(factory, budget if arm in ('delta', 'lru') else 0)
    metrics, results, saved = {}, [], []
    peak = steps = 0
    accepted = []
    for i, record in enumerate(delivered):
        def submit_probe():
            accepted.append(replay.submit(record))
            results.append(replay.states())

        samples = {}
        timed(samples, 'update_and_query', submit_probe)
        for clock, value in samples['update_and_query'].items():
            metrics.setdefault('update_and_query', {}).setdefault(clock, 0.0)
            metrics['update_and_query'][clock] += value
        peak = max(peak, replay.checkpoint_bytes)
        if i not in (len(delivered) // 2, len(delivered) - 1):
            continue
        checkpoint = directory / str(i)
        timed(metrics, f'save_world_{i}', lambda: save_state(replay._world, checkpoint))
        path = checkpoint / 'transition-log.json'
        payload = timed(metrics, f'save_log_{i}', lambda: json.dumps(replay.to_dict(), sort_keys=True).encode())
        timed(metrics, f'write_log_{i}', lambda: path.write_bytes(payload))
        state = timed(metrics, f'load_world_{i}', lambda: load_state(checkpoint))
        restored = timed(metrics, f'load_log_{i}', lambda: factory.from_dict(
            state, json.loads(path.read_bytes()), checkpoint_budget_bytes=replay._budget))
        assert restored.to_dict() == replay.to_dict()
        assert state.to_dict() == replay._world.to_dict()
        after = timed(metrics, f'cold_query_{i}', restored.states)
        assert after == results[-1]
        saved.append((payload, (checkpoint / 'state.json').read_bytes()))
        steps += replay.replayed_events
        replay = restored
    metrics['total'] = {clock: sum(values[clock] for values in metrics.values()) for clock in ('cpu', 'wall')}
    return dict(metrics=metrics, peak_checkpoint_bytes=peak, replayed_events=steps + replay.replayed_events,
                log_bytes=len(saved[-1][0])), (results, accepted, saved)


def retained(delivered, budget):
    replay = tracker(OrderedTransitionReplay, budget)
    gc.collect()
    tracemalloc.start()
    try:
        for record in delivered:
            replay.submit(record)
            replay.states()
        gc.collect()
        warm = tracemalloc.get_traced_memory()[0]
        for entity in tuple(replay._checkpoints):
            replay._discard(entity)
        gc.collect()
        authoritative = tracemalloc.get_traced_memory()[0]
        return dict(checkpoints=warm - authoritative, log_and_index=authoritative)
    finally:
        tracemalloc.stop()


def evaluate(manifest_path):
    manifest = json.loads(manifest_path.read_text())
    budget = manifest['checkpoint_limits'][1]
    paired = probes(manifest, budget)
    rows = []
    for spec in manifest['worlds']:
        delivered = stream(spec, manifest)
        runs = []
        for turn in range(manifest['rounds']):
            metrics, panels = {}, {}
            arms = ('full', 'lru', 'delta', 'unordered')
            with TemporaryDirectory() as directory:
                for arm in arms if turn % 2 == 0 else arms[::-1]:
                    metrics[arm], panels[arm] = lifecycle(delivered, arm, budget, Path(directory) / arm)
            assert panels['full'] == panels['delta'] == panels['lru']
            assert panels['full'][1:] == panels['unordered'][1:]
            runs.append(metrics)
        baseline, unordered = panels['full'][0], panels['unordered'][0]
        rows.append(dict(spec=spec, prefixes=len(delivered), accepted=sum(panels['full'][1]),
                         unordered_state_mismatches=sum(semantic(a) != semantic(b)
                                                       for a, b in zip(baseline, unordered)), retained=retained(delivered, budget), runs=runs))
        print(spec, flush=True)
    return dict(manifest_sha256=sha256(manifest_path.read_bytes()).hexdigest(), pairs=paired, rows=rows)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--manifest', type=Path, default=MANIFEST)
    args = parser.parse_args()
    args.output.write_text(json.dumps(evaluate(args.manifest), sort_keys=True, separators=(',', ':')) + '\n')
