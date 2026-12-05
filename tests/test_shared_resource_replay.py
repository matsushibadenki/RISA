from dataclasses import replace

import pytest

from experiments.shared_resource_replay_evaluation import GlobalReplay, setup
from risa.engine.ordered_transitions import TransitionRecord
from risa.engine.shared_resource_replay import SharedResourceReplay


def test_transitive_pool_correction_leaves_independent_checkpoint_valid():
    world, options = setup({'entities': 8, 'component_size': 4})
    scoped = SharedResourceReplay(world, **options, checkpoint_budget_bytes=32768)
    full = GlobalReplay(world, **options)
    drain = TransitionRecord('drain', 'e00', 0, 'drain')
    events = (drain, TransitionRecord('last', 'e03', 3, 'move-e'),
              TransitionRecord('first', 'e01', 1, 'move-e'),
              TransitionRecord('middle', 'e02', 2, 'move-s'),
              TransitionRecord('independent', 'e04', 1, 'add'))
    for event in events:
        assert scoped.submit(event) == full.submit(event)
        assert scoped.states() == full.states()
    assert scoped.entity_state('e03').evidence == (('last', 0, False),)
    insulated = scoped.entity_state('e04')
    corrected = replace(drain, rule_id='idle', revision=1)
    assert scoped.submit(corrected) == full.submit(corrected)
    before = scoped.replayed_events
    assert scoped.entity_state('e04') == insulated
    assert scoped.replayed_events == before
    assert scoped.states() == full.states()
    assert scoped.entity_state('e03').evidence == (('last', 0, True),)
    assert not scoped.submit(corrected)
    assert not scoped.submit(drain)
    with pytest.raises(ValueError, match='conflicting revision'):
        scoped.submit(replace(corrected, rule_id='add'))


def test_move_between_components_and_restored_bindings_match_global_replay():
    world, options = setup({'entities': 4, 'component_size': 2})
    scoped = SharedResourceReplay(world, **options, checkpoint_budget_bytes=32768)
    full = GlobalReplay(world, **options)
    event = TransitionRecord('moved', 'e00', 1, 'drain')
    for record in (event, TransitionRecord('peer', 'e01', 2, 'move-e'),
                   replace(event, entity='e02', revision=1)):
        assert scoped.submit(record) == full.submit(record)
        assert scoped.states() == full.states()
    saved = scoped.to_dict()
    restored = SharedResourceReplay.from_dict(world, saved, checkpoint_budget_bytes=32768)
    assert restored.to_dict() == saved
    assert restored.states() == full.states()


def test_prefix_checkpoint_resumes_after_tail_edit_and_discards_affected_prefix():
    world, options = setup({'entities': 4, 'component_size': 4})
    full = GlobalReplay(world, **options)
    scoped = SharedResourceReplay(world, **options, checkpoint_budget_bytes=8192,
                                  prefix_budget_bytes=8192, prefix_stride=4)
    events = [TransitionRecord(str(i), 'e00', i, 'add') for i in range(12)]
    for event in events:
        full.submit(event)
        scoped.submit(event)
        assert scoped.states() == full.states()
    for event, expected_visits in ((events[-1], 4), (events[0], 12)):
        changed = replace(event, revision=1, rule_id='idle')
        before = scoped.replayed_events
        scoped.submit(changed)
        full.submit(changed)
        assert scoped.states() == full.states()
        assert scoped.replayed_events - before == expected_visits
        assert scoped.prefix_bytes <= 8192


def test_compact_prefix_restores_decisions_and_invalidates_on_revision():
    world, options = setup({'entities': 4, 'component_size': 4})
    full = GlobalReplay(world, **options)
    replay = SharedResourceReplay(world, **options, checkpoint_budget_bytes=16000,
                                  prefix_budget_bytes=16000, prefix_stride=4,
                                  compact_prefix_evidence=True)
    events = [TransitionRecord(str(i), f'e{i % 4:02d}', i, 'drain') for i in range(12)]
    for event in events:
        full.submit(event)
        replay.submit(event)
        assert replay.states() == full.states()
    assert 0 < replay.prefix_bytes <= 16000
    for event in (events[-1], events[2]):
        corrected = replace(event, revision=1, rule_id='add')
        full.submit(corrected)
        replay.submit(corrected)
        assert replay.states() == full.states()
    restored = SharedResourceReplay.from_dict(world, replay.to_dict(), compact_prefix_evidence=True,
                                               prefix_budget_bytes=16000, prefix_stride=4)
    assert restored.states() == full.states()


def test_adaptive_budget_uses_accepted_edits_and_restores_cold():
    from experiments.shared_resource_compact_prefix_evaluation import AdaptivePrefixReplay

    world, options = setup({'entities': 4, 'component_size': 4})
    replay = AdaptivePrefixReplay(world, **options, checkpoint_budget_bytes=16000,
                                  prefix_budget_bytes=8000,
                                  compact_prefix_evidence=True, prefix_stride=4)
    records = [TransitionRecord(str(i), 'e00', i, 'add') for i in range(28)]
    for record in records:
        assert replay.submit(record)
        assert not replay.submit(record)
    for record in records[:4]:
        assert replay.submit(replace(record, revision=1, rule_id='idle'))
    assert replay._prefix_budget == 8000
    assert replay.checkpoint_bytes + replay.prefix_bytes <= 24000
    expected = replay.states()
    restored = AdaptivePrefixReplay.from_dict(
        world, replay.to_dict(), checkpoint_budget_bytes=16000, prefix_budget_bytes=8000,
         compact_prefix_evidence=True, prefix_stride=4)
    assert restored._prefix_budget == restored._window_records == 0
    assert restored.states() == expected
    for i in range(28, 60):
        replay.submit(TransitionRecord(str(i), 'e00', i, 'add'))
    assert replay._prefix_budget == replay.prefix_bytes == 0


def test_rejected_prefix_boundary_is_forgotten_on_earlier_correction():
    world, options = setup({'entities': 4, 'component_size': 4})
    replay = SharedResourceReplay(world, **options, checkpoint_budget_bytes=16000,
                                  prefix_budget_bytes=1, prefix_stride=4,
                                  compact_prefix_evidence=True)
    records = [TransitionRecord(str(i), 'e00', i, 'add') for i in range(5)]
    for record in records:
        replay.submit(record)
        replay.states()
    assert list(replay._rejected_prefixes.values()) == [(3, '3')]
    replay.submit(replace(records[0], revision=1, rule_id='idle'))
    assert not replay._rejected_prefixes
    assert replay.states().entities[0][1].evidence[0] == ('0', 1, True)


def test_append_keeps_existing_prefix_until_late_insert():
    world, options = setup({'entities': 4, 'component_size': 4})
    replay = SharedResourceReplay(world, **options, checkpoint_budget_bytes=16000,
                                  prefix_budget_bytes=8000, prefix_stride=4,
                                  compact_prefix_evidence=True)
    for i in range(4):
        replay.submit(TransitionRecord(str(i), 'e00', i, 'add'))
        replay.states()
    earlier = dict(replay._prefixes)
    assert earlier
    replay.submit(TransitionRecord('tail', 'e01', 5, 'add'))
    assert replay._prefixes == earlier
    replay.submit(TransitionRecord('late', 'e01', 2, 'add'))
    assert not replay._prefixes
