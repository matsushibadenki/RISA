"""Select long-plan trials offline using synthetic starts derived from training only."""
import argparse
from copy import deepcopy
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
import random
from time import process_time

from experiments.competing_signatures_evaluation import (
    OPTIONS, contract_for_variant, make_panel, measure, validate,
)
from experiments.discovered_plan_evaluation import chain_proposals, compare_roundtrip, training
from risa.core.state import RisaState
from risa.engine.candidate_discovery import candidate_evaluation_view
from risa.engine.composer import _compose_adopted_candidate_plan
from risa.engine.long_candidate_discovery import select_rehearsed_candidates
from risa.engine.runtime import train_events

MANIFEST = Path(__file__).with_name("g3_offline_rehearsal_manifest.json")
QUERY_MANIFEST = Path(__file__).with_name("g3_query_rehearsal_manifest.json")


def rehearse(model, proposal):
    """Can this chain run with just its first step's state and enough resources?"""
    schema = proposal.structural_schema
    steps = schema["steps"]
    # Work backwards from the final lower bounds to find a starting balance.
    # The forward executor also checks upper bounds, consumption and replacement.
    balances = {}
    for step in reversed(steps):
        for name, change in step["state_variable_deltas"].items():
            spec = model.state_variable_specs.get(name)
            minimum = spec.minimum if spec and spec.minimum is not None else 0
            balances[name] = max(minimum, balances.get(name, minimum) - change)
        for name, amount in step["numeric_preconditions"].items():
            balances[name] = max(amount, balances.get(name, amount))
    initial = {f"state:{name}" for name in steps[0]["requires"]}
    # Execute only the trial schema. Fallback search or other candidates
    # could otherwise make an infeasible trial appear successful.
    return _compose_adopted_candidate_plan(
        model, [proposal], steps[0]["action"], schema["goal_effects"][0],
        initial, balances, len(steps),
    ) is not None


def select_trials(model, policy, slots):
    proposals = chain_proposals(model)
    if policy == "rank" or len(proposals) <= slots:
        return proposals[:slots]
    # Retain length priority. Reorder only the group straddling the cut.
    cutoff = len(proposals[slots - 1].structural_schema["steps"])
    selected = []
    passed, blocked = [], []
    for proposal in proposals:
        length = len(proposal.structural_schema["steps"])
        if length > cutoff:
            selected.append(proposal)
        elif length == cutoff:
            (passed if rehearse(model, proposal) else blocked).append(proposal)
    if policy == "diverse" and passed and blocked:
        selected.extend([passed.pop(0), blocked.pop(0)])
    elif policy not in {"self_contained", "diverse"}:
        raise ValueError(policy)
    return (selected + passed + blocked)[:slots]


def build_world(protocol, base, family, seed):
    rng = random.Random(seed)
    contract = base["families"][family]
    world = f"offline_{family}_{seed}"
    actions = [f"{family}_{i}" for i in rng.sample(range(100, 1000), len(contract["steps"]))]
    variants = list(range(protocol["width"]))
    rng.shuffle(variants)
    external = variants[:protocol["external_signatures"]]
    minimal = variants[protocol["external_signatures"]:]
    profiles = {"minimal": minimal, "external": external, "mixed": [minimal[0], external[0]]}
    contracts, events = [], []
    for variant in range(protocol["width"]):
        rule = contract_for_variant(contract, variant, True, base["variant_rule"])
        if variant in external:
            token = f"token_{variant}"
            rule["steps"][protocol["required_from_step"]]["requires"].append(token)
            # Held-out positive requests supply this state independently.
            rule["start_states"] = [token, *rule["start_states"]]
        contracts.append(rule)
        for event in training(rule, actions, f"{world}_{variant}", base["observations_per_pair"]):
            event.timestamp = len(events) + 1
            events.append(event)
    return world, actions, contracts, events, profiles, variants


def evaluate_world(protocol, base, family, seed):
    world, actions, contracts, events, profiles, variants = build_world(protocol, base, family, seed)
    start = process_time()
    trained = train_events(RisaState(enable_long_candidate_discovery=True), events, OPTIONS)
    training_cpu = process_time() - start
    original = trained.to_dict()
    choices = {}
    history_entities = set()
    for policy in protocol["policies"]:
        positions = protocol.get("history_positions", {}).get(policy)
        if positions:
            history = make_panel(
                dict(base, queries_per_signature_and_control=protocol["history_repeats"]),
                contracts, [variants[i] for i in positions], world, f"wake_{policy}",
            )
            queries = [dict(case.query, start_action=actions[0], target_effect=contracts[variant]["goal"])
                       for variant, case in history]
            history_entities.update(q[key] for q in queries for key in ("actor", "target"))
        start = process_time()
        if positions:
            selected = select_rehearsed_candidates(trained, queries, slots=protocol["adoption_slots"])
        elif policy == "all_four":
            selected = chain_proposals(trained)[:protocol["width"]]
        else:
            selected = select_trials(trained, policy, protocol["adoption_slots"])
        ids = [c.id for c in selected]
        choices[policy] = (ids, process_time() - start)
    assert trained.to_dict() == original
    rows = []
    for profile in protocol["query_profiles"]:
        panels = {name: make_panel(base, contracts, profiles[profile], f"{world}_{profile}", name)
                  for name in ("development", "final", "measurement")}
        seen = {item for event in events for item in (event.id, event.actor, event.target)}
        assert not seen.intersection(history_entities)
        seen.update(history_entities)
        for panel in panels.values():
            identities = {item for _, case in panel for item in (case.id, case.query["actor"], case.query["target"])}
            assert not seen.intersection(identities)
            seen.update(identities)
        for policy, (ids, selection_cpu) in choices.items():
            model = deepcopy(trained)
            proposals = [model.unnamed_concept_candidates[key] for key in ids]
            start = process_time()
            config = dict(base, adoption=dict(base["adoption"], candidates_per_world=len(ids)))
            validation, _ = validate(model, proposals, config, contracts, actions, panels, seed, candidate_evaluation_view)
            validation_cpu = process_time() - start
            metrics = compare_roundtrip(model, partial(
                measure, contracts=contracts, actions=actions, panel=panels["measurement"], enabled=True,
            ))
            assert model.events_by_id == trained.events_by_id
            rows.append(dict(world=world, profile=profile, policy=policy, selected=ids,
                             training_cpu=training_cpu, selection_cpu=selection_cpu,
                             validation_cpu=validation_cpu, validation=validation, **metrics))
    return rows


def evaluate(protocol):
    raw = MANIFEST.with_name(protocol["base_manifest"]).read_bytes()
    if sha256(raw).hexdigest() != protocol["base_sha256"]:
        raise ValueError("Unexpected competing-signature protocol revision")
    base = json.loads(raw)
    assert protocol["adoption_slots"] == base["adoption"]["candidates_per_world"]
    return [row for family in base["families"] for seed in protocol["seeds"]
            for row in evaluate_world(protocol, base, family, seed)]


def compare_runs(first, second):
    """Compare deterministic payloads and summarize CPU per policy and profile."""
    def payload(rows):
        return [{k: v for k, v in row.items() if not k.endswith("_cpu")} for row in rows]

    if not first or payload(first) != payload(second):
        raise ValueError("The two runs disagree or contain no measurements")
    for rows in (first, second):
        reference = {r["world"]: r for r in rows if r["policy"] == "all_four"}
        for row in rows:
            if row["policy"] == "stable":
                full = reference[row["world"]]
                assert row["results"] == full["results"] and row["work"] == full["work"]
        for profile, policy in sorted({(r["profile"], r["policy"]) for r in rows}):
            group = [r for r in rows if (r["profile"], r["policy"]) == (profile, policy)]
            cpu = sum(value for r in group for key, value in r.items() if key.endswith("_cpu"))
            print(profile, policy, "solved", sum(r["solved"] for r in group),
                  "false accepts", sum(r["false_accepts"] for r in group),
                  "CPU ms", round(cpu * 1000, 1))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--query-history", action="store_true")
    parser.add_argument("--compare", type=Path, help="Compare two existing reports and print totals.")
    args = parser.parse_args()
    if args.compare:
        compare_runs(json.loads(args.report.read_text()), json.loads(args.compare.read_text()))
    else:
        source = QUERY_MANIFEST if args.query_history else MANIFEST
        args.report.write_text(json.dumps(evaluate(json.loads(source.read_text())), sort_keys=True) + "\n")
