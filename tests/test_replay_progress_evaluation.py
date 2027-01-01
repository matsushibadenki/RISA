from dataclasses import replace
import json

import pytest

from experiments.replay_progress_evaluation import Frame, ProgressReplay, component_options, encode
from experiments.shared_resource_replay_evaluation import setup
from risa.engine.ordered_transitions import TransitionRecord


@pytest.mark.parametrize("width, mode, ready_early", (
    (1, "scoped", True), (1, "global", False), (2, "scoped", False),
))
def test_confirmation_waits_for_every_producer_in_the_dependency_scope(width, mode, ready_early):
    world, options = setup(dict(entities=2, component_size=width))
    groups = component_options(options, width)
    replay = ProgressReplay(world, groups, 1, mode)
    old = TransitionRecord("first", "e00", 0, "drain")
    current = replace(old, rule_id="idle", revision=1)

    assert replay.receive(Frame(0, "e00", (old,))) == []
    half = encode(replay.to_dict())
    restored = ProgressReplay.restore(world, groups, 1, mode, json.loads(half))
    assert encode(restored.to_dict()) == half

    for state in (replay, restored):
        with pytest.raises(ValueError, match="out of sequence"):
            state.receive(Frame(2, "e00", through=0, sequence=2))
        assert encode(state.to_dict()) == half
        early = state.receive(Frame(1, "e00", (current,), through=0, sequence=1))
        assert bool(early) == ready_early
        late = state.receive(Frame(3, "e01", (TransitionRecord("second", "e01", 0, "drain"),), through=0))
        final = {entity: proof for _, _, _, snapshot in [*early, *late] for entity, proof in snapshot.entities}
        assert final["e00"].evidence == (("first", 1, True),)
        if width == 2:
            assert final["e01"].evidence == (("second", 0, True),)

        assert state.receive(Frame(4, "e00", (old, current), sequence=2)) == []
        saved = encode(state.to_dict())
        with pytest.raises(ValueError, match="published completeness"):
            state.receive(Frame(5, "e00", (replace(current, revision=2),), sequence=3))
        assert encode(state.to_dict()) == saved


def test_components_must_not_split_an_immediate_shared_pool():
    _, options = setup(dict(entities=2, component_size=2))
    with pytest.raises(ValueError, match="shared pool"):
        component_options(options, 1)
