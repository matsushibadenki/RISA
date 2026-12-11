"""Exercise explicitly seeded candidate plans with an exclusive shared permit."""
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import process_time

from experiments.depth_evaluation import training, world
from experiments.independent_growth_evaluation import factorized_table
from risa.core.models import UnnamedConceptCandidate
from risa.core.state import RisaState
from risa.engine.candidate_discovery import rebuild_candidate_inference_index
from risa.engine.composer import compose_to_effect
from risa.engine.persistence import load_state, save_state
from risa.engine.runtime import TrainingOptions, train_events

MANIFEST = Path(__file__).with_name("g3_candidate_order_manifest.json")


def fixture(seed, depth, repeats=8):
    requirements, edges = world(depth, "join")
    events = []
    for event in training(seed, requirements, edges, repeats):
        if event.action in ("run0", "run1"):
            permit = "open" if event.action == "run0" else "closed"
            event = replace(event, state_group_updates={"permit": permit},
                            observed_effects=[*event.observed_effects, permit])
        if event.action == "run2":
            event = replace(event, preconditions=[*event.preconditions, "open"],
                            observed_states_before=[*event.observed_states_before, "open"])
        events.append(event)
    return events


def seeded_candidate(events, order, key):
    evidence = {event.action: event for event in events}
    steps = []
    for index in order:
        event = evidence[f"run{index}"]
        steps.append(dict(action=event.action, requires=event.preconditions,
                          effects=event.observed_effects, consumes=event.consumed_states,
                          state_group_updates=event.state_group_updates,
                          numeric_preconditions=event.numeric_preconditions,
                          state_variable_deltas=event.state_variable_deltas))
    return UnnamedConceptCandidate(key, lifecycle_status="adopted", derivation_generation=1,
        supporting_event_ids=sorted(event.id for event in events),
        typed_role_variables={"actor": "operator", "target": "device"},
        structural_schema=dict(kind="temporal_sequence", actor_role="operator", target_role="device",
            steps=steps, goal_effects=steps[-1]["effects"],
            variable_constraints=[dict(left="actor", right="target", relation="not_equal")]))


def run(manifest):
    rows = []
    for seed in manifest["seeds"]:
        for depth in manifest["depths"]:
            events = fixture(seed, depth)
            state = train_events(RisaState(), events, TrainingOptions(enable_metabolism=False, enable_replay=False))
            table = factorized_table(state)
            for control in manifest["controls"]:
                state.unnamed_concept_candidates = {
                    "a_invalid": seeded_candidate(events, list(range(depth)), "a_invalid")}
                if control != "invalid_order_only":
                    state.unnamed_concept_candidates["b_valid"] = seeded_candidate(
                        events, [0, 2, 1, *range(3, depth)], "b_valid")
                rebuild_candidate_inference_index(state)
                for arm, model in (("on", state), ("off", state), ("table", table)):
                    args = dict(actor="query_actor", target="query_actor" if control == "identity" else "query_device",
                                actor_roles=["operator"], target_roles=["device"],
                                start_variables={"energy": depth}, max_steps=depth - (control == "budget"),
                                enable_candidate_concepts=arm == "on")
                    work = {}
                    start = process_time()
                    result = compose_to_effect(model, "run0", f"mark{depth - 1}", search_diagnostics=work, **args)
                    cpu = process_time() - start
                    order = [int(item.removeprefix("process:run")) for path in result.supporting_paths
                             if "precedes" not in path for item in path if item.startswith("process:run")]
                    first_invalid = 3 if order[:3] == [0, 1, 2] else None
                    if order and first_invalid is None:
                        assert order == [0, 2, 1, *range(3, depth)]
                        assert result.resulting_variables == {"energy": 0}
                    with TemporaryDirectory() as directory:
                        save_state(model, directory)
                        path = Path(directory) / "state.json"
                        saved = path.read_bytes()
                        restored = load_state(directory)
                        assert result == compose_to_effect(restored, "run0", f"mark{depth - 1}", **args)
                        save_state(restored, directory)
                        assert saved == path.read_bytes()
                    rows.append(dict(seed=seed, depth=depth, arm=arm, control=control, order=order,
                                     first_invalid=first_invalid, cpu=cpu, work=work, saved_bytes=len(saved),
                                     candidate=result.primitive_ids[0].split(":")[1]
                                     if result.primitive_ids and result.primitive_ids[0].startswith("derived:") else None))
    return rows


if __name__ == "__main__":
    import sys

    Path(sys.argv[1]).write_text(json.dumps(run(json.loads(MANIFEST.read_text())), sort_keys=True) + "\n")
