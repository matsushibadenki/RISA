from experiments.independent_joint_quality import training_episode
from experiments.temporal_candidate_evaluation import _training_state, _compare, _cases
from risa.core.state import RisaState
from risa.engine.runtime import train_events, TrainingOptions
from risa.engine.composer import compose_to_effect
from risa.engine.candidate_discovery import rebuild_candidate_inference_index


def test_work_is_reset_and_does_not_change_result_or_learned_state():
    state = train_events(RisaState(), [e for i in range(4) for e in training_episode(419, i)],
                         TrainingOptions(enable_metabolism=False, enable_replay=False))
    kwargs = dict(actor='new-operator', target='new-unit', actor_roles=['operator'], target_roles=['remote_unit'],
                  start_states=['connected'], start_variables={'energy': 2}, max_steps=2, enable_candidate_concepts=False)
    before = state.to_dict()
    expected = compose_to_effect(state, 'prime', 'done', **kwargs)
    work = {'stale': 999}
    assert compose_to_effect(state, 'prime', 'done', **kwargs, search_diagnostics=work) == expected
    assert 'stale' not in work
    assert work['expanded_nodes'] == 2
    assert work['primitive_scan_count'] == 4
    assert work['transition_checks'] == 2
    assert work['grounding_event_reads'] > 0
    old = dict(work)
    compose_to_effect(state, 'prime', 'done', **kwargs, search_diagnostics=work)
    assert work == old and state.to_dict() == before
    kwargs['actor_roles'] = ['observer']
    assert not compose_to_effect(state, 'prime', 'done', **kwargs, search_diagnostics=work).primitive_ids
    assert work['expanded_nodes'] == 1 and work['transition_checks'] == 0


def test_candidate_macro_execution_is_not_mistaken_for_zero_work():
    state = _training_state(29, True)
    candidate = next(c for c in state.unnamed_concept_candidates.values()
                     if c.structural_schema.get('kind') == 'temporal_sequence')
    # Counterfactual scoring setup only: production still requires adoption.
    candidate.lifecycle_status = 'adopted'
    rebuild_candidate_inference_index(state)
    work = {}
    kwargs = dict(actor='new-controller', target='new-device', actor_roles=['controller'],
                  target_roles=['powered_device'], start_states=['connected'], start_variables={'energy': 2}, max_steps=2)
    expected = compose_to_effect(state, 'charge', 'online', **kwargs)
    assert compose_to_effect(state, 'charge', 'online', **kwargs, search_diagnostics=work) == expected
    assert work['expanded_nodes'] == 0
    assert work['plan_candidates'] > 0
    assert work['candidate_step_attempts'] == work['transition_checks'] == 2


def test_converging_actions_keep_distinct_resource_states_across_reload():
    from risa.core.models import Edge, StructuralPrimitive

    state = RisaState()
    for name, delta in [('spend-first', -1), ('keep-second', 0)]:
        state.structural_primitives[name] = StructuralPrimitive(
            name, 'transition', 'local', input_conditions={'process:prepare'},
            state_variable_deltas={'energy': delta}, adopted=True)
    state.structural_primitives['finish'] = StructuralPrimitive(
        'finish', 'transition', 'local', input_conditions={'process:finish'},
        numeric_preconditions={'energy': 1}, output_states={'done'}, adopted=True)
    state.graph.add_or_update_edge(Edge('process:prepare', 'process:finish', 'precedes', evidence_count=3))
    for world in (state, RisaState.from_dict(state.to_dict())):
        for enabled in (False, True):
            result = compose_to_effect(world, 'prepare', 'done', start_variables={'energy': 1},
                                       max_steps=2, enable_candidate_concepts=enabled)
            assert result.primitive_ids == ['keep-second', 'finish']
            assert result.resulting_variables == {'energy': 1}


def test_incompatible_context_skips_grounding_and_transition():
    from experiments.early_transfer_evaluation import context_probe

    baseline = context_probe(0)
    crowded = context_probe(16)
    assert crowded['work']['transition_checks'] == baseline['work']['transition_checks']
    assert crowded['work']['grounding_event_reads'] == baseline['work']['grounding_event_reads']


def test_zero_step_budget_cannot_execute_an_adopted_primitive():
    from risa.core.models import StructuralPrimitive

    state = RisaState()
    state.structural_primitives["p"] = StructuralPrimitive(
        "p", "transition", "joint", input_conditions={"process:start"},
        output_states={"goal"}, adopted=True,
    )
    assert compose_to_effect(state, "start", "goal", max_steps=1).primitive_ids == ["p"]
    work = {}
    assert not compose_to_effect(state, "start", "goal", max_steps=0, search_diagnostics=work).primitive_ids
    assert work["depth_cutoffs"] == 1
    assert work["transition_checks"] == 0


def test_legacy_macro_cannot_bypass_a_supported_exclusive_update():
    from experiments.candidate_order_evaluation import fixture, seeded_candidate

    events = fixture(20243, 4)
    state = train_events(RisaState(), events, TrainingOptions(enable_metabolism=False, enable_replay=False))
    invalid = seeded_candidate(events, [0, 1, 2, 3], "legacy")
    for step in invalid.structural_schema["steps"]:
        del step["state_group_updates"]
    state.unnamed_concept_candidates = {invalid.id: invalid}
    rebuild_candidate_inference_index(state)
    args = dict(actor="operator-a", target="device-a", actor_roles=["operator"],
                target_roles=["device"], start_variables={"energy": 4}, max_steps=4)
    exact = compose_to_effect(state, "run0", "mark3", enable_candidate_concepts=False, **args)
    assert exact.primitive_ids
    assert compose_to_effect(state, "run0", "mark3", **args) == exact


def test_candidate_resource_preflight_accounts_for_replenishment_and_intermediate_bounds():
    from risa.core.models import StateVariableSpec
    from risa.engine.composer import _candidate_resources_fail

    state = RisaState(state_variable_specs={"energy": StateVariableSpec(minimum=0, maximum=3)})
    steps = [
        {"state_variable_deltas": {"Energy": 2}},
        {"numeric_preconditions": {"energy": 3}, "state_variable_deltas": {"energy": -3}},
        {"state_variable_deltas": {"energy": 1}},
        {"numeric_preconditions": {"energy": 1}},
    ]
    initial = {"energy": 1, "other": 2}
    assert not _candidate_resources_fail(state, steps, initial)
    assert initial == {"energy": 1, "other": 2}
    assert _candidate_resources_fail(state, steps, {"energy": 0})
    assert _candidate_resources_fail(state, steps, {"energy": 2})


def test_candidate_missing_initial_state_uses_ordinary_search():
    from experiments.resource_break_even import prepare

    state = prepare(22441, 4)
    candidate = state.unnamed_concept_candidates["permit"]
    candidate.structural_schema["steps"][0]["requires"].append("extra_authorization")
    args = dict(actor="operator-a", target="device-a", actor_roles=["operator"],
                target_roles=["device"], start_states=["authorization"],
                start_variables={"energy": 4}, max_steps=4)
    work = {}
    expected = compose_to_effect(state, "run0", "mark3", enable_candidate_concepts=False, **args)
    assert expected.primitive_ids
    assert compose_to_effect(state, "run0", "mark3", search_diagnostics=work, **args) == expected
    assert work["candidate_initial_state_rejections"] == 1
    assert work["candidate_step_attempts"] == work["candidate_resource_rejections"] == 0


def test_equal_depth_primitive_choice_and_evidence_survive_sorted_json(tmp_path):
    from risa.core.models import StructuralPrimitive
    from risa.engine.persistence import load_state, save_state

    state = RisaState()
    for name, score in [('z', 0.9), ('b', 0.9), ('a', 0.5)]:
        state.structural_primitives[name] = StructuralPrimitive(
            name, 'transition', 'local', input_conditions={'process:prepare'},
            output_states={'done'}, adopted=True, adoption_score=score)
    expected = compose_to_effect(state, 'prepare', 'done')
    assert expected.primitive_ids == ['b']
    assert expected.supporting_paths == [['process:prepare', 'b', 'state:done']]
    save_state(state, tmp_path)
    saved = (tmp_path / 'state.json').read_bytes()
    restored = load_state(tmp_path)
    assert compose_to_effect(restored, 'prepare', 'done') == expected
    save_state(restored, tmp_path)
    assert (tmp_path / 'state.json').read_bytes() == saved


def test_successor_choice_and_work_are_independent_of_adjacency_order(monkeypatch):
    from risa.core.models import Edge, StructuralPrimitive

    state = RisaState()
    for action in ('start', 'weak', 'left', 'right'):
        state.structural_primitives[action] = StructuralPrimitive(
            action, 'transition', 'local', input_conditions={f'process:{action}'},
            output_states={'ready' if action == 'start' else 'done'}, adopted=True,
            adoption_score=1.0)
    edges = [Edge('process:start', f'process:{action}', 'precedes', evidence_count=count)
             for action, count in [('weak', 1), ('left', 3), ('right', 3)]]
    runs = []
    for order in (edges, edges[::-1]):
        monkeypatch.setattr(state.graph, 'outgoing', lambda source: order)
        work = {}
        result = compose_to_effect(state, 'start', 'done', max_steps=2, search_diagnostics=work)
        runs.append((result, work))
    assert runs[0] == runs[1]
    assert runs[0][0].primitive_ids == ['start', 'left']
    assert runs[0][0].score == 1.0
