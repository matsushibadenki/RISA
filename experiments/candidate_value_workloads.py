"""Independent, compositional Event workloads for the G3.4 comparison."""

from dataclasses import replace
from random import Random

from experiments.competing_signatures_evaluation import contract_for_variant
from experiments.discovered_plan_evaluation import Case, training


def step(requires, effect, minimum=1, delta=-1, *, consumes=()):
    return dict(requires=requires, effects=[effect], energy_min=minimum, delta=delta, consumes=list(consumes))


def resource_chain(rng, protocol):
    """A numeric-only connection joins two otherwise distinct state paths."""
    energy = protocol["valid_energy"] + rng.choice(protocol["resource_initial_offsets"])
    charge = rng.choice(protocol["charge_amounts"])
    return [
        step(["ready"], "charged", delta=charge),
        step(["circuit_ready"], "heated", minimum=energy + charge - 1, delta=-6),
        step(["heated"], "sealed", consumes=["heated"]),
        step(["sealed"], "complete"),
    ], energy


def relational_join(rng, protocol):
    """Two intermediate conditions must coexist with a contextual relation."""
    branches = [
        step(["prepared", "receiver_linked"], "aligned"),
        step(["prepared", "permit"], "authorized", consumes=["permit"]),
    ]
    if rng.choice(protocol["join_orders"]) == "authorize_first":
        branches.reverse()
    return [
        step(["ready", "source_linked"], "prepared"),
        *branches,
        step(["aligned", "authorized", "source_linked"], "joined"),
        step(["joined"], "complete"),
    ], protocol["valid_energy"]


GENERATORS = {"resource_chain": resource_chain, "relational_join": relational_join}


def build_workload(protocol, family, seed):
    spec = protocol["families"][family]
    world = f"value_{family}_{seed}"
    rng = Random(seed)
    steps, energy = GENERATORS[family](rng, protocol)
    assert len(steps) == spec["steps"]
    actions = [f"{family}_{label}" for label in rng.sample(range(100, 999), len(steps))]
    base = dict(steps=steps, goal="complete", max_energy=protocol["max_energy"],
                valid_energy=energy)
    contracts = []
    for variant in range(protocol["variants"]):
        rule = contract_for_variant(base, variant, True, dict(
            local_intermediate_states=True, first_step_energy_increment_per_variant=0,
        ))
        context = f"context_{variant}"
        rule["steps"][0]["requires"].append(context)
        rule["steps"][-1]["requires"].append(context)
        rule["context"] = context
        end = {state for item in rule["steps"] for state in item["effects"]}
        rule["start_states"] = sorted(
            {state for item in rule["steps"] for state in item["requires"] if state not in end}
        )
        contracts.append(rule)

    stages = [[], [], []]
    for variant, contract in enumerate(contracts):
        fragments = contract["fragments"]
        anchor = f"{world}_{variant}_anchor"
        # Every action appears in the first prefix. Its terminal precedence
        # comes only in the second prefix, never as a complete demonstration.
        for epoch, paths in enumerate((
            [*fragments[:-1], [len(steps) - 1]],
            [fragments[-1], fragments[-1]],
            fragments * protocol["advanced_repetitions"],
        )):
            for index, fragment in enumerate(paths):
                episode = f"{world}_{variant}_{epoch}_{index}"
                actor = anchor if epoch == 0 or (epoch == 1 and index == 0) else f"{episode}_actor"
                samples = training(dict(contract, fragments=[fragment]), actions, episode, 1)
                for event in samples:
                    stages[epoch].append(replace(
                        event, actor=actor, target=f"{actor}_target",
                        episode_id=episode, source=f"{world}_training_source_{(epoch + index) % 2}",
                    ))
    time = 0
    for stage in stages:
        for event in stage:
            time += 1
            event.timestamp = time
    return world, actions, contracts, stages


def cases(protocol, world, epoch, contracts, partition, *, measurement=False):
    positive_repeats = protocol["measurement_positive_repeats" if measurement else "validation_positive_repeats"]
    panel = []
    for variant, contract in enumerate(contracts):
        controls = ["valid"] * positive_repeats + protocol["controls"]
        if measurement:
            controls += ["seen_binding"]
        for offset, control in enumerate(controls):
            id_ = f"{world}_{epoch}_{partition}_{variant}_{offset}_{control}"
            actor = f"{world}_{variant}_anchor" if control == "seen_binding" else f"{id_}_actor"
            states = list(contract["start_states"])
            other = (variant + 1) % len(contracts)
            if control == "lost_state":
                # In the join family this is a relation in the active scene.
                name = next(state for state in states if state.endswith(("_receiver_linked", "_circuit_ready")))
                states.remove(name)
            elif control == "signature_conflict":
                states.remove(f"badge_{variant}")
                states.append(f"badge_{other}")
            elif control == "context_swap":
                states.remove(contract["context"])
                states.append(contracts[other]["context"])
            elif control == "valid" and offset % 2:
                states.append(f"{partition}_unseen_ambient")
            query = dict(
                actor=actor, target=actor if control == "identity" else f"{actor}_target",
                actor_roles=["visitor" if control == "role" else "operator"],
                target_roles=["cargo" if control == "target_role" else "device"],
                start_states=states, start_variables={"energy": 0 if control == "energy" else
                                                     contract["valid_energy"] + offset % 2},
                max_steps=len(contract["steps"]) - (control == "budget"),
            )
            panel.append((variant, Case(id_, control, query)))
    Random(f"{world}_{epoch}_{partition}").shuffle(panel)
    return panel
