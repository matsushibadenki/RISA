"""Compare equal-budget intermediate checkpoints with tip and global replay."""
import argparse
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from sys import getsizeof

from experiments.shared_resource_replay_evaluation import GlobalReplay, lifecycle
from risa.engine.ordered_transitions import TransitionRecord
from risa.engine.shared_resource_replay import SharedResourceReplay

MANIFEST = Path(__file__).with_name('g3_shared_resource_suffix_manifest.json')


def evaluate(manifest=MANIFEST):
    plan = json.loads(manifest.read_text())
    budget, stride = plan['total_budget'], plan['stride']

    prefix_budget = plan.get('prefix_budget', budget // 2)

    class RescanChargeReplay(SharedResourceReplay):
        _incremental_charge = False

        def _checkpoint_size(self, scope, result):
            size = 256 + getsizeof(result) + getsizeof(result.entities) + getsizeof(result.pools)
            for entity, state in result.entities:
                size += 256 + getsizeof(entity) + getsizeof(state)
                for items in (state.states, state.variables, state.evidence):
                    size += getsizeof(items)
                    for item in items:
                        size += getsizeof(item)
                        if isinstance(item, tuple):
                            size += sum(map(getsizeof, item))
            return size + sum(getsizeof(item) + sum(map(getsizeof, item)) for item in result.pools)

    class IntermediateReplay(SharedResourceReplay):
        def __init__(self, world, **options):
            options.update(checkpoint_budget_bytes=budget - prefix_budget, prefix_budget_bytes=prefix_budget,
                           prefix_stride=stride)
            super().__init__(world, **options)

    events, pending = [], None
    offset = plan['seed'] % plan['entities']
    for position in range(plan['length']):
        record = TransitionRecord(f'e{position}', f'e{(offset + position) % plan["entities"]:02d}',
                                  position, ('add', 'drain', 'idle')[position % 3])
        if pending is not None:
            events.extend((record, pending))
            pending = None
        elif position % 19 == 4:
            pending = record
            continue
        else:
            events.append(record)
        if position % plan['correction_every'] == 0:
            corrected = replace(record, revision=1, rule_id='move-e')
            events.extend((corrected, record, corrected))
    if pending is not None:
        events.append(pending)
    runs = []
    policies = [('full', GlobalReplay, 0), ('tip', SharedResourceReplay, budget),
                ('prefix', IntermediateReplay, budget), ('rescan_charge', RescanChargeReplay, budget)]
    for i in range(plan['rounds']):
        rows, output = {}, []
        with TemporaryDirectory() as tmp:
            for name, policy, cap in policies if i % 2 == 0 else reversed(policies):
                result, rows[name] = lifecycle(plan, events, policy, cap, Path(tmp) / name)
                output.append(result)
        assert all(item == output[0] for item in output)
        assert rows['tip']['peak_checkpoint_bytes'] == rows['rescan_charge']['peak_checkpoint_bytes']
        runs.append(rows)
    return dict(prefixes=len(events), runs=runs)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--manifest', type=Path, default=MANIFEST)
    args = parser.parse_args()
    args.output.write_text(json.dumps(evaluate(args.manifest), sort_keys=True) + '\n')
