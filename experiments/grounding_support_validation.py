"""Measure recorded support validation in shared-evidence stress fixtures."""
import argparse
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from experiments.grounding_frequency_evaluation import OPTIONS, event, query
from experiments.grounding_payback_evaluation import content_digest, timed
from risa.core.state import RisaState
from risa.engine.grounding_corrections import GroundingCorrectionTracker
from risa.engine.persistence import load_state, save_state
from risa.engine.runtime import train_events


def run():
    rows = []
    for width in (1024, 8192):
        base = RisaState()
        train_events(base, [event(p, k) for p in range(4) for k in range(32)], OPTIONS)
        # Hold the learned Primitive set fixed and scale its evidence graph.
        shared = [event(0, k) for k in range(32, 32 + width)]
        reserve = event(0, 32 + width)
        base.events_by_id.update((e.id, e) for e in [*shared, reserve])
        owners = sorted(base.structural_primitives.values(), key=lambda p: p.id)
        for primitive in owners[:3]:
            primitive.evidence_event_ids.update(e.id for e in shared)
        local_id = sorted(owners[-1].evidence_event_ids)[0]
        swap_key = next(p.id for p in owners if '0-0' in p.evidence_event_ids)
        snapshot = base.to_dict()
        states = {arm: RisaState.from_dict(deepcopy(snapshot)) for arm in ('audit', 'recorded')}
        trackers = {arm: GroundingCorrectionTracker(state) for arm, state in states.items()}
        timings = []
        checkpoints = []

        def refresh_pair(step, ids, supports, repetition):
            costs = {}
            for arm in ('audit', 'recorded')[::1 if repetition % 2 == 0 else -1]:
                manifest = supports if arm == 'recorded' else None
                report, cost = timed(lambda: trackers[arm].refresh(
                    ids, changed_support_ids=manifest))
                costs[arm] = dict(report=report, timing=cost)
            timings.append(dict(step=step, costs=costs))
            return [value['report'] for value in costs.values()]

        def audit_state():
            with TemporaryDirectory() as directory:
                saved = []
                checks = 0
                reference = None
                for arm, state in states.items():
                    path = Path(directory) / arm
                    save_state(state, path)
                    saved.append((path / 'state.json').read_bytes())
                    restored = load_state(path)
                    assert restored.to_dict() == state.to_dict()
                    answers = []
                    for p in range(4):
                        for k in (0, 1, 31, width + 31, width + 32):
                            for variant in range(3):
                                expected = query(state, p, k, variant, False)
                                answers.append(expected)
                                assert query(state, p, k, variant, True) == expected
                                assert query(restored, p, k, variant, True) == expected
                                checks += 2
                    if reference is None:
                        reference = answers
                    else:
                        assert answers == reference
                assert saved[0] == saved[1]
                checkpoints.append(dict(checks=checks, digest=content_digest(saved[0])))

        for repetition in range(40):
            reports = refresh_pair('validation_only', [], [], repetition)
            assert all(r['mode'] == 'noop' for r in reports)
        for repetition in range(16):
            for state in states.values():
                item = state.events_by_id[local_id]
                item.target = item.actor if repetition % 2 else 'corrected-target'
            reports = refresh_pair('local', [local_id], [], repetition)
            assert all(r['mode'] == 'partial' and r['event_reads'] == 32 for r in reports)
        audit_state()
        for state in states.values():
            state.events_by_id[shared[0].id].target = shared[0].actor
        reports = refresh_pair('shared', [shared[0].id], [], 0)
        assert all(r['reason'] == 'wide_fanout' for r in reports)
        audit_state()
        for state in states.values():
            supports = state.structural_primitives[swap_key].evidence_event_ids
            count = len(supports)
            supports.remove('0-0')
            supports.add(reserve.id)
            assert len(supports) == count
        reports = refresh_pair('same_size_swap', [], [swap_key], 1)
        assert all(r['reason'] == 'primitive_or_support_changed' for r in reports)
        assert all(swap_key in tracker.reverse[reserve.id] for tracker in trackers.values())
        assert all('0-0' not in tracker.reverse for tracker in trackers.values())
        audit_state()
        rows.append(dict(shared_events=width, events=len(base.events_by_id),
                         support_links=sum(len(p.evidence_event_ids) for p in owners),
                         timings=timings, checkpoints=checkpoints))
    return rows


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(run(), indent=2) + '\n')
