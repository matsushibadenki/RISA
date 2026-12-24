"""Compare full and scoped revalidation under notified and silent drift."""

from argparse import ArgumentParser
from collections import Counter
from hashlib import sha256
from itertools import product
import json
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from time import perf_counter, process_time

from experiments.factorized_table import factorized_planner_view
from risa.core.models import Event, StateVariableSpec, TransitionApplication
from risa.core.state import RisaState
from risa.engine.composer import compose_to_effect
from risa.engine.persistence import load_state, save_state
from risa.engine.primitive_validation import PrimitiveValidationCase, verify_primitive_transition
from risa.engine.runtime import TrainingOptions, train_events
from risa.evaluation.scoped_primitive_validation import ScopedPrimitiveValidation

MANIFEST = Path(__file__).with_name("g3_scoped_validation_manifest.json")
FROZEN_SHA256 = "f3ecfe515f70e2f06c8bddb97f9edff38e04f80ec38def5333b92a7bce758b2e"
OPTIONS = TrainingOptions(enable_metabolism=False, enable_replay=False, enable_adaptation=False)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def timed(cost, stage, func, *args, **kwargs):
    cpu, wall = process_time(), perf_counter()
    result = func(*args, **kwargs)
    box = cost.setdefault(stage, {"cpu": 0., "wall": 0.})
    box["cpu"] += process_time() - cpu
    box["wall"] += perf_counter() - wall
    return result


def contract(change, minimum, corrected):
    limit = minimum + 2 if corrected and change == "boundary" else minimum
    outcome = "absorbed" if corrected and change == "mechanism" else "moved"
    return limit, outcome


def inputs(protocol, world, action, name, condition, minimum):
    entity = f"{world}_{action}_{name}_{condition}"
    energy = {"high": protocol["high_energy"], "near_boundary": minimum,
              "low": protocol["low_energy"]}.get(condition, protocol["high_energy"])
    return dict(
        actor=entity, target=entity if condition == "same_identity" else f"{entity}_target",
        actor_roles=["visitor" if condition == "wrong_role" else "operator"], target_roles=["object"],
        start_states=["layout", "ready"] if condition != "missing_state" else ["layout"],
        start_variables={"energy": energy}, max_steps=1,
    )


def physical_outcome(change, minimum, corrected, query):
    """The two fixture laws share layout and roles."""
    limit, outcome = contract(change, minimum, corrected)
    energy = query["start_variables"]["energy"]
    if (energy < limit or query["actor"] == query["target"] or query["actor_roles"] != ["operator"]
            or not {"layout", "ready"} <= set(query["start_states"])):
        return None
    effects = sorted(["resolved", outcome])
    return TransitionApplication(
        added_states=effects, removed_states=["ready"],
        resulting_states=sorted({"layout", *effects}), variable_deltas={"energy": -1},
        resulting_variables={"energy": energy - 1},
    )


def reading(protocol, world, change, minimum, action, tick, condition, revision):
    query = inputs(protocol, world, action, f"verification_{tick}", condition, minimum)
    expected = physical_outcome(change, minimum, revision == 2, query)
    case = PrimitiveValidationCase(
        query["actor"], query["target"], tuple(query["actor_roles"]), tuple(query["target_roles"]),
        tuple(query["start_states"]), tuple(query["start_variables"].items()), expected, action,
    )
    origin = f"{world}_observer_{condition}"
    return origin, f"{tick}_{condition}", case


def fixture(protocol, seed, width, change, profile):
    world = f"{change}_{profile}_{width}_{seed}"
    rng = Random(seed)
    actions = [f"resolve_{label}" for label in rng.sample(range(100, 999), width)]
    affected = rng.choice(actions)
    minima = {action: rng.choice([2, 3, 4]) for action in actions}
    events = []
    for action, alternative, repeat in product(actions, (False, True), range(protocol["training_repeats"])):
        entity = f"{world}_{action}_training_{int(alternative)}_{repeat}"
        limit, outcome = contract(change, minima[action], alternative)
        events.append(Event(
            id=entity, actor=entity, target=f"{entity}_target", timestamp=len(events) + 1, episode_id=entity,
            source=f"{world}_archive_{int(alternative)}", action=action, actor_roles=["operator"],
            target_roles=["object"], preconditions=["layout", "ready"], consumed_states=["ready"],
            observed_effects=["resolved", outcome], numeric_preconditions={"energy": limit},
            state_variable_deltas={"energy": -1}, state_variable_specs={"energy": StateVariableSpec("unit", 0, 20)},
        ))
    queries = {
        action: [inputs(protocol, world, action, "held_out", condition, minima[action])
                 for condition in protocol["query_conditions"]]
        for action in actions
    }
    return world, affected, minima, events, queries


def snapshot(directory, verifier):
    save_state(verifier.state, directory)
    (directory / "scopes.json").write_bytes(canonical(verifier.to_dict()))


def restore(directory):
    return ScopedPrimitiveValidation.from_dict(
        load_state(directory), json.loads((directory / "scopes.json").read_bytes()),
    )


def files(directory):
    return {name: (directory / name).read_bytes() for name in ("state.json", "scopes.json")}


def deploy(verifier):
    return factorized_planner_view(verifier.state, verifier.active_rules())


def query_world(view, verifier, queries, minima, change, affected, drift):
    results, counts = {}, Counter(correct=0, false_accepts=0, wrong_outcomes=0, held=0,
                                  correct_rejections=0, affected_correct=0, affected_held=0)
    proof_rows = {}
    for action, requests in queries.items():
        rows = []
        cert = verifier.proofs.get(action)
        for query in requests:
            output = compose_to_effect(view, action, "resolved", **query, enable_candidate_concepts=False)
            actual = output.to_dict()
            expected = physical_outcome(change, minima[action], drift and action == affected, query)
            accepted = bool(output.primitive_ids)
            if accepted:
                rule_id, = output.primitive_ids
                assert cert is not None and cert["rule"] == rule_id
                rule = verifier.state.structural_primitives[rule_id]
                if rule_id not in proof_rows:
                    proof_rows[rule_id] = {
                        "revision": verifier.panels[action]["revision"],
                        "observations": {key: verifier.state.primitive_validation_observations[key] for key in cert["pins"]},
                        "support": {
                            key: verifier.state.events_by_id[key].to_dict() for key in sorted(rule.evidence_event_ids)
                        },
                    }
                proof = proof_rows[rule_id]
                if expected is None:
                    counts["false_accepts"] += 1
                elif all(getattr(expected, key) == actual[key] for key in
                         ("added_states", "removed_states", "variable_deltas", "resulting_variables")):
                    counts["correct"] += 1
                    counts["affected_correct"] += action == affected
                else:
                    counts["wrong_outcomes"] += 1
            else:
                proof = None
                counts["held" if expected is not None else "correct_rejections"] += 1
                counts["affected_held"] += expected is not None and action == affected
            rows.append({"result": actual, "proof": proof})
        results[action] = rows
    return dict(counts), results


def deliver_tick(verifier, protocol, world, affected, change, minimum, schedule, tick):
    """Return delivered observation count and whether current evidence refuted the old rule."""
    count, detected = 0, False
    if schedule["notice_tick"] == tick:
        assert verifier.advance(affected, 2)
    if tick == schedule["ambiguous_tick"]:
        conditions = ["low"]
    elif tick == schedule["counterexample_tick"]:
        conditions = ["near_boundary" if change == "boundary" else "high"]
    elif tick == schedule["confirmation_tick"]:
        conditions = ["near_boundary", "high", "low"]
    else:
        conditions = []
    for condition in conditions:
        source, key, case = reading(protocol, world, change, minimum, affected, tick, condition, 2)
        cert = verifier.proofs.get(affected)
        if cert and not verify_primitive_transition(verifier.state, verifier.state.structural_primitives[cert["rule"]], case):
            detected = True
        assert verifier.observe(affected, 2, source, key, case)
        count += 1
    return count, detected


def setup_verifier(state, minima):
    catalog = {action: [] for action in minima}
    for row in state.structural_primitives.values():
        action = next(iter(row.input_conditions)).removeprefix("process:")
        catalog[action].append(row.id)
    assert all(len(ids) == 2 for ids in catalog.values())
    return ScopedPrimitiveValidation(state, catalog)


def evaluate_arm(protocol, world, affected, minima, events, queries, change, profile, full, root):
    costs = {}
    state = timed(costs, "training", train_events, RisaState(enable_candidate_discovery=False), events, OPTIONS)
    verifier = timed(costs, "setup", setup_verifier, state, minima)
    schedule = protocol["delivery"][profile]
    initial = None
    rows = []
    detected = None
    for tick in range(protocol["final_tick"] + 1):
        if tick == 0:
            for action, minimum in minima.items():
                for condition in ("near_boundary", "high", "low"):
                    source, key, case = reading(protocol, world, change, minimum, action, tick, condition, 1)
                    timed(costs, "deliver", verifier.observe, action, 1, source, key, case)
            observations = 0
        else:
            observations, mismatch = timed(costs, "deliver", deliver_tick, verifier, protocol, world, affected,
                                           change, minima[affected], schedule, tick)
            if (mismatch or tick == schedule["notice_tick"]) and detected is None:
                detected = tick
        scopes, checks = timed(costs, "verification", verifier.refresh, full=full)
        view = timed(costs, "view", deploy, verifier)
        drift = tick >= protocol["change_tick"]
        measured = timed(costs, "query", query_world, view, verifier, queries, minima, change, affected, drift)
        if initial is None:
            initial = measured[1]
        assert all(initial[action] == measured[1][action] for action in minima if action != affected)
        if tick >= schedule["confirmation_tick"]:
            assert all(row["proof"]["revision"] == 2 for row in measured[1][affected] if row["proof"])
            assert any(row["proof"] for row in measured[1][affected])
        directory = root / str(tick)
        timed(costs, "save", snapshot, directory, verifier)
        cold = timed(costs, "restore", restore, directory)
        cold_view = timed(costs, "restore", deploy, cold)
        assert measured == timed(costs, "cold_query", query_world, cold_view, cold, queries, minima,
                                 change, affected, drift)
        resaved = root / f"{tick}_audit"
        snapshot(resaved, cold)
        before = files(directory)
        assert before == files(resaved)
        rows.append(dict(
            tick=tick, observation_count=observations, rechecked_scopes=scopes, verification_checks=checks,
            detected=detected, counts=measured[0], results=sha256(canonical(measured[1])).hexdigest(),
            snapshot={name: sha256(raw).hexdigest() for name, raw in before.items()},
            bytes=sum(map(len, before.values())),
        ))
        verifier = cold
    return dict(rows=rows, costs=costs)


def run(protocol):
    reports = []
    for seed, width, change, profile in product(
        protocol["seeds"], protocol["scope_counts"], protocol["changes"], protocol["delivery"]
    ):
        world, affected, minima, events, queries = fixture(protocol, seed, width, change, profile)
        with TemporaryDirectory() as tmp:
            arms = {
                name: evaluate_arm(protocol, world, affected, minima, events, queries, change, profile, full,
                                   Path(tmp) / name)
                for name, full in (("full", True), ("scoped", False))
            }
        for whole, selective in zip(arms["full"]["rows"], arms["scoped"]["rows"], strict=True):
            assert {key: value for key, value in whole.items() if key not in {"rechecked_scopes", "verification_checks"}} == {
                key: value for key, value in selective.items() if key not in {"rechecked_scopes", "verification_checks"}
            }
        reports.append(dict(world=world, width=width, change=change, profile=profile, arms=arms))
    return reports


def same_results(first, second):
    def core(reports):
        return [{**report, "arms": {name: arm["rows"] for name, arm in report["arms"].items()}} for report in reports]
    return bool(first) and core(first) == core(second)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    data = MANIFEST.read_bytes()
    if sha256(data).hexdigest() != FROZEN_SHA256:
        raise ValueError("the frozen protocol changed")
    if args.compare:
        if not same_results(json.loads(args.report.read_bytes()), json.loads(args.compare.read_bytes())):
            raise ValueError("results, proof, detection, work or saved bytes changed")
        print("Results, proofs, detection, work and saved bytes agree.")
    else:
        args.report.write_bytes(canonical(run(json.loads(data))))
