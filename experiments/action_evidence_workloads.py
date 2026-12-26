"""Fixed correction streams with shared proof records and independent prices."""

from dataclasses import dataclass, replace
from itertools import product
from random import Random

from experiments.confirmation_reuse_workloads import ConfirmationWorld
from experiments.multilingual_audit_workloads import World, evidence_deliveries
from risa.core.models import Event
from risa.engine.graph_builder import ingest_event
from risa.engine.learner import refresh_primitive_adoption
from risa.engine.primitive_validation import _observation_key
from risa.evaluation.action_evidence_versions import EvidenceEdits
from risa.evaluation.multilingual_events import Observation


@dataclass(frozen=True)
class EvidenceWorld:
    inputs: ConfirmationWorld
    frequency: str
    fanout: int
    replicate: int
    operations: tuple[World, ...]


def worlds(protocol):
    combinations = product(protocol["frequencies"], protocol["shared_support_fanout"], range(protocol["replicates_per_condition"]))
    for identifier, (frequency, fanout, replicate) in zip(protocol["world_ids"], combinations, strict=True):
        rng = Random(109000 + identifier)
        id_ = str(identifier)
        primary = World(id_, "alarm_set", id_, rng.choice((2, 3, 4, 5)), rng.choice((1, 2)))
        secondary = World(id_, "alarm_remove", id_, rng.choice((2, 3, 4, 5)), rng.choice((1, 2)))
        order = "natural_first" if replicate == 0 else "structured_first"
        inputs = ConfirmationWorld(id_, primary, secondary, "north" if replicate == 0 else "south", order, "stable", "frozen")
        background = tuple(World(id_, f"alarm_aux_{i:02d}", id_, rng.choice((2, 3, 4, 5)), rng.choice((1, 2)))
                           for i in range(protocol["operations_per_world"] - 2))
        yield EvidenceWorld(inputs, frequency, fanout, replicate, (primary, secondary, *background))


def _support_id(world, token):
    return f"calibration_{world.inputs.id}/{token}"


def _add_support(learner, world, token, actions):
    source, id_ = f"calibration_{world.inputs.id}", _support_id(world, token)
    event = Event(id=id_, timestamp=0, actor=f"{id_}_owner", target=f"{id_}_alarm", action="calibration",
                  observed_effects=["calibrated"], actor_roles=["owner"], target_roles=["alarm"],
                  episode_id=id_, source=source)
    ingest_event(learner.state, event, enable_coactivation=False)
    learner.record("training", id_, Observation(source, token, 1, "en", f"Calibration {token}, version 1."),
                   event.action, "en")
    for primitive in learner.state.structural_primitives.values():
        if any(f"process:{action}" in primitive.input_conditions for action in actions):
            primitive.evidence_event_ids.add(id_)
            refresh_primitive_adoption(primitive)


def _evidence_world(rule):
    return replace(rule, id=f"{rule.id}_{rule.action}")


def deliver(protocol, learner, world, tick, stage, stamp, costs):
    event_ids, observations = [], []
    if stage == "base":
        for operation in world.operations:
            for delivery, reading in evidence_deliveries(protocol, _evidence_world(operation), "base"):
                stamp += 1
                learner.consume(delivery, reading, stamp, costs)
        for operation in world.operations:
            for support in range(protocol["extra_supports_per_operation"]):
                _add_support(learner, world, f"{operation.action}_{support}", (operation.action,))
        for number in range(1, len(protocol["schedules"]["frozen"])):
            start = (3 * number + world.replicate) % len(world.operations)
            roles = tuple(world.operations[(start + i) % len(world.operations)].action for i in range(world.fanout))
            _add_support(learner, world, f"shared_{number}", roles)
    elif stage.startswith(("primary_", "secondary_")):
        scope, change = stage.split("_", 1)
        rule = getattr(world.inputs, scope)
        for delivery, reading in evidence_deliveries(protocol, _evidence_world(rule), change):
            stamp += 1
            learner.consume(delivery, reading, stamp, costs)
            observations.append(_observation_key(delivery.observation.source, delivery.observation.id))
    if tick in protocol["frequencies"][world.frequency]:
        id_ = _support_id(world, f"shared_{tick}")
        original = learner.evidence["training"][id_]["observation"]
        original.update(revision=2, text=f"Calibration shared_{tick}, corrected provenance version 2.")
        event_ids.append(id_)
    return stamp, EvidenceEdits(event_ids=tuple(event_ids), observation_ids=tuple(observations))


def price_schedule(protocol, world, tick, items):
    result = {}
    for offset, (scenario, prices) in enumerate(protocol["confirmation_price_ms"].items()):
        rng = Random(272000 + int(world.inputs.id) * 1000 + tick * 10 + offset)
        result[scenario] = {item.id: rng.choice(prices) for item in items}
    return result
