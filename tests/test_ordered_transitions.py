from dataclasses import replace

import pytest

from experiments.ordered_transition_evaluation import tracker
from risa.engine.ordered_transitions import OrderedTransitionReplay, TransitionRecord


def test_late_insertion_revision_and_entity_move_match_uncached_replay():
    full = tracker(OrderedTransitionReplay, 0)
    delta = tracker(OrderedTransitionReplay, 4096)
    spend = TransitionRecord('spend', 'a', 2, 'spend')
    refill = TransitionRecord('refill', 'a', 1, 'refill')
    arm = TransitionRecord('arm', 'b', 1, 'arm')
    for record in (spend, arm, refill, replace(refill, entity='b', revision=1), refill):
        assert full.submit(record) == delta.submit(record)
        assert full.states() == delta.states()
        assert delta.checkpoint_bytes <= 4096
    assert delta.entity_state('a').evidence == (('spend', 0, False),)
    assert delta.entity_state('b').variables == (('energy', 1.0),)
    assert delta.entity_state('b').states == ('armed',)
    with pytest.raises(ValueError, match='conflicting'):
        delta.submit(replace(spend, rule_id='arm'))
    assert delta.to_dict() == full.to_dict()


def test_order_breaks_exclusive_state_ties_and_budget_can_decline_checkpoint():
    delta = tracker(OrderedTransitionReplay, 1)
    delta.submit(TransitionRecord('z', 'a', 1, 'arm'))
    delta.submit(TransitionRecord('a', 'a', 1, 'disarm'))
    assert delta.entity_state('a').states == ('armed',)
    assert delta.entity_state('a').evidence == (('a', 0, True), ('z', 0, True))
    assert delta.checkpoint_bytes == 0


def test_full_panel_read_keeps_existing_checkpoint_under_pressure():
    delta = tracker(OrderedTransitionReplay, 900)
    delta.submit(TransitionRecord('hot', 'z-hot', 1, 'refill'))
    expected = delta.entity_state('z-hot')
    assert 0 < delta.checkpoint_bytes <= 900
    delta.submit(TransitionRecord('cold', 'a-cold', 2, 'arm'))
    assert delta.states()['z-hot'] == expected
    replayed = delta.replayed_events
    assert delta.entity_state('z-hot') == expected
    assert delta.replayed_events == replayed
