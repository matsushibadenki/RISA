"""Evaluate plans requiring more steps than any training episode."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import process_time

from experiments.independent_growth_evaluation import factorized_table
from risa.core.models import Event
from risa.core.state import RisaState
from risa.engine.composer import compose_to_effect
from risa.engine.persistence import load_state, save_state
from risa.engine.runtime import TrainingOptions, train_events

MANIFEST = Path(__file__).with_name("g3_depth_manifest.json")


def world(depth, shape):
    requirements = {i: {i - 1} if i else set() for i in range(depth)}
    edges = {(i, i + 1) for i in range(depth - 1)}
    if shape == "join":
        requirements[2] = {0}
        requirements[3] = {1, 2}
        edges.update({(0, 2), (2, 1), (1, 3)})
    return requirements, edges


def training(seed, requirements, edges, repeats):
    events = []
    for left, right in sorted(edges):
        for repeat in range(repeats):
            actor = f"train_{seed}_{left}_{right}_{repeat}"
            for step in (left, right):
                states = [f"mark{i}" for i in sorted(requirements[step])]
                events.append(Event(
                    id=f"{actor}_{step}", timestamp=len(events) + 1,
                    episode_id=actor, actor=actor, target=f"target_{actor}",
                    actor_roles=["operator"], target_roles=["device"],
                    action=f"run{step}", preconditions=states,
                    observed_states_before=states, before_state_observed=True,
                    observed_effects=[f"mark{step}"], numeric_preconditions={"energy": 1},
                    state_variable_deltas={"energy": -1}, source=f"source{repeat % 2}",
                ))
    return events


def first_invalid_step(model, result, requirements, edges, *, energy, actor, target, roles, budget):
    if not result.primitive_ids:
        return None
    seen, previous = set(), None
    action_paths = [path for path in result.supporting_paths if len(path) >= 3 and path[1] != "precedes"]
    if len(action_paths) != len(result.primitive_ids):
        return 1
    for position, (primitive_id, path) in enumerate(zip(result.primitive_ids, action_paths), 1):
        prefix = path[0].removeprefix("process:run")
        step = int(prefix) if prefix.isdecimal() else None
        primitive = model.structural_primitives.get(primitive_id)
        if (primitive is None or path[1] != primitive_id or step not in requirements
                or step in seen or not requirements[step] <= seen or energy < 1
                or position > budget or actor == target or roles != ["operator"]
                or not primitive.evidence_event_ids
                or path[2:] != [f"state:mark{step}"]
                or not any(event.action == f"run{step}" and event.actor != event.target
                           and event.actor_roles == roles and event.target_roles == ["device"]
                           for key in primitive.evidence_event_ids
                           if (event := model.events_by_id.get(key)) is not None)
                or (previous is None and step != 0)
                or (previous is not None and (previous, step) not in edges)):
            return position
        seen.add(step)
        previous = step
        energy -= 1
    if (previous != len(requirements) - 1 or result.resulting_variables != {"energy": energy}
            or result.added_states != [f"mark{previous}"] or result.variable_deltas != {"energy": -1}):
        return len(result.primitive_ids)
    return None


def evaluate(manifest):
    rows = []
    for seed in manifest["seeds"]:
        for depth in manifest["depths"]:
            for shape in manifest["worlds"]:
                requirements, edges = world(depth, shape)
                events = training(seed, requirements, edges, manifest["repeats"])
                learned = train_events(RisaState(), events, TrainingOptions(enable_metabolism=False, enable_replay=False))
                for arm, model in (("on", learned), ("off", learned), ("table", factorized_table(learned))):
                    with TemporaryDirectory() as directory:
                        save_state(model, directory)
                        path = Path(directory) / "state.json"
                        before = path.read_bytes()
                        restored = load_state(directory)
                        save_state(restored, directory)
                        assert before == path.read_bytes()
                        for control in manifest["controls"]:
                            actor = f"query_{seed}_{depth}_{shape}"
                            query = dict(actor=actor, target=actor if control == "identity" else f"device_{actor}",
                                         actor_roles=["visitor" if control == "role" else "operator"],
                                         target_roles=["device"], start_variables={"energy": depth - (control == "energy")},
                                         max_steps=depth - (control == "budget"), enable_candidate_concepts=arm == "on")
                            work = {}
                            start = process_time()
                            result = compose_to_effect(model, "run0", f"mark{depth-1}", search_diagnostics=work, **query)
                            cpu = process_time() - start
                            assert result == compose_to_effect(restored, "run0", f"mark{depth-1}", **query)
                            invalid = first_invalid_step(model, result, requirements, edges,
                                energy=query["start_variables"]["energy"], actor=actor, target=query["target"],
                                roles=query["actor_roles"], budget=query["max_steps"])
                            rows.append(dict(seed=seed, shape=shape, depth=depth, arm=arm, control=control,
                                accepted=bool(result.primitive_ids), first_invalid=invalid, work=work,
                                result=result.to_dict(), saved_bytes=len(before), cpu=cpu))
    assert all(row["first_invalid"] is None for row in rows)
    assert all(row["accepted"] == (row["control"] == "valid") for row in rows)
    return rows


if __name__ == "__main__":
    import sys

    path = Path(sys.argv[1])
    path.write_text(json.dumps(evaluate(json.loads(MANIFEST.read_text())), sort_keys=True) + "\n")
