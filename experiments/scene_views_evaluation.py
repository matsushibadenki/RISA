"""Audit scene-level adoption under duplicated readings and a misleading indicator."""
import argparse
from collections import defaultdict
from copy import deepcopy
from dataclasses import replace
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
import random
from time import process_time

from experiments.competing_signatures_evaluation import OPTIONS, make_panel, measure, validate
from experiments.discovered_plan_evaluation import chain_proposals, compare_roundtrip, replay_valid
from experiments.factorized_table import IncrementalFactorizedTable
from experiments.offline_rehearsal_evaluation import build_world
from experiments.plan_payback_evaluation import comparable_payload
from risa.core.state import RisaState
from risa.engine.candidate_discovery import candidate_evaluation_view
from risa.engine.long_candidate_discovery import discover_long_candidates
from risa.engine.runtime import train_events

MANIFEST = Path(__file__).with_name("g3_scene_views_manifest.json")


def use_proxy(contracts, events, external, step):
    """Deliberately record a lamp as the requirement in two training signatures."""
    mapping = {f"token_{v}": f"lamp_{v}" for v in external}
    observed = deepcopy(contracts)
    for v in external:
        rule = observed[v]["steps"][step]
        rule["requires"] = [mapping.get(s, s) for s in rule["requires"]]
    for event in events:
        event.preconditions = [mapping.get(s, s) for s in event.preconditions]
        event.observed_states_before = [mapping.get(s, s) for s in event.observed_states_before]
    return observed


def render_panel(protocol, base, contracts, actions, variants, world, partition, positives, mode):
    # Partition-specific streams keep the same scenes nested across label budgets.
    measurement = partition == "measurement"
    negatives = positives if measurement else protocol["negative_scenes_per_control"]
    cases = make_panel(dict(base, queries_per_signature_and_control=max(positives, negatives)),
                       contracts, variants, world, partition)
    panel, origins = [], []
    counts = defaultdict(int)
    for v, case in cases:
        key = v, case.control
        if counts[key] >= (positives if case.control == "valid" else negatives):
            continue
        counts[key] += 1
        token, lamp = f"token_{v}", f"lamp_{v}"
        states = list(case.query["start_states"])
        external = token in contracts[v]["start_states"]
        if external and case.control == "lost_state":
            # Missing real permission. Keep the badge and all other requirements.
            states = [s for s in contracts[v]["start_states"] if s != token]
        if case.control != "energy":
            case.query["start_variables"]["energy"] = random.Random(case.id).randint(*protocol["energy_range"])
        # Label once from the true transition system, before rendering any lamp.
        case.query["start_states"] = states
        possible = any(replay_valid(contract, actions, case.query, actions) is not None
                       for contract in contracts)
        if possible != (case.control == "valid"):
            raise ValueError(f"unexpected scene label {case.id}")
        readings = ("on",) if mode == "lamp_on" else ("original",)
        if mode in ("copy_rows", "copy_grouped"):
            readings += ("copy",)
        elif mode in ("paired", "paired_reuse"):
            readings += ("on",)
        elif mode == "lamp_off_on":
            readings = ("off", "on")
        for reading in readings:
            observed = list(states)
            if external and (reading == "on" or (reading != "off" and token in states)):
                observed.append(lamp)
            if reading != "original":
                observed.reverse()
            view_id = case.id if reading == "original" else f"{case.id}:{reading}"
            panel.append((v, replace(case, id=view_id, query=dict(case.query, start_states=observed))))
            origins.append(case.id)
    return panel, origins


def evaluate_world(protocol, base, family, seed, proxy):
    world, actions, truth, events, profiles, variants = build_world(protocol, base, family, seed)
    observed = (use_proxy(truth, events, profiles["external"], protocol["required_from_step"])
                if proxy else truth)
    start = process_time()
    learned = train_events(RisaState(), events, OPTIONS)
    training_cpu = process_time() - start
    start = process_time()
    table, _, _ = IncrementalFactorizedTable().refresh(learned, learned.events_by_id)
    table_cpu = process_time() - start
    learned.enable_long_candidate_discovery = True
    start = process_time()
    learned.unnamed_concept_candidates.update(discover_long_candidates(learned, {}))
    proposal_cpu = process_time() - start
    render = partial(render_panel, protocol, base, truth, actions, variants, world)
    test, _ = render("measurement", protocol["measurement_repeats"], "paired")
    config = dict(base, adoption=dict(base["adoption"], candidates_per_world=protocol["width"]))
    nuisance = {f"lamp_{v}" for v in profiles["external"]}
    budgets = ([protocol["proxy_positive_scenes"]] if proxy
               else protocol["positive_scenes_per_signature_per_partition"])
    modes = protocol["proxy_modes" if proxy else "clean_modes"]
    rows = []
    arms = [(0, "table")] + [(n, m) for n in budgets for m in modes]
    for positives, mode in arms:
        validation = []
        diagnostics = {}
        label_cpu = validation_cpu = 0.0
        scenes = views = adopted = 0
        if mode == "table":
            model = table
            build_cpu = table_cpu
        else:
            # Independent branches start at the common discovery checkpoint.
            model = deepcopy(learned)
            build_cpu = proposal_cpu
            start = process_time()
            panels, origins = {}, {}
            for partition in ("development", "final"):
                panels[partition], origins[partition] = render(partition, positives, mode)
                scenes += len(set(origins[partition]))
                views += len(panels[partition])
            label_cpu = process_time() - start
            seen = {key for e in events for key in (e.id, e.episode_id, e.actor, e.target)}
            for panel in [*panels.values(), test]:
                ids = {key for _, case in panel for key in (case.id, case.query["actor"], case.query["target"])}
                assert not seen.intersection(ids)
                seen.update(ids)
            start = process_time()
            proposals = chain_proposals(model)[:protocol["width"]]
            validation, _ = validate(
                model, proposals, config, observed, actions, panels, seed, candidate_evaluation_view,
                scene_ids=None if mode == "copy_rows" else origins, nuisance_states=nuisance,
                reuse_views=mode == "paired_reuse", diagnostics=diagnostics,
            )
            validation_cpu = process_time() - start
            adopted = sum(p.lifecycle_status == "adopted" for p in proposals)
        quality = compare_roundtrip(model, partial(
            measure, contracts=observed, actions=actions, panel=test, enabled=mode != "table",
        ))
        assert not quality["invalid_plans"] and not quality["over_budget"]
        if not proxy or mode in ("paired", "paired_reuse", "lamp_on"):
            assert not quality["false_accepts"]
            assert quality["results"][::2] == quality["results"][1::2]
        total_cpu = (training_cpu + build_cpu + label_cpu + validation_cpu
                     + sum(quality[k] for k in ("query_cpu", "save_cpu", "restore_cpu")))
        rows.append(dict(world=world, proxy=proxy, positives=positives, mode=mode, scenes=scenes,
                         views=views, adopted=adopted, validation=validation, quality=quality,
                         planner_calls=diagnostics.get("planner_calls", 0),
                         training_cpu=training_cpu, build_cpu=build_cpu, label_cpu=label_cpu,
                         validation_cpu=validation_cpu, total_cpu=total_cpu))
    for n in budgets:
        matched = {r["mode"]: r for r in rows if r["positives"] == n}
        if "copy_grouped" in matched and "single" in matched:
            def decisions(row):
                return [(v["id"], v["partition"], v["gain"], v["lower"], v["status"])
                        for v in row["validation"]]
            assert decisions(matched["copy_grouped"]) == decisions(matched["single"])
        if "paired_reuse" in matched:
            reference, optimized = matched["paired"], matched["paired_reuse"]
            assert reference["validation"] == optimized["validation"]
            for key in ("results", "work", "snapshot_sha256"):
                assert reference["quality"][key] == optimized["quality"][key]
            assert optimized["planner_calls"] < reference["planner_calls"]
    return rows


def evaluate(protocol):
    raw = MANIFEST.with_name(protocol["base_manifest"]).read_bytes()
    if sha256(raw).hexdigest() != protocol["base_sha256"]:
        raise ValueError("unexpected signature protocol revision")
    base = json.loads(raw)
    return [row for family in base["families"] for seed in protocol["seeds"]
            for proxy in (False, True) for row in evaluate_world(protocol, base, family, seed, proxy)]


def summarize(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[row["proxy"], row["positives"], row["mode"]].append(row)
    for key, values in groups.items():
        totals = {k: sum(r[k] for r in values) for k in ("scenes", "views", "adopted", "planner_calls")}
        totals.update({k: sum(r["quality"][k] for r in values) for k in ("solved", "false_accepts")})
        cpu = {k: round(sum(r[k] for r in values) * 1000, 2)
               for k in ("label_cpu", "validation_cpu", "total_cpu")}
        print(key, totals, cpu)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--compare", type=Path, help="Compare two existing reports excluding CPU times.")
    args = parser.parse_args()
    if args.compare:
        rows = json.loads(args.output.read_text())
        if comparable_payload(rows) != comparable_payload(json.loads(args.compare.read_text())):
            raise SystemExit("non-timing results differ")
        print(len(rows), "snapshots and", sum(len(r["quality"]["results"]) for r in rows), "results match")
    else:
        rows = evaluate(json.loads(MANIFEST.read_text()))
        summarize(rows)
        args.output.write_text(json.dumps(rows, sort_keys=True) + "\n")
