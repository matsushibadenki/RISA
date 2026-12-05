"""Equal-budget comparison of historical-position and frequency allocation."""
import argparse
from bisect import bisect_left
from dataclasses import replace
import gc
from hashlib import sha256
import json
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from time import process_time
import tracemalloc

from experiments.shared_resource_compact_prefix_evaluation import AdaptivePrefixReplay
from experiments.shared_resource_replay_evaluation import GlobalReplay, lifecycle, setup
from risa.engine.ordered_transitions import TransitionRecord
from risa.engine.shared_resource_replay import SharedResourceReplay

MANIFEST = Path(__file__).with_name('g3_shared_resource_position_manifest.json')


class PositionReplay(AdaptivePrefixReplay):
    """Decide from already observed edit ranks, without seeing the next window."""

    def __init__(self, world, **options):
        super().__init__(world, **options)
        self._observed_savings = 0

    def submit(self, record):
        old = self._records.get(record.event_id)
        scope = self._scopes.get(record.entity)
        keys = self._by_entity.get(scope, ())
        key = (record.position, record.event_id)
        affected = {scope: key}
        if old is not None:
            old_scope = self._scopes[old.entity]
            old_key = (old.position, old.event_id)
            affected[old_scope] = min(old_key, affected.get(old_scope, old_key))
        if not SharedResourceReplay.submit(self, record):
            return False
        if old is not None or bool(keys and key < keys[-1]):
            for component, boundary in affected.items():
                rank = bisect_left(self._by_entity.get(component, ()), boundary)
                self._observed_savings += rank // self._prefix_stride * self._prefix_stride
        self._window_records += 1
        if self._window_records == 32:
            self._allocate_prefixes(self._prefix_reserve if self._observed_savings >= 64 else 0)
            self._window_records = self._observed_savings = 0
        return True


def stream(spec):
    rng = Random(spec['seed'])
    delivered, prior, pending = [], [], None
    for i in range(spec['length']):
        record = TransitionRecord(f'e{i:04d}', f'e{rng.randrange(spec["entities"]):02d}', i,
                                  ('add', 'drain', 'move-e', 'idle')[i % 4])
        if pending is not None:
            delivered.extend((record, pending))
            prior.append(pending)
            pending = None
        elif i % 19 == 7:
            pending = record
            continue
        else:
            delivered.append(record)
        prior.append(record)
        if i >= 24 and i % spec['correction_every'] == 0:
            old = prior[i % 4] if spec['position'] == 'head' else prior[-8]
            rule = 'move-s' if old.rule_id != 'move-s' else 'add'
            changed = replace(old, revision=old.revision+1, rule_id=rule)
            delivered.extend((changed, old, changed))
            prior[prior.index(old)] = changed
    if pending is not None:
        delivered.append(pending)
    return delivered


def configured(base, budget, reserve, stride):
    class Replay(base):
        def __init__(self, world, **options):
            options.update(checkpoint_budget_bytes=budget-reserve, prefix_budget_bytes=reserve,
                           prefix_stride=stride, compact_prefix_evidence=True)
            super().__init__(world, **options)

    return Replay



def retention(path):
    manifest = json.loads(path.read_text())
    rows = []
    for spec in manifest['worlds']:
        records = stream(spec)
        world, options = setup(spec)
        row = {}
        for name, base in [('fixed', SharedResourceReplay), ('frequency', AdaptivePrefixReplay),
                           ('position', PositionReplay)]:
            replay = configured(base, spec['total_budget'], spec['prefix_budget'], manifest['stride'])(world, **options)
            gc.collect()
            tracemalloc.start()
            try:
                for record in records:
                    replay.submit(record)
                    replay.states()
                gc.collect()
                warm = tracemalloc.get_traced_memory()[0]
                for scope in tuple(replay._checkpoints):
                    replay._discard(scope)
                replay._prefixes.clear()
                gc.collect()
                row[name] = warm - tracemalloc.get_traced_memory()[0]
            finally:
                tracemalloc.stop()
        rows.append(row)
    return rows


def evaluate(path):
    manifest = json.loads(path.read_text())
    rows = []
    for spec in manifest['worlds']:
        budget, reserve = spec['total_budget'], spec['prefix_budget']

        fixed = configured(SharedResourceReplay, budget, reserve, manifest['stride'])
        frequency = configured(AdaptivePrefixReplay, budget, reserve, manifest['stride'])
        position = configured(PositionReplay, budget, reserve, manifest['stride'])
        policies = [('full', GlobalReplay, 0), ('tip', SharedResourceReplay, budget),
                    ('fixed', fixed, budget), ('frequency', frequency, budget), ('position', position, budget)]
        records = stream(spec)
        runs = []
        for i in range(manifest['rounds']):
            output, metrics = [], {}
            with TemporaryDirectory() as tmp:
                for name, cls, cap in policies if i % 2 == 0 else reversed(policies):
                    answer, metrics[name] = lifecycle(spec, records, cls, cap, Path(tmp) / name)
                    output.append(answer)
            assert all(answer == output[0] for answer in output)
            assert all(row['peak_checkpoint_bytes'] <= budget for row in metrics.values())
            runs.append(metrics)
        rows.append(dict(spec=spec, prefixes=len(records), runs=runs,
                         allocation=allocation_cost(spec, records, frequency, position),
                         append_invalidation=append_invalidation_probe(spec, fixed, records)))
        print(spec['seed'], flush=True)
    return dict(manifest_sha256=sha256(path.read_bytes()).hexdigest(), rows=rows)


def allocation_cost(spec, records, frequency, position):
    result = {}
    for name, policy in [('frequency', frequency), ('position', position)]:
        world, options = setup(spec)
        replay = policy(world, **options)
        total = 0.0
        changes = 0
        allocate = replay._allocate_prefixes

        def measured(amount):
            nonlocal total, changes
            changed = amount != replay._prefix_budget
            start = process_time()
            allocate(amount)
            if changed:
                total += process_time() - start
                changes += 1

        # Independent replay keeps timers out of lifecycle ratios; mirror the
        # cold loads that reset diagnostic observations and caches.
        replay._allocate_prefixes = measured
        for i, record in enumerate(records):
            replay.submit(record)
            replay.states()
            if i == len(records) // 2:
                replay = policy.from_dict(world, replay.to_dict())
                replay._allocate_prefixes = measured
                allocate = policy._allocate_prefixes.__get__(replay)
        result[name] = dict(changes=changes, cpu=total)
    return result


def append_invalidation_probe(spec, fixed, records):
    world, options = setup(spec)
    replay = fixed(world, **options)
    for record in records:
        replay.submit(record)
        replay.states()
    append = TransitionRecord('probe', 'e00', spec['length'] + 1, 'idle')
    keys = tuple(replay._prefixes)
    rejected = replay._rejected_prefixes.copy()
    if not keys:
        return None

    def previous_scan():
        scope = replay._scope(append.entity)
        boundary = append.position, append.event_id
        affected = {scope: boundary}
        for component, key in affected.items():
            marker = replay._rejected_prefixes.get(component)
            if marker is not None and marker >= key:
                del replay._rejected_prefixes[component]
        for component, key in list(replay._prefixes):
            if component in affected and key >= affected[component]:
                _, charge = replay._prefixes.pop((component, key))
                replay.prefix_bytes -= charge

    samples = []
    for turn in range(6):
        arms = [('scan', previous_scan), ('append', lambda: replay._invalidate_prefixes(append, None))]
        row = {}
        for name, call in arms if turn % 2 == 0 else reversed(arms):
            start = process_time()
            for _ in range(2000):
                call()
            row[name] = process_time() - start
            assert tuple(replay._prefixes) == keys and replay._rejected_prefixes == rejected
        samples.append(row)
    return dict(prefixes=len(keys), calls=2000, samples=samples)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--retention-only', action='store_true')
    args = parser.parse_args()
    args.output.write_text(json.dumps(retention(MANIFEST) if args.retention_only else evaluate(MANIFEST), sort_keys=True, separators=(',', ':')) + '\n')
