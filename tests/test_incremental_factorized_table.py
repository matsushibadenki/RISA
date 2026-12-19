from dataclasses import replace

from experiments.factorized_table import IncrementalFactorizedTable
from experiments.independent_growth_evaluation import factorized_table
from risa.core.models import Event
from risa.core.state import RisaState
from risa.engine.composer import compose_to_effect
from risa.engine.persistence import load_state, save_state
from risa.engine.runtime import train_events


def test_table_append_adds_joint_witnesses_and_matches_cold_load(tmp_path):
    first = Event(id="cross", action="run", timestamp=1, actor="unit-a", target="unit-b",
                  actor_roles=["operator"], target_roles=["device"], observed_effects=["done"],
                  numeric_preconditions={"energy": 1}, state_variable_deltas={"energy": -1})
    # Same transition row, distinct joint identity witness.
    second = replace(first, id="same", timestamp=2, actor="unit-c", target="unit-c")
    learner = train_events(RisaState(), [first])
    tracker = IncrementalFactorizedTable()
    _, count, rebuilt = tracker.refresh(learner, [first.id])
    assert (count, rebuilt) == (1, True)

    train_events(learner, [second])
    view, count, rebuilt = tracker.refresh(learner, [second.id])
    assert (count, rebuilt) == (1, False)
    full = factorized_table(learner)
    assert view.to_dict() == full.to_dict()
    primitive, = view.structural_primitives.values()
    assert primitive.evidence_event_ids == {"cross", "same"}

    save_state(view, tmp_path)
    before = (tmp_path / "state.json").read_bytes()
    restored = load_state(tmp_path)
    for target in ("new-unit", "other-unit"):
        arguments = dict(actor="new-unit", target=target, actor_roles=["operator"],
                         target_roles=["device"], start_variables={"energy": 1},
                         enable_candidate_concepts=False)
        result = compose_to_effect(full, "run", "done", **arguments)
        assert result.primitive_ids and result.supporting_paths
        assert compose_to_effect(view, "run", "done", **arguments) == result
        assert compose_to_effect(restored, "run", "done", **arguments) == result

    save_state(restored, tmp_path)
    assert (tmp_path / "state.json").read_bytes() == before


def test_table_rebuilds_for_reported_replacement_and_unlisted_appends():
    initial = Event(id="e", action="run", timestamp=1, actor="u", observed_effects=["done"])
    learner = train_events(RisaState(), [initial])
    tracker = IncrementalFactorizedTable()
    tracker.refresh(learner, [initial.id])
    learner.events_by_id[initial.id] = replace(initial, observed_effects=["failed"])
    view, count, rebuilt = tracker.refresh(learner, [initial.id])
    assert (count, rebuilt) == (1, True)
    assert view.to_dict() == factorized_table(learner).to_dict()
    train_events(learner, [replace(initial, id="added", timestamp=2)])
    view, count, rebuilt = tracker.refresh(learner, [])
    assert (count, rebuilt) == (2, True)
    assert view.to_dict() == factorized_table(learner).to_dict()


def test_selective_support_invalidation_reuses_rows_and_preserves_history(tmp_path):
    first = Event(id="first", action="run", timestamp=1, actor="a", target="b",
                  actor_roles=["operator"], target_roles=["device"], observed_effects=["done"])
    second = replace(first, id="second", timestamp=2, actor="c", target="c")
    learner = train_events(RisaState(), [first, second])
    tracker = IncrementalFactorizedTable()
    original, _, _ = tracker.refresh(learner, learner.events_by_id)
    primitive, = original.structural_primitives.values()

    partial, count, rebuilt = tracker.refresh(learner, [], excluded_event_ids={"first"})
    assert (count, rebuilt) == (1, False)
    assert partial.structural_primitives[primitive.id] is primitive
    assert primitive.evidence_event_ids == {"second"}
    assert partial.events_by_id["first"] == first

    fully_excluded, count, rebuilt = tracker.refresh(learner, [], excluded_event_ids={"first", "second"})
    assert (count, rebuilt) == (1, False)
    assert not fully_excluded.structural_primitives

    reinstated, count, rebuilt = tracker.refresh(learner, [], excluded_event_ids={"second"})
    assert (count, rebuilt) == (1, False)
    full, _, _ = IncrementalFactorizedTable().refresh(
        learner, learner.events_by_id, excluded_event_ids={"second"},
    )
    assert reinstated.to_dict() == full.to_dict()
    save_state(reinstated, tmp_path)
    assert load_state(tmp_path).to_dict() == full.to_dict()
