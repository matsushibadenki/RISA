"""Compare episode evidence retrieval under fixed budgets with one planner."""

from argparse import ArgumentParser
from collections import Counter
from dataclasses import dataclass, replace
from hashlib import sha256
from itertools import product
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from experiments.compositional_holdout import training_episode
from experiments.grounding_representation_evaluation import grounding_proof, support_ids
from experiments.multilingual_event_evaluation import canonical, digest, timed
from risa.core.state import RisaState
from risa.engine.episode_evidence import EpisodeEvidence, EpisodeEvidenceRecord, EvidenceLocation
from risa.engine.episode_observation import EpisodeCompositionQuery, EpisodeObservationSearch, IntermediateObservation
from risa.engine.persistence import load_state, save_state
from risa.engine.runtime import TrainingOptions, train_events
from risa.evaluation.checkpoint_evidence import state_bytes


MANIFEST = Path(__file__).with_name("g3_distant_episode_evidence_manifest.json")
FROZEN = "f63b0e68bfbd885bdf6d8ab4e5efb03123d13d0ba1bbb6f92fb71b6f00fc977a"
ARMS = ("index", "near", "direct")


@dataclass(frozen=True)
class Probe:
    location: EvidenceLocation
    anchor: int
    states: tuple[str, ...]
    query: EpisodeCompositionQuery


@dataclass(frozen=True)
class Phase:
    deliveries: tuple[EpisodeEvidenceRecord, ...] = ()
    minimums: dict | None = None


def frozen_inputs():
    data = MANIFEST.read_bytes()
    if sha256(data).hexdigest() != FROZEN:
        raise ValueError("the frozen episode evidence manifest changed")
    return json.loads(data)


def fixture(protocol, seed, distance, distractors):
    records, probes, changed, shadow = [], [], [], []
    initial_truth = {}
    for binding in protocol["bindings"]:
        actor = f"observer_{seed}_{binding}"
        target = actor if binding == "self" else f"device_{actor}"
        roles = ("autonomous", "self_unit") if binding == "self" else ("operator", "remote_unit")
        for branch in ("a", "b"):
            episode = f"{actor}_{branch}"
            location = EvidenceLocation(episode, actor, target, "ticket", 0)
            ticket = f"ticket_{branch}"
            record = EpisodeEvidenceRecord(f"{episode}_original", location, IntermediateObservation((ticket,), revision=1))
            records.append(record)
            initial_truth[location] = ticket
            if branch == ("a" if seed % 4 == 1 else "b"):
                changed.append(record)
            for offset in range(distractors):
                local = EpisodeEvidenceRecord(f"{episode}_near_{offset:03d}", replace(location, position=distance - 1 - offset % 8),
                                              IntermediateObservation(("ticket_a",), revision=1))
                records.append(local)
            # A same-name record at the right position and with the same entities,
            # from an episode that the query did not observe.
            alias = EpisodeEvidenceRecord(f"{episode}_alias", replace(location, episode=f"{episode}_alias"),
                                          IntermediateObservation(("ticket_a",), revision=1))
            records.append(alias)
            shadow.append(alias)
            for goal, energy in (("done_a", 2), ("done_b", 2), ("done_a", 1)):
                query = EpisodeCompositionQuery("bridge", goal, actor, target, (roles[0],), (roles[1],),
                                                (("energy", energy),), protocol["max_steps"])
                probes.append(Probe(location, distance, ("staged",), query))

    revisions = tuple(replace(row, observation=IntermediateObservation((
        "ticket_b" if row.observation.states == ("ticket_a",) else "ticket_a",
    ), revision=2)) for row in changed)
    minimums = {row.location.episode: 2 for row in changed}
    corrected_truth = {**initial_truth, **{row.location: row.observation.states[0] for row in revisions}}
    withdrawn_truth = {**initial_truth, **{row.location: None for row in changed}}
    unrelated = replace(shadow[0], observation=IntermediateObservation(("ticket_b",), revision=2))
    phases = {
        "initial": (Phase(tuple(records)), initial_truth),
        "notice": (Phase(minimums=minimums), withdrawn_truth),
        "corrected": (Phase(revisions), corrected_truth),
        "resend": (Phase((*changed, *revisions)), corrected_truth),
        "unrelated": (Phase((unrelated,)), corrected_truth),
    }
    assert tuple(phases) == tuple(protocol["phases"])
    return tuple(probes), phases


def train(protocol, seed):
    state = RisaState(enable_candidate_discovery=False)
    events = [event for i in range(protocol["training_episodes"]) for event in training_episode(seed, "coupled", i)]
    train_events(state, events, TrainingOptions(enable_metabolism=False, enable_replay=False, enable_adaptation=False))
    return state


def update(store, phase, minimums):
    if phase.minimums:
        minimums.update(phase.minimums)
    return sum(store.submit(record) for record in phase.deliveries)


def prepare(state):
    return EpisodeObservationSearch(state, max_entries=0, enable_candidate_concepts=False), support_ids(state)


def batch(store, arm, state, session, supports, probes, minimums, budget, rounds):
    rows, work = [], Counter()
    for _ in range(rounds):
        for probe in probes:
            lookup = store.lookup(probe.location, minimum_revision=minimums.get(probe.location.episode, 1),
                                  budget=budget, near=probe.anchor if arm == "near" else None)
            work.update(reads=lookup.reads, candidates=lookup.candidates, fallbacks=int(lookup.fallback))
            observation = lookup.record
            version = observation.to_dict() if observation is not None else None
            if lookup.status != "ready":
                rows.append(dict(status=lookup.status, observed=version, result=None, proof={}))
                continue
            local = IntermediateObservation((*probe.states, *observation.observation.states),
                                            revision=observation.observation.revision)
            session.replace(observation.id, local)
            answer = session.query(observation.id, probe.query)
            proof = grounding_proof(state, answer.result, {"scope": "rule"}, supports)
            rows.append(dict(status="plan" if answer.result.primitive_ids else "reject", observed=version,
                             result=answer.result.to_dict(), proof=proof))
            work["planner_calls"] += 1
    return rows, work


def check_answers(probes, truth, rows, rounds):
    counts = Counter()
    for probe, row in zip(probes * rounds, rows, strict=True):
        ticket = truth[probe.location]
        expected = ticket is not None and probe.query.target_effect.endswith(ticket[-1]) and probe.query.variables[0][1] >= 2
        status = row["status"]
        counts[status] += 1
        if status == "plan":
            counts["false_accepts"] += not expected
            assert row["observed"]["observation"]["states"] == [ticket]
        elif status == "reject":
            counts["false_rejects"] += expected or ticket is None
        else:
            counts["valid_holds"] += expected
    return counts


def canonical_observations(store, minimums):
    return canonical({"records": store.to_dict(), "minimums": minimums})


def cold_replay(directory, state, store, minimums, arm, budget, probes, costs):
    with TemporaryDirectory(dir=directory) as scratch:
        root = Path(scratch)
        timed(costs, "save_state", save_state, state, root)
        observations = root / "observations.json"
        payload = timed(costs, "encode_observations", canonical_observations, store, minimums)
        timed(costs, "write_observations", observations.write_bytes, payload)
        restored = timed(costs, "restore_state", load_state, root)
        raw = timed(costs, "read_observations", observations.read_bytes)
        decoded = timed(costs, "decode_observations", json.loads, raw)
        cold = timed(costs, "restore_index", lambda: EpisodeEvidence.from_dict(decoded["records"], direct=arm == "direct"))
        session, supports = timed(costs, "cold_planner_setup", prepare, restored)
        results, work = timed(costs, "cold_queries", batch, cold, arm, restored, session, supports, probes, decoded["minimums"], budget, 1)
        state_raw = (root / "state.json").read_bytes()
        assert state_bytes(restored.to_dict()) == state_raw
        assert canonical_observations(cold, decoded["minimums"]) == raw == payload
    return results, work, (sha256(state_raw).hexdigest(), sha256(raw).hexdigest())


def run_arm(protocol, directory, state, probes, phases, arm, budget, training_cost):
    costs, minimums, summaries, exact = {"training": training_cost}, {}, {}, {}
    store = timed(costs, "index_setup", lambda: EpisodeEvidence(direct=arm == "direct"))
    session, supports = timed(costs, "planner_setup", prepare, state)
    rounds = protocol["query_rounds"]
    for stage, (phase, truth) in phases.items():
        changed = timed(costs, "updates", update, store, phase, minimums)
        results, work = timed(costs, "queries", batch, store, arm, state, session, supports, probes, minimums, budget, rounds)
        assert all(results[offset:offset + len(probes)] == results[:len(probes)]
                   for offset in range(0, len(results), len(probes)))
        first = results[:len(probes)]
        summary = dict(counts=check_answers(probes, truth, results, rounds), work=work, changed=changed,
                       outputs=digest(first))
        if stage in protocol["save_phases"]:
            cold, cold_work, snapshot = cold_replay(directory, state, store, minimums, arm, budget, probes, costs)
            assert cold == first
            summary.update(cold_work=cold_work, snapshot=snapshot, cold=len(cold))
        summaries[stage] = summary
        exact[stage] = first
    return dict(costs=costs, stages=summaries), exact


def run(protocol):
    worlds = []
    conditions = product(protocol["distances"], protocol["distractors_per_episode"], range(protocol["replicates"]))
    for index, (seed, (distance, distractors, _)) in enumerate(zip(protocol["seeds"], conditions, strict=True)):
        probes, phases = fixture(protocol, seed, distance, distractors)
        costs, cells = {}, {}
        state = timed(costs, "training", train, protocol, seed)
        reference = {}
        for budget in reversed(protocol["read_budgets"]):
            cell = {}
            offset = (index + budget) % len(ARMS)
            with TemporaryDirectory() as temp:
                for arm in ARMS[offset:] + ARMS[:offset]:
                    report, exact = run_arm(protocol, Path(temp), state, probes, phases, arm, budget, costs["training"])
                    cell[arm] = report
                    if budget == max(protocol["read_budgets"]):
                        assert exact == reference.setdefault("wide", exact)
                        assert not any(row["status"] == "budget" for batch in exact.values() for row in batch)
                    else:
                        for stage, rows in exact.items():
                            for row, expected in zip(rows, reference["wide"][stage], strict=True):
                                assert row["status"] == "budget" or row == expected
                    for stage, row in report["stages"].items():
                        if "snapshot" in row:
                            assert row["snapshot"] == reference.setdefault(stage, row["snapshot"])
                        assert not row["counts"]["false_accepts"] and not row["counts"]["false_rejects"]
                        if budget == max(protocol["read_budgets"]):
                            assert not row["counts"]["valid_holds"]
                            assert set(row["counts"]) <= {"plan", "reject", "stale", "false_accepts", "false_rejects", "valid_holds"}
            cells[str(budget)] = cell
        worlds.append(dict(seed=seed, distance=distance, distractors=distractors, budgets=cells))
        print(f"Exact episode evidence comparison for {seed}", flush=True)
    sem = semantic_rows(worlds)
    return dict(frozen=FROZEN, worlds=worlds, semantic_sha256=digest(sem), summary=summarize(worlds, protocol))


def semantic_rows(worlds):
    return [(row["seed"], {budget: {arm: report["stages"] for arm, report in cell.items()}
                          for budget, cell in row["budgets"].items()}) for row in worlds]


def summarize(worlds, protocol):
    summary = {}
    for budget in protocol["read_budgets"]:
        key = str(budget)
        summary[key] = cell = {}
        for arm in ARMS:
            totals, counts, work, cold_work, costs = (Counter() for _ in range(5))
            for world in worlds:
                track = world["budgets"][key][arm]
                for stage, clock in track["costs"].items():
                    totals.update(clock)
                    costs[stage] += clock["cpu"]
                for stage in track["stages"].values():
                    counts.update(stage["counts"])
                    work.update(stage["work"])
                    cold_work.update(stage.get("cold_work", {}))
            cell[arm] = dict(total=totals, counts=counts, work=work, cold_work=cold_work, cpu_by_phase=costs)
        cell["direct_cpu_reduction"] = 1 - cell["direct"]["total"]["cpu"] / cell["index"]["total"]["cpu"]
    summary["gate"] = summary[str(max(protocol["read_budgets"]))]["direct_cpu_reduction"] >= protocol["min_total_cpu_reduction"]
    return summary


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    protocol = frozen_inputs()
    if args.compare:
        first, second = (json.loads(path.read_bytes()) for path in (args.report, args.compare))
        rows = semantic_rows(first["worlds"])
        if ([row[0] for row in rows] != protocol["seeds"] or rows != semantic_rows(second["worlds"]) or any(
                item["frozen"] != FROZEN or item["semantic_sha256"] != digest(rows) for item in (first, second))):
            raise ValueError("episode evidence results or saved content changed")
        print(first["semantic_sha256"])
    else:
        report = run(protocol)
        args.report.write_bytes(canonical(report) + b"\n")
        print(report["summary"]["gate"])
