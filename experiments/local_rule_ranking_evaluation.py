"""Compare origin-aware rule ranking with support count and native search order."""

from argparse import ArgumentParser
from collections import Counter
from dataclasses import dataclass, replace
from hashlib import sha256
from itertools import product
import json
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from time import perf_counter, process_time

from risa.core.models import Event, StateVariableSpec, TransitionApplication
from risa.core.state import RisaState
from risa.engine.composer import _primitive_score, compose_to_effect
from risa.engine.graph_builder import normalize_label
from risa.engine.persistence import load_state, save_state
from risa.engine.primitive_validation import (
    PrimitiveValidationCase, publish_validation_observation, validate_primitive_observations,
    verify_primitive_transition,
)
from risa.engine.runtime import TrainingOptions, train_events
from risa.evaluation.local_rule_ranking import LocalRuleRanking

MANIFEST = Path(__file__).with_name("g5_local_rule_ranking_manifest.json")
FROZEN_SHA256 = "8630532a8f9a619c0ac77edb65d2680fc74663f4a9ae18f6846c706589c64407"
POLICIES = ("current", "support_count", "local")
OPTIONS = TrainingOptions(enable_metabolism=False, enable_replay=False, enable_adaptation=False)


@dataclass(frozen=True)
class World:
    id: str
    action: str
    goal: str
    badges: tuple[str, ...]
    energy_minimum: int
    energy_delta: int
    energy_capacity: int
    consume_token: bool


@dataclass(frozen=True)
class Reading:
    key: str
    origin: str
    badge: str
    intact: PrimitiveValidationCase
    missing: PrimitiveValidationCase


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def timed(costs, stage, function, *args, **kwargs):
    begin_cpu, begin_wall = process_time(), perf_counter()
    result = function(*args, **kwargs)
    cost = costs.setdefault(stage, dict(cpu=0., wall=0.))
    cost["cpu"] += process_time() - begin_cpu
    cost["wall"] += perf_counter() - begin_wall
    return result


def inputs(world, badge, actor, control, offset=0):
    roles = ["visitor" if control == "wrong_actor_role" else "operator"]
    target_roles = ["cargo" if control == "wrong_target_role" else "device"]
    return dict(
        actor=actor, target=actor if control == "same_identity" else f"{actor}_target",
        actor_roles=roles, target_roles=target_roles,
        start_states=[badge, "ready"] + ([] if control == "missing_connection" else ["connected"])
        + ([] if control == "missing_token" else ["token"]) + (["ambient"] if offset % 2 else []),
        start_variables={"energy": 0 if control == "low_energy" else world.energy_minimum + offset + 1},
        max_steps=int(control != "no_budget"),
    )


def truth(world, badge, query, available):
    """Independent world outcome, including resource changes and consumption."""
    energy = query["start_variables"]["energy"]
    if (
        not available or query["actor"] == query["target"] or not query["max_steps"]
        or query["actor_roles"] != ["operator"] or query["target_roles"] != ["device"]
        or not {badge, "ready", "token", "connected"} <= set(query["start_states"])
        or energy < world.energy_minimum
    ):
        return None
    effects = sorted([world.goal, "audited"])
    removed = ["token"] if world.consume_token else []
    return TransitionApplication(
        added_states=effects,
        removed_states=removed,
        resulting_states=sorted(set(query["start_states"]).difference(removed).union(effects)),
        variable_deltas={"energy": world.energy_delta},
        resulting_variables={"energy": energy + world.energy_delta},
    )


def observation(world, badge, actor, control, available, offset=0):
    query = inputs(world, badge, actor, control, offset)
    return PrimitiveValidationCase(
        query["actor"], query["target"], tuple(query["actor_roles"]), tuple(query["target_roles"]),
        tuple(query["start_states"]), tuple(query["start_variables"].items()),
        truth(world, badge, query, available), world.action,
    )


def training_events(world, repetitions):
    events = []
    for badge, count in zip(world.badges, repetitions, strict=True):
        for repeat in range(count):
            actor = f"{world.id}_training_{badge}_{repeat}"
            event = Event(
                id=actor, timestamp=len(events) + 1, actor=actor, target=f"{actor}_target",
                actor_roles=["operator"], target_roles=["device"], action=world.action,
                episode_id=actor, source=f"{world.id}_training",
                preconditions=[badge, "ready", "token", "connected"],
                observed_states_before=[badge, "ready", "token", "connected"], before_state_observed=True,
                observed_effects=[world.goal, "audited"],
                consumed_states=["token"] if world.consume_token else [],
                numeric_preconditions={"energy": world.energy_minimum},
                state_variable_deltas={"energy": world.energy_delta},
                state_variable_specs={"energy": StateVariableSpec("units", 0, world.energy_capacity)},
            )
            events.append(event)
    return events


def reading(world, interval, badge, name, origin, available):
    actor = f"{world.id}_ranking_{interval}_{badge}_{name}"
    return Reading(
        actor, f"{world.id}_ranking_origin_{origin}", badge,
        observation(world, badge, actor, "intact", available),
        observation(world, badge, actor, "missing_connection", available),
    )


def fixture(manifest, family, profile, seed):
    settings = manifest["profiles"][profile]
    rng = Random(seed)
    world_id = f"{family}_{profile}_{seed}"
    labels = tuple(f"badge_{value}" for value in rng.sample(range(100, 999), len(manifest["training_repeats"])))
    world = World(
        world_id, f"apply_{world_id}", f"done_{world_id}", labels,
        energy_capacity=manifest["energy_capacity"], **manifest["families"][family],
    )
    regimes = rng.sample(labels, len(labels))
    count = manifest["active_rules"]
    groups = {"A": regimes[:count], "B": regimes[count:2 * count]}
    by_interval = []
    for interval, regime in enumerate(settings["regimes"]):
        available = groups[regime]
        signals = []
        for badge in labels:
            if settings["return_signals"] == "partial" and interval == 2 and badge != available[0]:
                continue
            for origin in range(manifest["origins_per_rule"]):
                # A single faulty origin misreads the one observable returning rule.
                seen = badge in available
                if settings["return_signals"] == "partial" and interval == 2 and origin == 0:
                    seen = False
                signals.append(reading(world, interval, badge, f"signal_{origin}", origin, seen))
        copies = settings["alias_copies"]
        if copies:
            decoy = next(badge for badge in regimes if badge not in available)
            original = reading(world, interval, decoy, "faulty", "shared", True)
            signals += [original, original]
            signals.extend(reading(world, interval, decoy, f"alias_{i}", "shared", True) for i in range(copies))
        rng.shuffle(signals)

        validation = {}
        for badge in labels:
            validation[badge] = []
            for index, control in enumerate(manifest["query_controls"]):
                if control == "no_budget":
                    continue
                actor = f"{world_id}_verification_{interval}_{badge}_{control}"
                case = observation(world, badge, actor, control, badge in available, index % 2)
                validation[badge].append((f"{world_id}_verification_source_{index % 2}", control, case))
        panel = []
        for badge, control, repeat in product(labels, manifest["query_controls"], range(manifest["query_repeats"])):
            actor = f"{world_id}_measurement_{interval}_{badge}_{control}_{repeat}"
            query = inputs(world, badge, actor, control, repeat)
            panel.append((badge, query, truth(world, badge, query, badge in available)))
        rng.shuffle(panel)

        active_entities = [
            {entity for row in signals for entity in (row.intact.actor, row.intact.target)},
            {entity for cases in validation.values() for _, _, case in cases for entity in (case.actor, case.target)},
            {entity for _, query, _ in panel for entity in (query["actor"], query["target"])},
        ]
        assert not any(first & second for i, first in enumerate(active_entities) for second in active_entities[i + 1:])
        by_interval.append((regime, signals, validation, panel))
    events = training_events(world, manifest["training_repeats"])
    assert all(event.actor.startswith(f"{world_id}_training_") for event in events)
    return world, events, by_interval


def classify(state, row, reading):
    """Use measured matched outcomes; leave unrelated readings unscored."""
    if reading.missing.expected is not None or not verify_primitive_transition(state, row, reading.missing):
        return None
    consistent = verify_primitive_transition(state, row, reading.intact)
    if reading.intact.expected is not None:
        return True if consistent else None
    return None if consistent else False


def same_case(first, second):
    # Primitive verification reads concrete identities only for same/different
    # actor–target binding. Preserve every other verification input.
    first_same = normalize_label(first.actor) == normalize_label(first.target)
    second_same = normalize_label(second.actor) == normalize_label(second.target)
    return first_same == second_same and replace(first, actor=second.actor, target=second.target) == second


def rank_interval(policy, trained, variants, discovery, counts, ranking, interval, signals):
    if policy == "current":
        return discovery
    if policy == "support_count":
        counts.update(variants[reading.badge] for reading in signals if reading.intact.expected is not None)
        return sorted(discovery, key=lambda rule_id: -counts[rule_id])
    ranking.advance(interval)
    last_by_origin = {}
    for reading in signals:
        rule_id = variants[reading.badge]
        key = (rule_id, reading.origin)
        previous = last_by_origin.get(key)
        if (previous is not None and same_case(previous[0].intact, reading.intact)
                and same_case(previous[0].missing, reading.missing)):
            vote = previous[1]
        else:
            vote = classify(trained, trained.structural_primitives[rule_id], reading)
            last_by_origin[key] = (reading, vote)
        if vote is not None:
            ranking.observe(rule_id, reading.origin, supported=vote)
    return ranking.order(discovery)


def verify_selection(trained, badges, selected, panels, interval):
    # New verification epoch. The shared learner and its observations remain
    # intact. Only selected rows with a current, complete panel may execute.
    state = replace(
        trained, structural_primitives={key: replace(row, adopted=False, validation_observation_revisions={})
                                       for key, row in trained.structural_primitives.items()},
        primitive_validation_observations={},
    )
    labels = 0
    for rule_id in selected:
        badge = badges[rule_id]
        refs = []
        for source, control, case in panels[badge]:
            observation_id = f"{badge}_{control}"
            revision = interval + 1
            publish_validation_observation(state, source, observation_id, revision, case)
            refs.append((source, observation_id, revision))
        labels += len(refs)
        row = state.structural_primitives[rule_id]
        row.adopted = validate_primitive_observations(state, rule_id, refs)
    return state, labels


def retained_proof(state, rule_id):
    row = state.structural_primitives[rule_id]
    pins = row.validation_observation_revisions
    assert row.adopted and pins
    assert all(state.primitive_validation_observations[key]["revision"] == revision
               for key, revision in pins.items())
    return dict(
        rule=row.to_dict(),
        support={key: state.events_by_id[key].to_dict() for key in sorted(row.evidence_event_ids)},
        verification={key: state.primitive_validation_observations[key] for key in sorted(pins)},
    )


def measure(state, world, panel):
    counts = Counter(positive=0, negative=0, correct=0, false_accepts=0, missed=0, wrong_outcomes=0)
    work = Counter()
    replies, proofs = [], {}
    for _, query, expected in panel:
        diagnostics = {}
        answer = compose_to_effect(state, world.action, world.goal, **query,
                                   enable_candidate_concepts=False, search_diagnostics=diagnostics)
        replies.append(answer.to_dict())
        work.update(diagnostics)
        accepted = bool(answer.primitive_ids)
        if expected is None:
            counts["negative"] += 1
            counts["false_accepts"] += accepted
        else:
            counts["positive"] += 1
            counts["missed"] += not accepted
            if accepted:
                exact = len(answer.primitive_ids) == 1 and all(
                    getattr(expected, name) == getattr(answer, name)
                    for name in ("added_states", "removed_states", "variable_deltas", "resulting_variables")
                )
                counts["correct"] += exact
                counts["wrong_outcomes"] += not exact
        for rule_id in answer.primitive_ids:
            if rule_id not in proofs:
                proofs[rule_id] = retained_proof(state, rule_id)
    return dict(counts=dict(counts), work=dict(work), replies=replies, proofs=proofs)


def save_snapshot(directory, state, ranking, counts):
    save_state(state, directory)
    (directory / "ranking.json").write_text(
        json.dumps(dict(local=ranking.to_dict() if ranking else None, counts=dict(counts)),
                   sort_keys=True, separators=(",", ":")), encoding="utf-8",
    )


def restore_snapshot(directory):
    sidecar = json.loads((directory / "ranking.json").read_text(encoding="utf-8"))
    ranking = LocalRuleRanking.from_dict(sidecar["local"]) if sidecar["local"] else None
    return load_state(directory), ranking, Counter(sidecar["counts"])


def snapshot_bytes(directory):
    return {name: (directory / name).read_bytes() for name in ("state.json", "ranking.json")}


def run_arm(manifest, world, trained, by_interval, policy, slots, directory):
    discovery = sorted(trained.structural_primitives, key=lambda key: (-_primitive_score(
        trained.structural_primitives[key], set()), key))
    variants = {}
    for badge in world.badges:
        rule_id, = (row.id for row in trained.structural_primitives.values()
                    if f"state:{badge}" in row.input_state_conditions)
        variants[badge] = rule_id
    badges = {key: badge for badge, key in variants.items()}
    counts = Counter({key: len(trained.structural_primitives[key].evidence_event_ids)
                      for key in discovery}) if policy == "support_count" else Counter()
    ranking = LocalRuleRanking(manifest["max_origins"]) if policy == "local" else None
    intervals = []
    costs = {}
    for interval, (regime, signals, panels, queries) in enumerate(by_interval):
        # The cold copy is the starting point for the next interval.
        order = timed(costs, "ranking", rank_interval, policy, trained, variants, discovery,
                      counts, ranking, interval, signals)
        selected = order[:slots]
        state, labels = timed(costs, "verification", verify_selection, trained, badges, selected, panels, interval)
        answers = timed(costs, "query", measure, state, world, queries)
        path = directory / str(interval)
        timed(costs, "save", save_snapshot, path, state, ranking, counts)
        raw = snapshot_bytes(path)
        restored, cold_ranking, cold_counts = timed(costs, "restore", restore_snapshot, path)
        assert cold_counts == counts
        if ranking is not None:
            assert cold_ranking.to_dict() == ranking.to_dict()
            assert cold_ranking.order(discovery) == order
        assert answers == timed(costs, "cold_query", measure, restored, world, queries)
        resaved = directory / f"{interval}_verified"
        save_snapshot(resaved, restored, cold_ranking, cold_counts)
        assert raw == snapshot_bytes(resaved)
        intervals.append(dict(
            regime=regime, selected=selected, candidate_checks=len(selected), verification_labels=labels,
            verified=[key for key in discovery if state.structural_primitives[key].adopted],
            ranking_deliveries=len(signals), counts=answers["counts"], work=answers["work"],
            result_sha256=digest(answers), snapshot_sha256={name: sha256(data).hexdigest() for name, data in raw.items()},
            saved_bytes=sum(map(len, raw.values())), ranking_bytes=len(raw["ranking.json"]),
        ))
        ranking, counts = cold_ranking, cold_counts
    return dict(intervals=intervals, costs=costs)


def run(manifest):
    rows = []
    cases = product(manifest["families"], manifest["profiles"], manifest["seeds"])
    for family, profile, seed in cases:
        world, events, by_interval = fixture(manifest, family, profile, seed)
        training_cost = {}
        trained = timed(training_cost, "training", train_events, RisaState(), events, OPTIONS)
        initial_digest = digest(trained.to_dict())
        assert len(trained.structural_primitives) == len(world.badges)
        signatures = {}
        with TemporaryDirectory() as directory:
            for slots, policy in product(manifest["budgets"], POLICIES):
                row = run_arm(manifest, world, trained, by_interval, policy, slots,
                              Path(directory) / f"{policy}_{slots}")
                assert all(
                    phase["candidate_checks"] == slots and phase["verification_labels"] == slots * 7
                    and phase["counts"]["false_accepts"] <= manifest["acceptance"]["max_false_accepts"]
                    and not phase["counts"]["wrong_outcomes"] for phase in row["intervals"]
                )
                for index, phase in enumerate(row["intervals"]):
                    key = (index, tuple(phase["verified"]))
                    assert signatures.setdefault(key, phase["result_sha256"]) == phase["result_sha256"]
                rows.append(dict(world=world.id, profile=profile, family=family, slots=slots, policy=policy,
                                 training_cost=training_cost["training"], **row))
        assert initial_digest == digest(trained.to_dict())
    gate = manifest["acceptance"]
    if gate["improve_aliased_positive_answers_over_both_controls"] and "aliased" in manifest["profiles"]:
        scores = Counter()
        for row in rows:
            if row["slots"] == gate["primary_budget"] and row["profile"] == "aliased":
                scores[row["policy"]] += sum(phase["counts"]["correct"] for phase in row["intervals"])
        assert scores["local"] > max(scores["current"], scores["support_count"])
    return rows


def compare_runs(first, second):
    def fingerprints(rows):
        return [{key: value for key, value in row.items() if key not in {"costs", "training_cost"}} for row in rows]

    if not first or fingerprints(first) != fingerprints(second):
        raise ValueError("snapshot, result, selection or work disagreement")


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    if args.compare:
        compare_runs(json.loads(args.report.read_bytes()), json.loads(args.compare.read_bytes()))
    else:
        data = MANIFEST.read_bytes()
        if sha256(data).hexdigest() != FROZEN_SHA256:
            raise ValueError("the frozen evaluation protocol changed")
        args.report.write_text(json.dumps(run(json.loads(data)), indent=2, sort_keys=True) + "\n")
