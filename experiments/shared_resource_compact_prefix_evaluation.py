"""Compare copied and compact prefix evidence under equal checkpoint budgets."""
import argparse
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory

from experiments.shared_resource_replay_evaluation import GlobalReplay, lifecycle
from risa.engine.ordered_transitions import TransitionRecord
from risa.engine.shared_resource_replay import SharedResourceReplay

MANIFEST = Path(__file__).with_name('g3_shared_resource_compact_prefix_manifest.json')


class AdaptivePrefixReplay(SharedResourceReplay):
    """Experimental frequency-only controller; starts cold with a tip-only budget."""

    def __init__(self, world, *, checkpoint_budget_bytes=0, prefix_budget_bytes=0, **options):
        super().__init__(world, checkpoint_budget_bytes=checkpoint_budget_bytes + prefix_budget_bytes,
                         prefix_budget_bytes=0, **options)
        self._prefix_reserve = prefix_budget_bytes
        self._window_records = self._window_edits = 0

    def submit(self, record):
        previous = self._records.get(record.event_id)
        scope = self._scopes.get(record.entity)
        keys = self._by_entity.get(scope, ())
        historical = previous is not None or bool(keys and (record.position, record.event_id) < keys[-1])
        if not super().submit(record):
            return False
        self._window_records += 1
        self._window_edits += historical
        if self._window_records == 32:
            self._allocate_prefixes(self._prefix_reserve if self._window_edits >= 4 else 0)
            self._window_records = self._window_edits = 0
        return True

    def _allocate_prefixes(self, reserve):
        if reserve == self._prefix_budget:
            return
        self._budget += self._prefix_budget - reserve
        self._prefix_budget = reserve
        self._rejected_prefixes.clear()
        while self.checkpoint_bytes > self._budget:
            self._discard(next(iter(self._checkpoints)))
        while self.prefix_bytes > reserve:
            _, (_, charge) = self._prefixes.popitem(last=False)
            self.prefix_bytes -= charge

def stream(spec, manifest):
    rng = Random(spec['seed'])
    delivered, original, pending = [], [], None
    for i in range(spec['length']):
        record = TransitionRecord(f'e{i}', f'e{rng.randrange(spec["entities"]):02d}', i,
                                  ('add', 'drain', 'move-e', 'idle')[i % 4])
        if pending is not None:
            delivered.extend((record, pending))
            pending = None
        elif i % 17 == 9:
            pending = record
            continue
        else:
            delivered.append(record)
        original.append(record)
        if len(original) > manifest['correction_lookback'] and i % spec.get('correction_every', manifest.get('correction_every', 6)) == 0:
            old = original[-manifest['correction_lookback']]
            corrected = replace(old, revision=1, rule_id='move-s' if old.rule_id != 'move-s' else 'add')
            delivered.extend((corrected, old, corrected))
    if pending is not None:
        delivered.append(pending)
    return delivered


def evaluate(path):
    manifest = json.loads(path.read_text())
    rows = []
    for spec in manifest['worlds']:
        budget = spec['total_budget']
        reserve = spec['prefix_budget']

        class CopiedReplay(SharedResourceReplay):
            def __init__(self, world, **options):
                options.update(checkpoint_budget_bytes=budget-reserve, prefix_budget_bytes=reserve,
                               prefix_stride=manifest['stride'])
                super().__init__(world, **options)

        class CompactReplay(CopiedReplay):
            def __init__(self, world, **options):
                options['compact_prefix_evidence'] = True
                super().__init__(world, **options)

        class AdaptiveReplay(AdaptivePrefixReplay):
            def __init__(self, world, **options):
                options.update(checkpoint_budget_bytes=budget-reserve, prefix_budget_bytes=reserve,
                               prefix_stride=manifest['stride'], compact_prefix_evidence=True)
                super().__init__(world, **options)

        class UnmemoizedReplay(CompactReplay):
            def _replay(self, scope, initial, keys):
                self._rejected_prefixes.clear()
                return super()._replay(scope, initial, keys)

            def _remember_prefix(self, scope, key, state):
                self._rejected_prefixes.clear()
                super()._remember_prefix(scope, key, state)

        stream_records = stream(spec, manifest)
        runs = []
        policies = [('full', GlobalReplay, 0), ('tip', SharedResourceReplay, budget),
                    ('copied', CopiedReplay, budget), ('compact', CompactReplay, budget)]
        if 'correction_every' in spec:
            policies.extend((('adaptive', AdaptiveReplay, budget), ('unmemoized', UnmemoizedReplay, budget)))
        for i in range(manifest['rounds']):
            metrics, results = {}, []
            with TemporaryDirectory() as tmp:
                for name, replay, cap in policies if i % 2 == 0 else reversed(policies):
                    result, metrics[name] = lifecycle(spec, stream_records, replay, cap, Path(tmp) / name)
                    results.append(result)
            assert all(result == results[0] for result in results)
            assert all(row['peak_checkpoint_bytes'] <= budget for row in metrics.values())
            runs.append(metrics)
        rows.append(dict(spec=spec, prefixes=len(stream_records), runs=runs))
        print(spec['seed'], flush=True)
    return dict(manifest_sha256=sha256(path.read_bytes()).hexdigest(), rows=rows)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--manifest', type=Path, default=MANIFEST)
    args = parser.parse_args()
    args.output.write_text(json.dumps(evaluate(args.manifest), separators=(',', ':'), sort_keys=True) + '\n')
